# -*- coding: utf-8 -*-
"""任务执行引擎。

- 在 QThread 工作线程中顺序执行步骤，避免阻塞 GUI（保证界面响应 ≤200ms）；
- 文件/应用步骤直接在工作线程执行；网页步骤在独立后台线程中阻塞执行
  （内置 Edge WebView2 自带消息泵，不需要 GUI 主线程）；
- 实时发出进度与日志信号；支持中途停止。
"""
from __future__ import annotations

import queue
import re
import threading
import time
from dataclasses import dataclass, replace
from urllib.parse import urlparse

from PySide6.QtCore import QObject, Signal, Slot

from dandanzhushou.core import Step, Task
from dandanzhushou.core import agent_loop
from dandanzhushou.core.automation import app_ops, file_ops, screen_model
from dandanzhushou.ai.trust import (  # 纯启发式模块，无循环依赖
    REJECT_LEVELS, url_shape_score)
from dandanzhushou.security import access, audit

# 任务参数中的凭据引用：${站点:username} / ${站点:secret}
_CRED_REF_RE = re.compile(r"\$\{([^:}]+):(username|secret)\}")

# 实时验证码/人机验证扫描：命中即暂停任务，等待用户手动处理（系统不绕过验证码）
_CAPTCHA_KEYWORDS = (
    "验证码", "人机验证", "安全验证", "图形验证码", "滑动验证",
    "滑块验证", "拼图验证", "图形验证", "captcha",
)
# 两次实时扫描的最短间隔（秒）：降低 OCR 开销
_CAPTCHA_SCAN_INTERVAL = 4.0
# 自动继续需要连续 N 次扫描无命中（防闪烁误判）
_CAPTCHA_CLEAN_REQUIRED = 2
# 验证码等待的默认超时
_CAPTCHA_TIMEOUT_S = 120.0


def _captcha_hit(info) -> str | None:
    """在屏幕识别结果中查找验证码/人机验证特征词，命中返回该词。"""
    from dandanzhushou.core.automation import screen_vision
    for kw in _CAPTCHA_KEYWORDS:
        if screen_vision.find_lines(info, kw, True):
            return kw
    return None


def scan_credential_refs(task: Task, start_step: int = 0) -> list[tuple[str, list[str]]]:
    """扫描任务（从 start_step 起的启用步骤）引用的凭据，按站点聚合。

    返回 ``[(站点, ["secret", "username"]), ...]``，保持首次出现顺序。
    """
    fields_by_site: dict[str, set[str]] = {}
    for i, step in enumerate(task.steps):
        if i < start_step or not step.enabled:
            continue
        for value in step.params.values():
            if isinstance(value, str):
                for m in _CRED_REF_RE.finditer(value):
                    fields_by_site.setdefault(m.group(1), set()).add(m.group(2))
    return [(site, sorted(fields)) for site, fields in fields_by_site.items()]


class WebBridge(QObject):
    """工作线程 -> 界面线程的转发桥（网页步骤随后在后台线程执行）。

    主线程需把 ``requested`` 信号连接到自己的槽，槽内转交后台线程执行
    ``web.execute_dict(step_dict)``，完成后把结果 ``q.put(result)``。
    """

    requested = Signal(object, object)

    def submit(self, step_dict: dict, timeout: float = 60.0) -> dict:
        q: queue.Queue = queue.Queue(maxsize=1)
        self.requested.emit(step_dict, q)
        try:
            return q.get(timeout=timeout)
        except queue.Empty:
            from dandanzhushou.core.automation import net_diag
            params = step_dict.get("params") or {}
            url = str(params.get("url", ""))  # web_search 无 url，仅在 web_open 时给出
            return {"ok": False,
                    "message": net_diag.bridge_timeout_message(url)}


class InteractionBridge(QObject):
    """工作线程 -> 主线程的阻塞交互桥（用户确认弹窗等）。

    与 WebBridge 同模式：工作线程绝不直接创建 QWidget，而是把提示语与
    回传队列发给主线程；主线程弹窗后把结果塞回队列。无主线程接线
    （如开放 API 触发）时，需要确认的危险动作一律视为拒绝。
    """

    confirm_requested = Signal(str, object)
    credentials_required = Signal(list, object)
    # 人工介入等待：主线程弹出等待对话框；结果 dict 回传队列
    user_action_required = Signal(dict, object)
    # 工作线程主动关闭对话框（自动检测到完成 / 任务中止）
    user_action_closed = Signal(str)

    def ask_confirm(self, prompt: str, timeout: float = 300.0) -> bool:
        q: queue.Queue = queue.Queue(maxsize=1)
        self.confirm_requested.emit(prompt, q)
        try:
            return bool(q.get(timeout=timeout))
        except queue.Empty:
            return False

    def ask_credentials(self, requests: list[dict],
                        timeout: float = 600.0) -> list[dict] | None:
        """请求用户一次性填写多个站点的登录信息。

        ``requests`` 形如 ``[{"site": "公司OA", "fields": ["username","secret"],
        "purpose": "..."}]``；主线程弹窗后回传同结构列表（每项含
        username/secret/remember/purpose），用户取消时回传 ``None``。
        """
        q: queue.Queue = queue.Queue(maxsize=1)
        self.credentials_required.emit(requests, q)
        try:
            return q.get(timeout=timeout)
        except queue.Empty:
            return None

    def begin_user_action(self, payload: dict) -> queue.Queue:
        """请求主线程弹出「人工操作等待」对话框。

        本方法不阻塞：对话框最终关闭时把结果 dict 塞回返回的队列，
        dict 形如 ``{"status": "done"|"cancel", "timed_out": bool,
        "waited_s": float, "auto": bool}``。
        对话框成功弹出后还会先塞入一条 ``{"status": "shown"}`` 心跳，
        供工作线程确认弹窗链路存活（解除其兜底超时）；队列需容纳
        「心跳 + 最终结果」两条消息，故容量不能为 1。
        """
        q: queue.Queue = queue.Queue(maxsize=16)
        self.user_action_required.emit(payload, q)
        return q

    def close_user_action(self, reason: str) -> None:
        """工作线程主动关闭正在显示的等待对话框（auto_done / task_stopped）。"""
        self.user_action_closed.emit(reason)


@dataclass
class StepResult:
    ok: bool
    message: str


class TaskEngine(QObject):
    progress = Signal(int, int)                 # current(0-based), total
    log_message = Signal(str, str)              # level, message
    step_state = Signal(int, str)               # index, running/done/error/skipped
    task_finished = Signal(bool, str)           # success, summary

    def __init__(self, role: str = "standard",
                 vault=None, web_bridge: WebBridge | None = None,
                 allow_input: bool = False,
                 allow_vision: bool = False,
                 allow_human: bool = True,
                 interaction_bridge: InteractionBridge | None = None,
                 replanner=None,
                 candidate_picker=None,
                 page_judge=None,
                 page_entry_judge=None,
                 search_planner=None,
                 trust_scorer=None,
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.role = role
        self.vault = vault
        self.web_bridge = web_bridge
        # 系统级键鼠控制总开关：仅当用户在设置中显式开启时为 True
        self.allow_input = allow_input
        # 屏幕识别总开关：仅当用户在设置中显式授权时为 True
        self.allow_vision = allow_vision
        # 拟人化操作（贝塞尔轨迹/变速键入）；关闭时退回即时原语
        self.allow_human = allow_human
        # 工作线程向主线程请求用户确认（低置信元素点击等）
        self.interaction = interaction_bridge
        # 观察-重规划闭环回调（agent_loop.Replanner）；由装配层注入
        # 具体 AI 规划器，None 时视觉失败按普通步骤失败处理
        self.replanner = replanner
        # 镜像/替代入口场景的两个 AI 判断回调（签名见 AIEngine）：
        # candidate_picker(target, candidates, cancel_check) -> 序号列表
        # page_judge(target, url, title, text, cancel_check) -> bool/None
        # page_entry_judge(target, url, title, text, links, trust, cancel_check)
        #   -> {"usable": bool|None, "follow": int, "reason": str}：
        #   整页语义 + 页内链接判断，follow 指定要跟进进入的页面内链接
        # 缺失时执行引擎按搜索结果原始顺序降级，仍会逐条打开并校验。
        self.candidate_picker = candidate_picker
        self.page_judge = page_judge
        self.page_entry_judge = page_entry_judge
        # 「失败后去哪搜、搜什么词」也交给模型决定（search_planner(target, goal)
        # -> {"queries": [...], "engine": "baidu"/"bing"}）；缺失时退回目标
        # 主机名本身，绝不拼接「镜像」之类的固定词模板
        self.search_planner = search_planner
        # 镜像可信度评估器：trust_scorer(url, digest_dict, target) ->
        # ai.trust.TrustReport；None 时跳过评估（仅测试环境如此，
        # 生产装配必须注入 ai.trust.evaluate）。
        self.trust_scorer = trust_scorer
        # 最近一次网页失败的目标网址：open="ai" 时作为 AI 判定的「目标」，
        # 让模型知道这次要找的是哪个站点的替代入口。
        self._web_failure_target = ""
        # 每个任务只做一次「模型规划不出来时自动检索替代入口」的兜底，
        # 避免失败链路互相触发变成死循环
        self._web_auto_fallback_used = False
        # 最近一次智能搜索的查询词：用于识别「搜索后又用屏幕点击去点结果」
        # 这类重复步骤（搜索已自动点开并校验过入口）
        self._web_entry_terms: list[str] = []
        # 最近一次成功打开的镜像/替代入口网址：任务结束汇报给用户
        self._web_entry_url = ""
        self._stop = threading.Event()
        self._pending_task: Task | None = None
        # 仅本次任务在内存中使用的临时凭据：{site: (username, secret)}
        self._session_creds: dict[str, tuple[str, str]] = {}
        # 实时验证码扫描节流与连续无命中计数
        self._captcha_last_scan = 0.0
        self._captcha_clean_streak = 0
        self.last_elapsed_s = 0.0  # 最近一次 run_task 的实测耗时（监控台账用）
        # 最近一次任务的终态：done / failed / cancelled（监控台账用；
        # 取消是用户意图，不能与失败混为一谈）
        self.last_outcome = "done"

    def set_pending_task(self, task: Task) -> None:
        """供主线程在排队调用前写入要执行的任务。"""
        self._pending_task = task

    @Slot()
    def launch(self) -> None:
        """工作线程槽：执行 set_pending_task 写入的任务。"""
        if self._pending_task is not None:
            self.run_task(self._pending_task)

    @Slot()
    def request_stop(self) -> None:
        self._stop.set()
        self.log_message.emit("warn", "已请求停止，将在当前步骤结束后中止…")

    # ------------------------------------------------------------------
    def run_task(self, task: Task, start_step: int = 0) -> None:
        """顺序执行任务步骤。

        ``start_step`` 用于断点续跑：从该 0-based 索引起继续执行，
        跳过的步骤视为已完成，不重复执行；其余逻辑不变。

        视觉步骤找不到目标时，若装配层注入了规划回调，则带当前屏幕
        元素图请求重规划剩余步骤（最多 agent_loop.MAX_REPLANS 次），
        替代步骤仍经过白名单校验与凭据一次性收集。
        """
        self._stop.clear()
        # 跨任务的失败目标/兜底标记必须清零，否则上一个任务的站点会被
        # 当成这次「要找替代入口的目标」
        self._web_failure_target = ""
        self._web_auto_fallback_used = False
        self._web_entry_terms = []
        self._web_entry_url = ""
        total = len(task.steps)
        succeeded, failed, skipped = 0, 0, 0
        replans = 0
        started = time.time()
        audit.record("TASK_RUN", ref_digest=audit.digest(task.id),
                     extra={"role": self.role})
        self.log_message.emit("info", f"▶ 开始执行任务「{task.name}」，共 {total} 步")

        # 执行前一次性收集任务所需的全部登录凭据（避免走到一半弹窗、
        # 甚至在已点击登录按钮后才索要密码）
        try:
            self._prepare_credentials(task, start_step)
        except Exception as exc:  # noqa: BLE001
            self.log_message.emit("error", f"  ✗ {exc}")
            self.log_message.emit("error", "任务未开始执行")
            self.last_outcome = "failed"
            self.task_finished.emit(False, f"未执行：{exc}")
            return

        # (原始步骤索引|None, 步骤)：重规划产生的新步骤没有原始索引，
        # UI 步骤列表不对它们做行状态联动（仅日志可见）
        pending: list[tuple[int | None, Step]] = [
            (i, task.steps[i]) for i in range(max(0, int(start_step)), total)]
        completed_desc: list[dict] = []

        while pending:
            orig_index, step = pending.pop(0)
            if self._stop.is_set():
                self.log_message.emit("warn", "任务已被用户中止")
                break
            planned_total = succeeded + skipped + len(pending) + 1
            self.progress.emit(succeeded + skipped, planned_total)
            if not step.enabled:
                skipped += 1
                if orig_index is not None:
                    self.step_state.emit(orig_index, "skipped")
                self.log_message.emit("info", "⏭ 步骤已禁用，跳过")
                continue

            if orig_index is not None:
                self.step_state.emit(orig_index, "running")
            self.log_message.emit(
                "info", f"▸ 第{succeeded + skipped + 1}步：{step.display_name()}")
            redundant = self._redundant_screen_click(step)
            if redundant:
                skipped += 1
                if orig_index is not None:
                    self.step_state.emit(orig_index, "skipped")
                self.log_message.emit(
                    "info",
                    f"⏭ 跳过重复的屏幕点击「{redundant}」：智能搜索已经"
                    "自动点开并校验可用入口，不需要再按文字点一次。")
                continue
            try:
                # 每步执行前实时扫描验证码/人机验证（节流），命中则暂停等人工处理
                if step.type != "user_interaction":
                    self._maybe_captcha_intervention()
                message = self._execute(self._resolve_step_refs(step))
                succeeded += 1
                if orig_index is not None:
                    self.step_state.emit(orig_index, "done")
                self.log_message.emit("ok", f"  ✓ {message}")
                completed_desc.append(step.to_dict())
            except agent_loop.ElementNotFoundError as exc:
                # 观察-重规划闭环：计划与当前界面不符时让大脑换一种做法
                reply = self._maybe_replan(
                    task, step, exc, completed_desc,
                    [s for _, s in pending], replans + 1)
                if reply is None:
                    failed += 1
                    if orig_index is not None:
                        self.step_state.emit(orig_index, "error")
                    self.log_message.emit("error", f"  ✗ {exc}")
                    break
                replans += 1
                # 失败步已被替代计划取代：必须给它一个终态，否则任务页上该步
                # 的图标会永远停在「running」（2026-10-17 静态审计发现）。
                if orig_index is not None:
                    self.step_state.emit(orig_index, "error")
                # 替代计划替换全部剩余步骤；失败步不计入成功
                pending = [(None, s) for s in reply.steps]
            except agent_loop.WebAccessFailure as exc:
                # 网页步骤失败：先把原因诊断如实告诉用户，再让大脑换个做法
                # （不写死任何替代站点清单，由模型自行判断/联网搜索）
                self.log_message.emit("error", f"  ✗ {exc}")
                reply = self._maybe_replan(
                    task, step, exc, completed_desc,
                    [s for _, s in pending], replans + 1, stage="web")
                if reply is None:
                    # 模型规划不出来（未启用 / 内存不足 / 超时）：不让任务
                    # 直接终止，先尝试离线自动检索并打开可用入口
                    auto = (None if self._stop.is_set()
                            else self._auto_web_fallback(step, exc, task))
                    if auto is not None:
                        succeeded += 1
                        if orig_index is not None:
                            self.step_state.emit(orig_index, "done")
                        self.log_message.emit("ok", f"  ✓ {auto}")
                        completed_desc.append(step.to_dict())
                        continue
                    failed += 1
                    if orig_index is not None:
                        self.step_state.emit(orig_index, "error")
                    if not self._stop.is_set():
                        self.log_message.emit(
                            "error",
                            "未能自动找到可用入口，任务在此停止。"
                            "请按上一条提示处理后重试。")
                    break
                replans += 1
                # 同上：失败步已被替代计划取代，补发终态避免图标卡在 running。
                if orig_index is not None:
                    self.step_state.emit(orig_index, "error")
                pending = [(None, s) for s in reply.steps]
            except Exception as exc:  # noqa: BLE001
                failed += 1
                if orig_index is not None:
                    self.step_state.emit(orig_index, "error")
                self.log_message.emit("error", f"  ✗ {exc}")
                break

        elapsed = time.time() - started
        self.last_elapsed_s = elapsed  # 监控台账读取（发射前写入，跨线程安全）
        # 终态：用户中止优先判为 cancelled（即使没有失败步骤也不算故障）
        if self._stop.is_set():
            self.last_outcome = "cancelled"
        elif failed == 0:
            self.last_outcome = "done"
        else:
            self.last_outcome = "failed"
        # 进度条：分母是「已执行 + 尚未执行」，失败中止时不虚报 100%
        final_total = succeeded + skipped + len(pending)
        self.progress.emit(succeeded + skipped + failed, final_total)
        success = failed == 0 and not self._stop.is_set()
        summary = (f"完成：成功 {succeeded} 步，失败 {failed} 步，跳过 {skipped} 步"
                   + (f"，重规划 {replans} 次" if replans else "")
                   + f"，用时 {elapsed:.1f}s")
        # 用户最终要知道「打开的镜像站到底是哪个网址」，随任务结局一并给出
        if self._web_entry_url:
            summary += f"；已打开的镜像/替代入口：{self._web_entry_url}"
        # 终态只经 task_finished 送达：GUI 的 on_finished 与 API 的 _on_finished
        # 都会各自记录 summary，这里再发 log_message 会在简述区出现两行相同
        # 的「完成：…」（GUI 实测复现）。
        self.task_finished.emit(success, summary)

    # ------------------------------------------------------------------
    # 观察-重规划闭环
    # ------------------------------------------------------------------
    def _maybe_replan(self, task: Task, failed_step: Step,
                      exc: Exception,
                      completed_desc: list[dict],
                      remaining_steps: list[Step],
                      attempt: int, stage: str = "screen",
                      ) -> agent_loop.ReplanReply | None:
        """步骤失败时请求规划器换一种做法。

        - ``stage="screen"``：视觉步骤找不到目标，带最新屏幕元素图重规划；
        - ``stage="web"``：网页步骤失败，不带元素图，只把失败原因交给规划器，
          由它自行判断换用什么做法（含联网搜索替代入口）。
        - 未注入规划回调或超过最大次数：返回 None（按普通失败终止）；
        - 重新观察屏幕失败 / 规划器放弃：优雅停止并回显元素清单；
        - 规划器给出替代步骤：先对新步骤做凭据一次性收集，再返回。
        """
        if self.replanner is None:
            return None
        if attempt > agent_loop.MAX_REPLANS:
            self.log_message.emit(
                "error",
                f"已连续重规划 {agent_loop.MAX_REPLANS} 次仍无法在当前界面"
                "找到目标，停止自动换招（避免盲点）。")
            return None

        screen_text, elements, window_title = "", [], ""
        if stage == "web":
            target = getattr(exc, "url", "")
            # 记录失败目标：模型随后改走 open="ai" 的搜索时，用它作为
            # 「要替代的站点」，页面校验也以它为准。
            self._web_failure_target = target
        else:
            target = getattr(exc, "target", "")
            try:
                model = self._observe_model()
            except Exception as obs_exc:  # noqa: BLE001 - 观察失败不能阻断/乱规划
                self.log_message.emit("error",
                                      f"无法重新观察屏幕，放弃重规划：{obs_exc}")
                return None
            screen_text, elements = agent_loop.summarize_elements(model)
            window_title = model.window_title

        request = agent_loop.ReplanRequest(
            task_name=task.name,
            goal=f"完成动作：{failed_step.display_name()}",
            failed_step=failed_step.to_dict(),
            error=str(exc),
            completed=list(completed_desc),
            remaining=[s.to_dict() for s in remaining_steps],
            screen=screen_text,
            elements=elements,
            window_title=window_title,
            attempt=attempt,
            stage=stage,
            cancel_check=self._stop.is_set,
        )
        if stage == "web":
            self.log_message.emit(
                "warn",
                f"🔁 网页步骤失败（{target or failed_step.type}），已把失败原因"
                f"交给 AI 重新规划剩余动作（第 {attempt}/{agent_loop.MAX_REPLANS} 次）…")
        else:
            self.log_message.emit(
                "warn",
                f"🔁 当前界面找不到目标（{target or failed_step.type}），"
                f"已把屏幕上 {len(elements)} 个元素交给 AI 重新规划剩余动作"
                f"（第 {attempt}/{agent_loop.MAX_REPLANS} 次）…")
        try:
            reply = self.replanner(request)
        except Exception as plan_exc:  # noqa: BLE001 - 规划器异常按放弃处理
            self.log_message.emit("error", f"重规划调用失败：{plan_exc}")
            return None

        if reply is None or not reply.steps:
            # 规划器可能已给出真实原因（模型未启用/加载超时/内存不足/被停止）：
            # 原样展示，绝不替换成笼统的「AI 未能给出可行做法」误导用户
            note = (reply.note if reply is not None else "").strip()
            if note:
                self.log_message.emit("error", f"AI 无法重新规划：{note}")
            elif stage == "web":
                # 不在这里断言「任务停止」：执行引擎随后还会自动检索
                # 可用入口，是否真的停下由那一步的结果决定
                self.log_message.emit(
                    "error", "AI 未能给出可行的替代做法。")
            else:
                self.log_message.emit(
                    "error", "AI 未能给出与当前界面相符的替代步骤，任务在此停止。"
                    "当前屏幕可见元素如下，可据此手动调整任务：")
            if stage != "web":
                self.log_message.emit("info", screen_text)
            return None

        audit.record("AGENT_REPLAN", extra={
            "attempt": attempt, "steps": len(reply.steps),
            "elements": len(elements), "stage": stage,
            "error": str(exc)[:160]})
        self.log_message.emit(
            "ok",
            f"  ↻ 重规划完成，剩余动作改为 {len(reply.steps)} 步："
            + "；".join(s.display_name() for s in reply.steps))
        if reply.note:
            self.log_message.emit("info", f"  AI 说明：{reply.note}")

        # 替代步骤可能引用新站点凭据：执行前同样一次性问齐
        try:
            self._prepare_credentials(
                Task(name=task.name, steps=reply.steps))
        except Exception as cred_exc:  # noqa: BLE001
            self.log_message.emit("error", f"  ✗ {cred_exc}")
            return None
        return reply


    # ------------------------------------------------------------------
    # 凭据：执行前一次性收集 + 所有步骤统一解析
    # ------------------------------------------------------------------
    def _known_sites(self) -> set[str]:
        """凭据库中已保存的站点集合（读取只产生不含内容的审计记录）。"""
        if self.vault is None:
            return set()
        try:
            return {e.site for e in self.vault.list_entries()}
        except Exception:  # noqa: BLE001 权限/解密失败按"无已存凭据"处理
            return set()

    def _prepare_credentials(self, task: Task, start_step: int = 0) -> None:
        """扫描全部步骤的凭据引用，缺失项一次性向用户问齐。

        - 凭据库已有 / 本次已提供的站点不再询问；
        - 用户勾选保存的写入凭据库，其余仅存内存（进程内有效）；
        - 无界面交互通道（开放 API）或缺凭据被取消时直接抛错，任务不启动。
        """
        refs = scan_credential_refs(task, start_step)
        if not refs:
            return
        known = self._known_sites() | set(self._session_creds)
        missing = [(site, fields) for site, fields in refs if site not in known]
        if not missing:
            return

        sites_text = "、".join(f"「{site}」" for site, _ in missing)
        audit.record("CREDENTIAL_PROMPT",
                     ref_digest=audit.digest("|".join(site for site, _ in missing)),
                     extra={"sites": len(missing)})

        if self.interaction is None:
            raise RuntimeError(
                f"任务需要 {sites_text} 的登录用户名/口令，但当前执行通道"
                "（开放 API）无法收集个人信息。请在蛋蛋助手界面中执行："
                "任务开始前会弹窗一次性收集，可选择仅本次内存使用或加密保存。")

        purpose_default = f"任务「{task.name}」自动登录填写"
        requests = [{"site": site, "fields": fields,
                     "purpose": purpose_default, "task_name": task.name}
                    for site, fields in missing]
        result = self.interaction.ask_credentials(requests)
        if result is None:
            raise RuntimeError(f"已取消：未提供 {sites_text} 的登录凭据，任务未开始执行")

        for item in result:
            site = str(item.get("site", "")).strip()
            username = str(item.get("username", "")).strip()
            secret = str(item.get("secret", ""))
            if not site or not username or not secret:
                raise RuntimeError(f"站点「{site or '未知'}」的用户名或口令为空，"
                                   "凭据收集不完整，任务未开始执行")
            purpose = str(item.get("purpose", "")).strip() or purpose_default
            if item.get("remember"):
                if self.vault is None:
                    raise RuntimeError("凭据库不可用，无法保存；请改为「仅本次使用」")
                self.vault.add(site, username, secret, purpose)
            else:
                self._session_creds[site] = (username, secret)

    def _resolve_step_refs(self, step: Step) -> Step:
        """返回把 ``${站点:field}`` 引用替换为真实值后的步骤副本。

        凭据库优先；库中没有则使用本次内存凭据；都没有时明确报错。
        原步骤参数必须保持 ``${...}`` 占位：执行快照会进入重规划提示词
        （remote 后端时发往外部 API），任务对象也会被 UI 自动保存落盘——
        原地替换会把明文口令泄露到提示词和磁盘，因此只允许解析到副本上。
        """
        resolved = dict(step.params)
        for key, value in resolved.items():
            if isinstance(value, str) and "${" in value:
                resolved[key] = self._resolve_ref(value)
        if resolved == step.params:
            return step
        return replace(step, params=resolved)

    def _resolve_ref(self, value: str) -> str:
        def repl(m: re.Match) -> str:
            site, field = m.group(1), m.group(2)
            # 凭据库优先（逐引用解析，兼容同一字符串中混合引用多个站点）
            if self.vault is not None:
                try:
                    return self.vault.resolve_reference(m.group(0))
                except KeyError:
                    pass
            cred = self._session_creds.get(site)
            if cred is None:
                raise RuntimeError(
                    f"缺少站点「{site}」的登录凭据：请重新执行任务并在开始前"
                    "弹窗中填写，或先到凭据库页面添加。")
            audit.record("VAULT_ACCESS", category=f"session_{field}",
                         ref_digest=audit.digest(site))
            return cred[0] if field == "username" else cred[1]

        return _CRED_REF_RE.sub(repl, value)

    # ------------------------------------------------------------------
    def _execute(self, step: Step) -> str:
        t = step.type
        p = step.params

        if t.startswith("file_"):
            return self._exec_file(t, p)
        if t.startswith("screen_"):
            return self._exec_screen(t, p)
        if t.startswith("input_"):
            return self._exec_input(t, p)
        if t.startswith("web_"):
            return self._exec_web(step)
        if t.startswith("app_"):
            if t == "app_start":
                return app_ops.start_app(p.get("target", ""), p.get("args", ""))
            return app_ops.close_app(p.get("process_name", ""))
        if t == "window_focus":
            return app_ops.focus_window(p.get("title", ""))
        if t == "window_list":
            include_min = self._as_bool(p.get("include_minimized"), True)
            return app_ops.format_windows(
                app_ops.list_windows(include_minimized=include_min))
        if t == "window_set_state":
            return app_ops.set_window_state(
                p.get("title", ""), p.get("state", "minimize"))
        if t == "window_move_resize":
            return app_ops.move_resize_window(
                p.get("title", ""), int(p.get("x", 0)), int(p.get("y", 0)),
                int(p.get("width", 1280)), int(p.get("height", 720)))
        if t == "wait":
            seconds = max(0.0, float(p.get("seconds", 1)))
            # 可被停止的分段等待
            end = time.time() + seconds
            while time.time() < end:
                if self._stop.is_set():
                    break
                time.sleep(min(0.1, end - time.time()))
            return f"等待 {seconds:g}s"
        if t == "user_interaction":
            return self._exec_user_interaction(p)
        raise ValueError(f"未知步骤类型：{t}")

    def _exec_file(self, t: str, p: dict) -> str:
        if t == "file_open":
            return app_ops.open_path(p.get("src", ""))
        if t == "file_copy":
            return f"已复制到 {file_ops.copy_item(p.get('src', ''), p.get('dst', ''))}"
        if t == "file_move":
            return f"已移动到 {file_ops.move_item(p.get('src', ''), p.get('dst', ''))}"
        if t == "file_rename":
            target = file_ops.rename_item(p.get("src", ""), p.get("new_name", ""))
            return f"已重命名为 {target.name}"
        if t == "file_delete":
            # 步骤参数来自任务 JSON/界面，统一是字符串；直接 bool("false") 会得到 True，
            # 导致「进回收站」被判成永久删除（还会误触发 admin 权限校验）
            permanent = self._as_bool(p.get("permanent"), False)
            if permanent:
                access.require(self.role, "file.delete_permanent")
            else:
                access.require(self.role, "file.delete_trash")
            return file_ops.delete_item(p.get("src", ""), permanent=permanent)
        raise ValueError(f"未知文件步骤：{t}")

    # ------------------------------------------------------------------
    @staticmethod
    def _as_bool(value, default: bool = True) -> bool:
        """宽松解析布尔参数（LLM/任务 JSON 可能给 "true"/"false" 字符串）。"""
        if value is None:
            return default
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        if not text or text == "none":
            return default
        return text in ("1", "true", "yes", "on", "是", "y")

    def _interruptible_sleep(self, seconds: float) -> None:
        end = time.time() + max(0.0, seconds)
        while time.time() < end and not self._stop.is_set():
            time.sleep(min(0.1, end - time.time()))

    # ------------------------------------------------------------------
    # 人工介入等待：暂停 -> 提示 -> 等待完成（手动确认/自动检测）-> 恢复
    # ------------------------------------------------------------------
    def _exec_user_interaction(self, p: dict) -> str:
        """等待用户手动操作的显式步骤（验证码/人机验证/安全确认等）。

        - prompt：给用户的操作指引（必填）；
        - timeout_s：等待超时秒数（默认 120）；
        - check_text：完成后应出现的屏幕文字，出现即自动继续（可选）。
        超时后对话框会给出「继续等待 / 取消任务 / 重试操作」选项。
        """
        prompt = str(p.get("prompt", "")).strip()
        if not prompt:
            raise ValueError("等待用户手动操作步骤缺少 prompt 参数（给用户的操作指引）")
        timeout_s = max(1.0, float(p.get("timeout_s", 120)))
        check_text = str(p.get("check_text", "")).strip()
        if self.interaction is None:
            raise RuntimeError(
                "任务需要你手动完成某一步操作，但当前执行通道（开放 API）无法弹出"
                "等待界面；请在蛋蛋助手界面中执行。")
        self._captcha_clean_streak = 0
        payload = {
            "prompt": prompt, "timeout_s": timeout_s,
            "check_text": check_text, "source": "step",
            "task_name": getattr(self._pending_task, "name", "当前任务"),
        }
        auto_check = self._text_seen(check_text) if check_text else None
        return self._wait_user_action(payload, auto_check=auto_check)

    def _maybe_captcha_intervention(self) -> None:
        """每步执行前实时扫描屏幕，命中验证码/人机验证特征即暂停等待人工处理。

        节流扫描（_CAPTCHA_SCAN_INTERVAL）以控制 OCR 开销；命中后复用同一套
        等待机制，用户手动完成后自动恢复；取消/超时则中止任务。
        """
        if not self.allow_vision or self.interaction is None:
            return
        now = time.time()
        if now - self._captcha_last_scan < _CAPTCHA_SCAN_INTERVAL:
            return
        self._captcha_last_scan = now
        try:
            from dandanzhushou.core.automation import screen_vision
            if not screen_vision.is_available():
                return
            info = screen_vision.recognize(force=True)
            audit.record("SCREEN_OCR", category="captcha_scan",
                         extra={"lines": len(info.lines)})
            kw = _captcha_hit(info)
        except Exception:  # noqa: BLE001 - 扫描失败不打断任务
            return
        if kw is None:
            self._captcha_clean_streak = 0
            return
        audit.record("CAPTCHA_DETECTED", extra={"timeout_s": 0})
        prompt = (
            f"检测到屏幕上出现「{kw}」，可能遇到验证码/人机验证环节。\n"
            "系统不会自动识别或绕过验证码。请手动完成该操作，"
            "完成后点击下方按钮继续执行任务。")
        self.log_message.emit(
            "warn", f"⏸ 检测到「{kw}」，任务已暂停，等待你手动完成该环节…")
        self._captcha_clean_streak = 0
        msg = self._wait_user_action({
            "prompt": prompt, "timeout_s": _CAPTCHA_TIMEOUT_S,
            "check_text": "", "source": "captcha_detect",
            "task_name": getattr(self._pending_task, "name", "当前任务"),
        }, auto_check=self._captcha_cleared)
        self.log_message.emit("ok", f"  ↳ {msg}")

    def _text_seen(self, target: str):
        """构造自动检测回调：屏幕出现指定文字即视为用户已完成操作。"""
        def check() -> bool:
            if not self.allow_vision:
                return False
            from dandanzhushou.core.automation import screen_vision
            if not screen_vision.is_available():
                return False
            try:
                info = screen_vision.recognize(force=True)
            except Exception:  # noqa: BLE001 - 单次观察失败按未完成处理
                return False
            return bool(screen_vision.find_lines(info, target, True))
        return check

    def _captcha_cleared(self) -> bool:
        """自动检测回调：验证码特征词连续 N 次扫描无命中即视为已处理完。"""
        if not self.allow_vision:
            return False
        from dandanzhushou.core.automation import screen_vision
        if not screen_vision.is_available():
            return False
        try:
            info = screen_vision.recognize(force=True)
        except Exception:  # noqa: BLE001
            return False
        if _captcha_hit(info) is not None:
            self._captcha_clean_streak = 0
            return False
        self._captcha_clean_streak += 1
        return self._captcha_clean_streak >= _CAPTCHA_CLEAN_REQUIRED

    def _wait_user_action(self, payload: dict, auto_check=None) -> str:
        """通用人工操作等待循环（工作线程）。

        弹窗 -> 边轮询自动检测边等对话框结果；任务被停止时主动关闭对话框；
        用户取消抛错中止任务；超时（对话框未弹出等兜底）也抛错。
        """
        timeout_s = max(1.0, float(payload.get("timeout_s", 120)))
        audit.record("USER_INTERACTION", extra={"timeout_s": int(timeout_s)})
        q = self.interaction.begin_user_action(payload)
        started = time.time()
        result: dict | None = None
        # 对话框链路兜底：主线程迟迟没回填结果（弹窗失败/对象已销毁/事件循环
        # 被占）时，不能让工作线程永远挂在这里——比对话框自身超时多留 5s 余量。
        # 注意该兜底只覆盖「对话框从未给出任何信号」：一旦收到 shown 心跳
        # （对话框已成功弹出），用户在其超时态里选择「继续等待/重试」是合法
        # 路径，等待时间由用户掌控，deadline 必须解除，否则会把活跃对话框
        # 误杀成僵尸（实测：对话框点继续等待后工作线程仍按点抛错）。
        deadline = started + timeout_s + 5.0
        link_alive = False
        while True:
            if not link_alive and time.time() > deadline:
                self.interaction.close_user_action("timeout")
                break
            if auto_check is not None:
                try:
                    if auto_check():
                        self.interaction.close_user_action("auto_done")
                        result = {"status": "done", "timed_out": False,
                                  "waited_s": time.time() - started, "auto": True}
                        break
                except Exception:  # noqa: BLE001 - 检测异常按未完成处理
                    pass
            try:
                msg = q.get(timeout=1.0)
            except queue.Empty:
                if self._stop.is_set():
                    break
                continue
            # 心跳：对话框已成功弹出，链路存活——解除兜底，继续等最终结果
            if isinstance(msg, dict) and msg.get("status") == "shown":
                link_alive = True
                continue
            result = msg
            break
        if result is None:
            if self._stop.is_set():
                self.interaction.close_user_action("task_stopped")
                raise RuntimeError("任务已被用户中止")
            # deadline 到点且没有任何结果
            raise RuntimeError(f"等待你手动操作超时（{timeout_s:g}s），任务已中止")
        # 结果优先于 stop：用户点「完成/取消」与点「停止」同帧发生时，
        # 队列里已是真实操作结果，必须尊重它而不是误报「任务已被中止」
        status = str(result.get("status", "timeout"))
        timed_out = bool(result.get("timed_out"))
        waited = float(result.get("waited_s", time.time() - started))
        if status == "cancel":
            raise RuntimeError("你已取消任务")
        if status != "done":
            raise RuntimeError(f"等待你手动操作超时（{timeout_s:g}s），任务已中止")
        if timed_out:
            audit.record("USER_INTERACTION_TIMEOUT",
                         extra={"waited_s": int(waited)})
        auto = bool(result.get("auto"))
        if auto:
            note = f"屏幕自动确认（{payload.get('check_text') or '验证码环节已结束'}）"
        else:
            note = "你已确认操作完成"
        if timed_out:
            note += "（等待曾超时，你选择继续/重试后完成）"
        return f"人工操作已结束：{note}；用时 {waited:.0f}s，继续执行后续步骤"

    def _exec_screen(self, t: str, p: dict) -> str:
        if not self.allow_vision:
            raise RuntimeError(
                "屏幕识别未启用：请在「设置 → 自动化偏好 → 屏幕识别」中显式授权后"
                "再执行含 screen_* 步骤的任务。屏幕识别全程在本机完成，图像不会上传。")
        from dandanzhushou.core.automation import input_ops, screen_vision
        if not screen_vision.is_available():
            raise RuntimeError(
                "当前系统没有可用的屏幕识别组件（需要 Windows 10/11 自带 OCR，"
                "可在「Windows 设置 → 时间和语言 → 语言」添加中文/英文语言）。")

        if t == "screen_read":
            info = screen_vision.recognize(force=True)
            audit.record("SCREEN_OCR", category=t, extra={"lines": len(info.lines)})
            keyword = str(p.get("keyword", "")).strip()
            lines = [line.text for line in info.lines
                     if not keyword or screen_vision._key(keyword) in line.key]
            if not lines:
                return f"屏幕识别完成（共 {len(info.lines)} 行），未发现包含「{keyword}」的文字"
            body = "\n".join(lines)
            return f"屏幕识别到 {len(lines)} 行文字：\n{body[:1000]}"

        if t == "screen_wait_text":
            target, contains, timeout = self._text_target(p)
            deadline = time.time() + timeout
            while not self._stop.is_set():
                info = screen_vision.recognize(force=True)
                audit.record("SCREEN_OCR", category=t, extra={"lines": len(info.lines)})
                hits = screen_vision.find_lines(info, target, contains)
                if hits:
                    h = hits[0]
                    return f"屏幕已出现「{target}」，位于 ({h.cx}, {h.cy})"
                if time.time() >= deadline:
                    break
                self._interruptible_sleep(min(0.8, max(0.0, deadline - time.time())))
            if self._stop.is_set():
                raise RuntimeError("任务已被用户中止")
            raise agent_loop.ElementNotFoundError(
                f"等待超时：{timeout:g}s 内屏幕上未出现「{target}」",
                target=target)

        if t == "screen_click_text":
            if not self.allow_input:
                raise RuntimeError(
                    "「识别屏幕文字并点击」需要同时开启屏幕识别与系统级键鼠控制："
                    "请在设置中勾选两项授权后再执行；运行中可把鼠标甩到左上角紧急中止。")
            target, contains, timeout = self._text_target(p)
            index = max(1, int(p.get("index", 1) or 1))
            button = str(p.get("button", "left") or "left").strip()
            clicks = max(1, min(10, int(p.get("clicks", 1) or 1)))
            deadline = time.time() + timeout
            while not self._stop.is_set():
                info = screen_vision.recognize(force=True)
                audit.record("SCREEN_OCR", category=t, extra={"lines": len(info.lines)})
                match = screen_vision.find(info, target, index, contains)
                if match is not None:
                    # 闭环：识别到文字框 -> 计算中心 -> 真实点击（拟真轨迹，
                    # input_ops 内含左上角故障保险与归一化坐标）
                    msg = self._gui_click(
                        match.cx, match.cy, button, clicks)
                    return f"已在屏幕上定位「{target}」（{match.cx}, {match.cy}）并{msg}"
                if time.time() >= deadline:
                    break
                self._interruptible_sleep(min(0.8, max(0.0, deadline - time.time())))
            if self._stop.is_set():
                raise RuntimeError("任务已被用户中止")
            raise agent_loop.ElementNotFoundError(
                f"屏幕上找不到可点击的文字「{target}」（已重试 {timeout:g}s）",
                target=target)

        if t == "screen_wait_element":
            return self._wait_element(p)
        if t == "screen_click_element":
            return self._click_element(p)

        raise ValueError(f"未知视觉步骤：{t}")

    # ------------------------------------------------------------------
    # 融合元素级动作（观察 -> 定位 -> 拟人执行 -> 验证）
    # ------------------------------------------------------------------
    def _observe_model(self):
        """重新观察屏幕并写一条只含元素数量的审计记录。"""
        model = screen_model.observe(force=True)
        audit.record("VISION_FUSE", extra={"elements": len(model.elements)})
        return model

    @staticmethod
    def _text_target(p: dict) -> tuple[str, bool, float]:
        """旧版纯 OCR 文字步骤的参数提取（必须有 text）。"""
        target = str(p.get("text", "")).strip()
        if not target:
            raise ValueError("屏幕识别步骤缺少 text 参数（要识别的屏幕文字）")
        contains = TaskEngine._as_bool(p.get("contains"), True)
        timeout = max(0.0, float(p.get("timeout_s", 8)))
        return target, contains, timeout

    @staticmethod
    def _element_params(p: dict) -> tuple[str, str, int, bool, float]:
        text = str(p.get("text", "")).strip()
        type_hint = str(p.get("type", "")).strip()
        index = max(1, int(p.get("index", 1) or 1))
        contains = TaskEngine._as_bool(p.get("contains"), True)
        timeout = max(0.0, float(p.get("timeout_s", 8)))
        return text, type_hint, index, contains, timeout

    def _wait_element(self, p: dict) -> str:
        text, type_hint, index, contains, timeout = self._element_params(p)
        if not text and not type_hint:
            raise ValueError("等待元素步骤至少需要 text 或 type 参数")
        deadline = time.time() + timeout
        while not self._stop.is_set():
            model = self._observe_model()
            hit = screen_model.match_element(model, text, type_hint, index, contains)
            if hit is not None:
                return f"界面元素已出现：[{hit.type_cn()}] {hit.name or '（无文字）'}" \
                       f"（{hit.cx}, {hit.cy}）"
            if time.time() >= deadline:
                break
            self._interruptible_sleep(min(0.8, max(0.0, deadline - time.time())))
        if self._stop.is_set():
            raise RuntimeError("任务已被用户中止")
        raise agent_loop.ElementNotFoundError(
            f"等待超时：{timeout:g}s 内未出现元素「{text or type_hint}」",
            target=text or type_hint)

    def _click_element(self, p: dict) -> str:
        if not self.allow_input:
            raise RuntimeError(
                "「识别界面元素并点击」需要同时开启屏幕识别与系统级键鼠控制："
                "请在设置中勾选两项授权后再执行；运行中可把鼠标甩到左上角紧急中止。")
        text, type_hint, index, contains, timeout = self._element_params(p)
        button = str(p.get("button", "left") or "left").strip()
        clicks = max(1, min(10, int(p.get("clicks", 1) or 1)))
        deadline = time.time() + timeout
        while not self._stop.is_set():
            model = self._observe_model()
            hit = screen_model.match_element(model, text, type_hint, index, contains)
            if hit is None:
                if time.time() >= deadline:
                    break
                self._interruptible_sleep(min(0.8, max(0.0, deadline - time.time())))
                continue
            if not hit.clickable and hit.type not in ("text", "pane"):
                raise agent_loop.ElementNotFoundError(
                    f"元素「{hit.name or hit.type}」当前不可点击（禁用/不可交互）",
                    target=hit.name or hit.type, reason="not_clickable")
            # 低置信形状区域：必须经用户确认（无交互桥时保守拒绝，不盲点）
            if hit.needs_confirm:
                prompt = (
                    f"AI 请求点击屏幕上一处无文字区域：位置中心 ({hit.cx},{hit.cy})，"
                    f"约 {hit.w}×{hit.h} 像素，置信度 {hit.confidence:.2f}。\n"
                    "该区域不是系统控件也没有可识别文字，是否允许点击？\n"
                    "（请确认鼠标即将点击的位置确实是你期望的目标）")
                if self.interaction is None:
                    raise RuntimeError("命中低置信无文字区域，当前环境无法向用户请求确认，已中止")
                if not self.interaction.ask_confirm(prompt):
                    raise RuntimeError("用户取消了对低置信区域的点击")
            msg = self._gui_click(hit.cx, hit.cy, button, clicks)
            # 动作后验证：短暂停顿后重新观察，看元素是否消失/禁用/界面切换。
            # 界面变化形式多样，未见变化不判失败，仅提示人工核对。
            self._interruptible_sleep(0.5)
            note = ""
            try:
                after = self._observe_model()
                still = screen_model.match_element(after, hit.name, hit.type, 1)
                changed = (still is None or not still.enabled
                           or after.window_title != model.window_title)
                note = "点击后界面已变化" if changed else \
                    "点击已执行，但界面未见明显变化，请人工核对是否生效"
            except Exception:  # noqa: BLE001 - 验证失败不影响动作本身的成功判定
                note = "点击已执行（动作后观察失败，已跳过验证）"
            return f"已定位元素 [{hit.type_cn()}] {hit.name or '（无文字）'}" \
                   f"（{hit.cx},{hit.cy}）并{msg}；{note}"
        if self._stop.is_set():
            raise RuntimeError("任务已被用户中止")
        raise agent_loop.ElementNotFoundError(
            f"屏幕上找不到元素「{text or type_hint}」（已重试 {timeout:g}s）",
            target=text or type_hint)

    def _gui_click(self, x: int, y: int, button: str = "left",
                   clicks: int = 1) -> str:
        """按拟人开关选择点击实现（两种实现都含故障保险）。"""
        from dandanzhushou.core.automation import human_input, input_ops
        if self.allow_human:
            return human_input.human_click(x, y, button, clicks)
        return input_ops.mouse_click(x, y, button, clicks)

    def _exec_input(self, t: str, p: dict) -> str:
        if not self.allow_input:
            raise RuntimeError(
                "系统级键鼠控制未启用：请在「设置 → 自动化偏好 → 键鼠控制」中"
                "显式开启后再执行含 input_* 步骤的任务。紧急中止方式：运行中"
                "把鼠标甩到屏幕左上角。")
        from dandanzhushou.core.automation import human_input, input_ops

        def _xy(prefix: str = "") -> tuple[str | None, str | None]:
            return p.get(prefix + "x"), p.get(prefix + "y")

        def _num(v):
            """缺省/空白坐标 -> None（不能用 str(None)，否则 "None" 会被当真值）。"""
            return None if v is None or not str(v).strip() else int(v)

        if t == "input_mouse_move":
            if self.allow_human:
                return human_input.human_move_to(
                    int(p.get("x", 0)), int(p.get("y", 0)))
            return input_ops.move_to(int(p.get("x", 0)), int(p.get("y", 0)))
        if t == "input_mouse_click":
            x, y = _xy()
            return self._gui_click(_num(x), _num(y),
                                   p.get("button", "left"),
                                   int(p.get("clicks", 1)))
        if t == "input_mouse_drag":
            return input_ops.mouse_drag(
                int(p.get("x1", 0)), int(p.get("y1", 0)),
                int(p.get("x2", 0)), int(p.get("y2", 0)),
                int(p.get("duration_ms", 400)), p.get("button", "left"))
        if t == "input_mouse_scroll":
            x, y = _xy()
            return input_ops.mouse_scroll(
                int(p.get("amount", 0)), _num(x), _num(y))
        if t == "input_type":
            x, y = _xy()
            nx, ny = _num(x), _num(y)
            if nx is not None and ny is not None:
                self._gui_click(nx, ny)
            if self.allow_human:
                return human_input.human_type_text(p.get("text", ""))
            return input_ops.type_text(p.get("text", ""))
        if t == "input_key":
            return input_ops.press_key(p.get("key", ""))
        if t == "input_hotkey":
            return input_ops.hotkey(p.get("keys", ""))
        if t == "input_screen_capture":
            return input_ops.capture_screen(p.get("path", ""))
        raise ValueError(f"未知键鼠步骤：{t}")

    # 智能搜索：AI 只负责给出优先顺序，所有候选都会被真实点开、读整页、
    # 判断一遍（模型没排到的按原顺序补在末尾），试完才判这条路走不通。
    # 页面本身不可用、但 AI 判断「真正入口在页面内某条链接」时，最多跟进层数。
    # 导航站常有多级跳板（导航页→分类页→详情页→真实入口），层数太少会
    # 在到达真实入口前就放弃；10 层仍是有限值，走进死路也只会多试几次。
    _AI_FOLLOW_ROUNDS = 10

    def _exec_web(self, step: Step) -> str:
        if self.web_bridge is None:
            raise RuntimeError("网页自动化模块不可用（浏览器内核未初始化）")
        if step.type == "web_search":
            mode = str(step.params.get("open", "")).strip().lower()
            # 留空即「自动挑选并打开可用入口」：用户说「打开镜像网站」时要的
            # 是能真正用的入口，而不是搜索结果列表本身；明确写 0 才只停
            # 在结果页。这样不依赖模型记得写 open="ai"。
            if mode in ("", "ai"):
                return self._exec_web_search_ai(step)
        # 凭据引用 ${站点:field} 已在每步执行前由 _resolve_step_refs 统一解析
        result = self.web_bridge.submit(step.to_dict())
        if not result.get("ok"):
            # 可重规划失败：把（已含原因诊断的）错误交给规划器，由它自行决定
            # 换用什么做法（例如联网搜索可用的镜像/替代入口），而不是直接终止
            raise agent_loop.WebAccessFailure(
                result.get("message", "网页操作失败"),
                url=str(step.params.get("url", "")))
        return result.get("message", "")

    def _exec_web_search_ai(self, step: Step) -> str:
        """``web_search`` 的 ``open="ai"``：AI 挑候选 + 打开后页面校验。

        完整链路（全部基于搜索结果里的真实条目，不猜网址/序号）：

        1. 打开结果页并收集候选（``web_search + collect`` 内部步骤）；
        2. 把候选交给 AI 排序（未注入回调或模型无结论时按原始顺序降级）；
        3. 按顺序逐条打开**全部**候选（模型没排到的按原顺序补在末尾）：
           打不开就试下一条；
        4. 打开后滚动读整页，再交给 AI 校验是否真是可用入口；入口在页内
           某条链接时就继续跟进（最多 ``_AI_FOLLOW_ROUNDS`` 层）；
        5. 全部失败则抛 :class:`WebAccessFailure`，进入既有的网页重规划通道。
        """
        if self.web_bridge is None:
            raise RuntimeError("网页自动化模块不可用（浏览器内核未初始化）")
        query = str(step.params.get("query", ""))
        site = str(step.params.get("site", ""))
        target = str(step.params.get("target") or self._web_failure_target
                     or query)

        # 镜像搜索全程在后台进行：不弹出浏览器窗口，进度只走任务简述日志，
        # 避免窗口反复出现/闪烁打扰用户。找到可用入口或全部失败后再恢复显示。
        self.web_bridge.submit({
            "type": "web_set_silent", "params": {"silent": "1"}})
        try:
            return self._run_mirror_search(step, query, site, target)
        finally:
            self.web_bridge.submit({
                "type": "web_set_silent", "params": {"silent": "0"}})

    def _run_mirror_search(self, step: Step, query: str, site: str,
                           target: str) -> str:
        """镜像搜索的实际执行体（在静默模式下运行）。

        完整链路：打开结果页收候选 → AI 排序 → 逐条真实点击打开 → 滚动读
        整页 → AI 校验是否可用入口 → 不可用就跟进页内链接（含纯文本网址）。
        """
        result = self.web_bridge.submit({
            "type": "web_search",
            "name": step.name,
            "params": {"query": query, "site": site, "collect": "6"},
        })
        if not result.get("ok"):
            raise agent_loop.WebAccessFailure(
                result.get("message", "搜索结果页打开失败"), url=target)
        head = str(result.get("message", ""))
        candidates = [c for c in (result.get("candidates") or [])
                      if isinstance(c, dict) and str(c.get("href", "")).strip()]
        if not candidates:
            raise agent_loop.WebAccessFailure(
                f"{head}\n搜索结果里没有可用候选，无法自动寻找替代入口。",
                url=target)

        self.log_message.emit(
            "info", f"  🔍 已取得 {len(candidates)} 条真实候选，开始筛选…")
        order: list[int] | None = None
        if self.candidate_picker is not None:
            try:
                order = self.candidate_picker(
                    target, candidates, cancel_check=self._stop.is_set)
            except Exception as exc:  # noqa: BLE001 - AI 失败不等于任务失败
                self.log_message.emit(
                    "warn", f"  AI 挑选候选失败（{exc}），按搜索结果顺序尝试。")
        picks: list[int] = []
        for item in order or []:
            try:
                index = int(item)
            except (TypeError, ValueError):
                continue
            if 1 <= index <= len(candidates) and index not in picks:
                picks.append(index)
        if not picks:
            # 用户配了 AI 却没能参与（模型名/密钥/网络错误）：绝不偷偷改用
            # 规则冒充「智能筛选」，如实报错让用户修正配置后再来
            ai_error = self._call_meta(self.candidate_picker, "last_error")
            if self.candidate_picker is not None and ai_error:
                raise agent_loop.WebAccessFailure(
                    f"{head}\n外部 AI 未能参与候选判断：{ai_error}\n"
                    "请到「设置 → AI 引擎」核对接口地址、模型名与密钥"
                    "（可用「测试连接」验证），修正并保存后重试。",
                    url=target)
            # 完全没有可用 AI（纯离线且模型未就绪）时才用规则兜底：
            # ①推广位排到最后（标题里常带目标站名，最容易误点）；
            # ②再按 URL 形态分降序（HTTPS/正常域名优先），同分保持原序。
            ranked = sorted(
                range(1, len(candidates) + 1),
                key=lambda i: (
                    bool(candidates[i - 1].get("promoted")),
                    -url_shape_score(str(candidates[i - 1].get("href", "")))))
            picks = ranked
            promoted = sum(1 for c in candidates if c.get("promoted"))
            if promoted:
                self.log_message.emit(
                    "info", f"  已把 {promoted} 条推广/广告结果排到最后。")
            self.log_message.emit(
                "warn", "  当前没有可用的 AI，已临时按离线上网特征"
                        f"（HTTPS、域名形态）尝试 {len(picks)} 条候选。")
        else:
            # 证明这次筛选确实由 AI 完成：显示真实调用次数与 token 用量
            note = self._call_meta(self.candidate_picker, "last_call_note")
            if note:
                self.log_message.emit("info", f"  ✓ {note}")
        # AI 只给优先顺序；把它没排到的候选按原始顺序补在末尾，保证结果页
        # 里的每一条链接都被真实点开、读过、判断过，全部失败才换路线
        picks += [i for i in range(1, len(candidates) + 1) if i not in picks]

        failures: list[str] = []
        for index in picks:
            if self._stop.is_set():
                raise RuntimeError("任务已停止，已放弃候选尝试")
            cand = candidates[index - 1]
            href = str(cand.get("href", "")).strip()
            label = " ".join(str(cand.get("text", "")).split())[:60]
            self.log_message.emit(
                "info", f"  → 尝试点击第 {index} 条「{label}」：{href}")
            # 真实点击结果页上的第 N 条链接（浏览器自己走跳转链），而不是
            # 直接按提取到的 href 另开导航；新标签链接由点击步骤内部兜底。
            clicked = self.web_bridge.submit({
                "type": "web_result_click", "params": {"index": str(index)},
            })
            if not clicked.get("ok"):
                failures.append(
                    f"第 {index} 条点不开（{clicked.get('message', '')}）")
                self.log_message.emit(
                    "warn", f"  ↳ 第 {index} 条点不开，试下一条。")
                continue
            opened = str(clicked.get("message", ""))

            # 打开后先向下滚动加载整篇正文，再由 AI 结合「整页语义 + 域名」
            # 判断它到底是不是该目标的可用入口；若只是介绍/汇总文章，就按
            # AI 指出的页面内链接继续跟进进入再判断（最多 _AI_FOLLOW_ROUNDS
            # 层）。整条链路不猜网址、不猜序号，只操作真实存在的元素。
            page = self._read_page_for_judge()
            followed = 0
            accepted: tuple | None = None
            while True:
                # 跟进可能连续走十层，每层都要能立刻响应用户的「停止」
                if self._stop.is_set():
                    raise RuntimeError("任务已停止，已放弃候选尝试")
                if not page.get("ok"):
                    if (self.page_entry_judge is None
                            and self.page_judge is None):
                        # 没有任何 AI 校验器时，页面已打开就以它为准：
                        # 摘要读不到不等于入口不可用（旧行为，避免误判失败）
                        accepted = (href, "", opened, None, None)
                        break
                    failures.append(
                        f"第 {index} 条页面读取失败（{page.get('message', '')}）")
                    self.log_message.emit(
                        "warn", f"  ↳ 第 {index} 条页面读取失败，试下一条。")
                    break
                final_url = str(page.get("url") or "")
                page_title = str(page.get("title") or "")
                page_text = str(page.get("text") or "")
                links = [x for x in (page.get("links") or [])
                         if isinstance(x, dict)]
                # AI 判断的对象是点击后真正打开的页面，而候选 href 只用于展示
                judge_url = final_url or href
                # 「镜像/替代入口」不能就是原站本身：打开后仍是目标域名，说明
                # 只是又把官网开了一遍（实测用户选镜像站却反复回到 GitHub 官网）
                target_host = self._site_host(target)
                if target_host and self._site_host(judge_url) == target_host:
                    failures.append(f"第 {index} 条打开的就是目标站点本身")
                    self.log_message.emit(
                        "warn",
                        f"  ↳ 第 {index} 条打开的就是原站本身，不是镜像/替代入口，"
                        "试下一条。")
                    break

                report, fail_reason = self._score_candidate(
                    target, index, judge_url, page)
                if fail_reason:
                    failures.append(fail_reason)
                    break
                trust_note = ""
                if report is not None:
                    trust_note = report.summary()
                    if report.reasons:
                        trust_note += "；" + "；".join(report.reasons[:3])

                verdict, follow = self._judge_entry(
                    target, judge_url, page_title, page_text, links, trust_note)
                if verdict is True:
                    accepted = (judge_url, page_title, opened, report, True)
                    break
                if verdict is None:
                    # AI 缺席/无结论：沿用旧行为，不因校验器缺席而判失败
                    accepted = (judge_url, page_title, opened, report, None)
                    break
                if follow and followed < self._AI_FOLLOW_ROUNDS:
                    if self._stop.is_set():
                        raise RuntimeError("任务已停止，已放弃候选尝试")
                    followed += 1
                    # 取 AI 选中的那条页内入口（可能是可点击链接，也可能是
                    # 页面上以纯文本写出、需要复制粘贴的网址），把 href 与
                    # 类型一起传给 web_link_click：文本网址直接打开，可点击
                    # 链接走真实点击。
                    flink = (links[follow - 1]
                             if 1 <= follow <= len(links) else {})
                    fhref = str(flink.get("href", "")).strip()
                    fkind = str(flink.get("kind") or "link").strip()
                    self.log_message.emit(
                        "info",
                        f"  ↳ AI 判断真正入口在页面内第 {follow} 条"
                        f"（{'文本网址' if fkind == 'text_url' else '链接'}："
                        f"{fhref}），跟进进入后重新判断…")
                    jumped = self.web_bridge.submit({
                        "type": "web_link_click",
                        "params": {"index": str(follow),
                                   "url": fhref, "kind": fkind},
                    })
                    if not jumped.get("ok"):
                        failures.append(
                            f"第 {index} 条页内入口链接点不开"
                            f"（{jumped.get('message', '')}）")
                        self.log_message.emit(
                            "warn", "  ↳ 页内入口链接点不开，试下一条候选。")
                        break
                    opened = str(jumped.get("message", "")) or opened
                    page = self._read_page_for_judge()
                    continue
                failures.append(f"第 {index} 条不是可用入口")
                self.log_message.emit(
                    "warn",
                    f"  ↳ 第 {index} 条未通过校验（不是可用镜像/替代入口），"
                    "试下一条。")
                break

            if accepted is None:
                continue
            judge_url, page_title, opened, report, verdict = accepted
            audit.record("WEB_AI_MIRROR", extra={
                "index": index, "candidates": len(candidates),
                "verdict": "pass" if verdict else "unknown",
                "trust": report.summary() if report is not None else "n/a",
                "target": target[:160]})
            # 记下这次搜索的目标词：后续若出现「再按文字点一次结果」的
            # 冗余步骤，可识别出来并跳过（入口已经自动打开并校验过）
            self._web_entry_terms = [
                t for t in re.split(r"[\s,，、;；/|]+", query) if len(t) >= 2]
            name = page_title or label
            if report is not None:
                trust_note = f"可信度：{report.summary()}"
                basis = [r for r in report.reasons
                         if not r.startswith("域名历史")]
                if basis:
                    trust_note += "，" + "；".join(basis[:2])
                else:
                    trust_note += "，证书有效、域名与内容均未见异常"
            else:
                trust_note = "可信度：未评估（未启用离线评估器）"
            tail = ("AI 已校验为可用入口" if verdict
                    else "AI 未给出校验结论，按已打开页面继续")
            self._web_entry_url = judge_url
            return (f"{head}\n已选第 {index} 条「{name}」作为可用入口"
                    f"——这是目标站点的镜像/替代入口，网址：{judge_url}"
                    f"（{trust_note}）。{opened}\n{tail}")

        # 全部候选失败：把视图带回搜索结果页再抛出。否则窗口停在最后一条
        # 失败候选的页面上，而提示文案说的是「已打开：搜索结果页」——两者
        # 不一致（GUI 实测复现：日志称已打开 bing 搜索页，窗口却停在最后
        # 打开的 GitHub Wiki 候选页）。回到结果页也让用户能手动挑入口。
        try:
            from dandanzhushou.ai.site_knowledge import build_search_url
            self.web_bridge.submit({
                "type": "web_open",
                "params": {"url": build_search_url(query, site)}})
        except Exception:  # noqa: BLE001 - 回位失败不掩盖真正的失败结论
            pass
        raise agent_loop.WebAccessFailure(
            f"{head}\n已尝试 {len(picks)} 条候选，均打不开或未通过页面校验："
            + "；".join(failures),
            url=target)

    def _read_page_for_judge(self) -> dict:
        """读取当前页面：先向下滚动加载整篇，再取正文与页内可点击链接。"""
        if self.web_bridge is None:
            return {"ok": False, "message": "网页自动化模块不可用"}
        return self.web_bridge.submit({
            "type": "web_page_digest",
            "params": {"chars": "6000", "scroll": "1"},
        })

    def _score_candidate(self, target: str, index: int, judge_url: str,
                         digest: dict) -> tuple:
        """可信度评估 + 日志。返回 (report, 失败原因)；失败原因为空表示放行。

        安全底线永远保留：证书不可信/过期/域名不匹配（``blocked``）直接过滤，
        不交给模型；密码框只降权（真正的镜像服务天然带登录框，硬封会误杀），
        其余情况评分只作为参考，是否可用由 AI 结合整页内容判断。
        """
        report = None
        if self.trust_scorer is not None:
            try:
                report = self.trust_scorer(judge_url, digest, target)
            except Exception as exc:  # noqa: BLE001 - 评估失败不误杀
                self.log_message.emit(
                    "warn", f"  可信度评估失败（{exc}），跳过评分环节。")
        if report is None:
            return None, ""
        if report.blocked:
            reason = "；".join(report.reasons[:2]) or "综合评分过低"
            self.log_message.emit(
                "warn",
                f"  ↳ 第 {index} 条被过滤：可信度{report.summary()}，{reason}。")
            return report, f"第 {index} 条可信度{report.level}（{reason}）"
        if self.page_entry_judge is not None or self.page_judge is not None:
            # AI 可用：可信度只作为给用户看的参考，页面内容是否可用由模型
            # 自己判断（不用规则替它做决定）
            self.log_message.emit(
                "info",
                f"  ↳ 可信度参考：{report.summary()}"
                "（内容是否可用交由 AI 判断）")
        elif report.level in REJECT_LEVELS:
            reason = "；".join(report.reasons[:2]) or "综合评分过低"
            self.log_message.emit(
                "warn",
                f"  ↳ 第 {index} 条被过滤：可信度{report.summary()}，{reason}。")
            return report, f"第 {index} 条可信度{report.level}（{reason}）"
        else:
            self.log_message.emit(
                "info", f"  ↳ 可信度评估：{report.summary()}")
        return report, ""

    def _judge_entry(self, target: str, judge_url: str, title: str,
                     text: str, links: list[dict],
                     trust_note: str) -> tuple:
        """让 AI 判断页面是否可用、或该跟进哪条页内链接。

        返回 ``(usable, follow)``：usable 为 True/False/None（None=无结论），
        follow 为页内链接序号（1 起，0=不跟进）。优先用「整页语义 + 链接
        清单」的入口判断器；未注入时退回旧的布尔校验器。
        """
        if self.page_entry_judge is not None:
            try:
                verdict = self.page_entry_judge(
                    target, judge_url, title, text, links,
                    trust=trust_note, cancel_check=self._stop.is_set)
            except Exception as exc:  # noqa: BLE001 - 按无结论处理
                self.log_message.emit(
                    "warn", f"  AI 校验页面失败（{exc}），按已打开页面继续。")
                return None, 0
            if isinstance(verdict, dict):
                usable = verdict.get("usable")
                # AI 可能把序号写成「下一层」「-1」之类；非数字/负数一律按
                # 「不跟进」处理——既不能让坏输出把校验流程抛崩，也不能拿
                # 非法序号去点真实页面链接。超出真实链接数的正数仍交给
                # 真实点击判定（点不开自然换候选），保留原有兜底。
                try:
                    follow = int(verdict.get("follow") or 0)
                except (TypeError, ValueError):
                    follow = 0
                if follow < 0:
                    follow = 0
                reason = str(verdict.get("reason") or "").strip()
                if reason:
                    self.log_message.emit("info", f"  ↳ AI 判断：{reason}")
                return usable, follow
            if isinstance(verdict, bool):
                return verdict, 0
            return None, 0
        if self.page_judge is not None:
            try:
                verdict = self.page_judge(
                    target, judge_url, title, text,
                    trust=trust_note, cancel_check=self._stop.is_set)
            except Exception as exc:  # noqa: BLE001 - 同上，按无结论处理
                self.log_message.emit(
                    "warn", f"  AI 校验页面失败（{exc}），按已打开页面继续。")
                return None, 0
            return verdict, 0
        return None, 0

    def _auto_web_fallback(self, step: Step,
                           exc: agent_loop.WebAccessFailure,
                           task: Task | None = None) -> str | None:
        """模型规划不出替代做法时，自动检索并打开可用入口。

        只对「打开某个网址失败」的步骤生效，且每个任务最多一次。检索词
        优先由模型自己决定（``search_planner``）；模型不可用时才退回目标
        主机名本身——绝不拼接「镜像」这类固定词模板。
        """
        if step.type != "web_open" or self._web_auto_fallback_used:
            return None
        url = str(getattr(exc, "url", "") or step.params.get("url", "")).strip()
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return None
        host = parsed.netloc.split("@")[-1].split(":")[0]
        if not host:
            return None
        self._web_auto_fallback_used = True
        goal = task.name if task is not None else ""
        failure = " ".join(str(exc).split())[:200]
        query, site = self._decide_search_terms(url, goal, host, failure)
        self.log_message.emit(
            "warn",
            f"  AI 未能给出替代做法，改为自动检索：搜索「{query}」，"
            "再按 AI 判断筛选并打开可用入口…")
        try:
            return self._exec_web_search_ai(
                Step("web_search", {"query": query, "site": site,
                                    "open": "ai", "target": url}))
        except agent_loop.WebAccessFailure as exc2:
            self.log_message.emit("error", f"  自动检索也未找到可用入口：{exc2}")
            return None

    def _decide_search_terms(self, url: str, goal: str,
                             host: str, failure: str = "") -> tuple[str, str]:
        """决定「搜什么词、在哪个搜索站」：优先由 AI 判断。

        ``failure`` 是刚才打不开的具体原因（如证书与域名不匹配=域名可能
        已过期），一并交给模型，它才会去找仍然有效的其他入口。
        AI 不可用时退回目标主机名本身（事实性输入，不做「+镜像」这类
        词模板拼接），并在日志里如实标注这次不是 AI 决定的。
        """
        if self.search_planner is not None:
            try:
                plan = self.search_planner(
                    url, goal, failure=failure,
                    cancel_check=self._stop.is_set)
            except Exception as exc:  # noqa: BLE001 - AI 失败不阻断兜底
                self.log_message.emit(
                    "warn", f"  AI 生成搜索策略失败（{exc}）。")
                plan = None
            if isinstance(plan, dict):
                queries = [str(q).strip() for q in (plan.get("queries") or [])
                           if str(q).strip()]
                if queries:
                    note = self._call_meta(self.search_planner, "last_call_note")
                    if note:
                        self.log_message.emit("info", f"  ✓ {note}")
                    return queries[0], str(plan.get("engine") or "")
        self.log_message.emit(
            "warn", "  当前没有可用的 AI，检索词改用目标主机名本身。")
        return host, ""

    @staticmethod
    def _site_host(url: str) -> str:
        """取比较用的站点主机名（去 www、端口与用户信息；非 URL 返回空串）。"""
        host = urlparse(str(url or "")).netloc.split("@")[-1].split(":")[0].lower()
        return host[4:] if host.startswith("www.") else host

    @staticmethod
    def _call_meta(callback, attr: str) -> str:
        """读取回调所属对象上的状态（如 AIEngine.last_error / last_call_note）。

        装配层注入的是 ``self.ai.pick_candidate`` 这类绑定方法，``__self__``
        就是 AIEngine 实例；测试里的普通函数没有该属性，返回空串即可。
        """
        owner = getattr(callback, "__self__", None)
        return str(getattr(owner, attr, "") or "").strip()

    def _redundant_screen_click(self, step: Step) -> str:
        """识别「智能搜索已自动打开入口后，再按文字点搜索结果」的重复步骤。

        模型过去常输出 ``web_search + wait + screen_click_text(标题文字)``：
        在结果页里按屏幕 OCR 坐标点链接既不准又多余。现在搜索由引擎自己
        真实点开并校验，这类步骤只会在已打开的页面上乱点，按语义跳过。
        只处理无坐标的 ``screen_click_text``，带坐标的点击与网页内 CSS
        点击一律不跳。
        """
        if step.type != "screen_click_text" or not self._web_entry_terms:
            return ""
        text = str(step.params.get("text", "")).strip().lower()
        if not text:
            return ""
        for term in self._web_entry_terms:
            low = term.lower()
            if low and (low in text or text in low):
                return term
        return ""
