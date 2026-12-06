# -*- coding: utf-8 -*-
"""AI 编排引擎：安全闸 -> 规划器（本地大脑 / 外部兼容 AI）-> 任务规划。

- 受全局 AI 开关控制；关闭后对话功能不可用（其余软件功能不受影响）；
- 规划器只有两类：本地语言模型大脑（默认，离线 GGUF）与外部 OpenAI 兼容
  接口；不再存在关键词规则引擎，模型未就绪时明确引导下载/配置，不静默
  用规则假装"理解成功"；
- 模型输出必须通过步骤白名单与站点事实护栏校验；
- 外部 AI 失败时，仅当本机已下载大脑模型才做离线兜底。
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dandanzhushou.ai import brain, file_command, plan_prompt, safety, site_knowledge
from dandanzhushou.ai.brain import BrainClient
from dandanzhushou.ai.remote_llm import RemoteLLM, RemoteLLMError
from dandanzhushou.config import Settings
from dandanzhushou.core import STEP_SCHEMAS, Step, Task
from dandanzhushou.core.agent_loop import ReplanReply, ReplanRequest
from dandanzhushou.core.automation import screen_vision
from dandanzhushou.security import apikey, audit

_HELP = (
    "我可以把你的自然语言变成自动化任务，例如：\n"
    "• 把 “D:/报表.xlsx” 复制到 “E:/备份”\n"
    "• 打开 https://example.com 并截图\n"
    "• 打开某网站后提取页面内容\n"
    "• 打开/重命名/移动/复制带完整路径的文件（无需模型，直接规划）\n"
    "• 启动 notepad 或关闭 notepad.exe\n"
    "• 把“记事本”窗口移动到 100,100 并设置为 800x600\n"
    "你也可以在「任务」页用拖拽方式手工编排。"
)

_BRAIN_GUIDE = (
    "本地 AI 大脑还没准备好，暂时无法把自然语言变成操作步骤。你可以：\n"
    "• 到「设置 → AI 引擎」勾选「启用本地 AI 大脑」并下载模型"
    "（约 1.2GB，下载后完全离线，对话内容不离开电脑）；\n"
    "• 或在同一页面配置外部 AI 兼容接口（如 DeepSeek、通义千问、Kimi 等）。\n"
    "在模型就绪前，你仍可在「任务」页手动编排全部自动化能力。"
)


_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")

# 执行中重规划必须「当场给结论」：任务已跑到一半，不能像对话那样让用户
# 稍后再发一次。模型尚在加载时给一次有界等待（健康态约 36 秒，内存紧张
# 时更久），内存刚不足时再给一小段重试窗口（用户关掉占内存的程序即可恢复）。
_REPLAN_LOAD_WAIT_S = 90.0
_REPLAN_MEM_WAIT_S = 30.0
_REPLAN_POLL_S = 1.0

# 外部 AI 熔断冷却：网络/认证类失败后先停这么久，之后自动重试。
# 之前是「一次失败熔断整个会话」，一次网络抖动就要重启软件才能恢复。
_REMOTE_RETRY_COOLDOWN_S = 60.0


def _char_bigrams(text: str) -> set[str]:
    """相邻两字片段集合（忽略空白），用于粗判两段中文是否有词汇交集。

    只统计两个字符都是 CJK 汉字的二元组：英文/数字不参与，否则模型照抄
    示例句式但替换主题词时（用户「下载STEAM」、回声「搜索STEAM？」），
    拉丁字母 ST/TE/EA/AM 会形成假交集让回声逃逸（2026-10-07 实测）。
    """
    compact = "".join((text or "").split())
    return {compact[i:i + 2] for i in range(len(compact) - 1)
            if _CJK_CHAR_RE.match(compact[i])
            and _CJK_CHAR_RE.match(compact[i + 1])}


@dataclass
class AIResponse:
    text: str
    task: Task | None = None
    blocked: bool = False
    backend: str = "unavailable"        # local_llm / remote / unavailable
    need_confirm: bool = False
    messages: list[dict] = field(default_factory=list)  # 更新后的上下文
    # 自主决策协议（见 plan_prompt 规则 10）：
    decision: str = "act"                # act / clarify / advise / chat
    assumptions: list[str] = field(default_factory=list)
    question: str = ""
    options: list[str] = field(default_factory=list)
    advice: str = ""
    risk_actions: list[str] = field(default_factory=list)  # 永久删除等高危动作


@dataclass
class PlanDecision:
    """规划器一次输出的结构化决策（四态）。None 表示规划器本身不可用。"""
    kind: str                            # act / clarify / advise / chat
    task: Task | None = None
    assumptions: list[str] = field(default_factory=list)
    question: str = ""
    options: list[str] = field(default_factory=list)
    advice: str = ""
    answer: str = ""
    # 模型自报的动作点拆解（自检用，不参与执行；引擎只对照它与 steps 的覆盖度）
    actions: list[str] = field(default_factory=list)


class AIEngine:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.messages: list[dict] = []
        # 给规划器的紧凑对话记忆（区别于给 UI 展示的 messages）：
        # assistant 侧只存模型可理解的摘要，避免把整段 UI 文案塞进上下文。
        # ask() 取最近若干条做指代消解，规划器本身不跨调用保留状态。
        self._dialogue: list[dict] = []
        self._brain = BrainClient()
        self._brain.loaded.connect(self._on_brain_loaded)
        self._remote: RemoteLLM | None = None
        self._remote_failed = False
        self._remote_retry_at = 0.0
        self._remote_note = ""
        # 外部 AI 的真实调用记录（供界面/日志证明「AI 确实参与了判断」）
        self.remote_calls = 0
        self.remote_tokens = 0
        self.last_call_note = ""
        self.last_error = ""
        self._screen_note = ""
        # 最近一次大脑推理失败/输出无效的原因（展示给用户，不再笼统误导成
        # 「去下载模型」——模型文件可能早已就绪，只是加载中/内存不足/输出坏）
        self._brain_note = ""
        # 本轮规划是否被判为「示例回声」（驱动确定性官网恢复，区别于推理
        # 基础设施失败——后者不能假装成可执行计划）
        self._last_plan_echo = False
        # 上一轮追问给出的候选选项，以及用户本轮是否明确选择了其中之一
        self._last_options: list[str] = []
        self._active_selection = ""

    def _on_brain_loaded(self, ok: bool, error: str) -> None:
        if not ok:
            audit.record("BRAIN_LOAD_FAILED", category="ai", extra={"error": error[:200]})

    def reset_backends(self) -> None:
        """设置保存后调用：仅当目标模型变化时才重启大脑（无关设置的保存
        不应导致模型重新加载），同时清掉外部 AI 熔断状态。"""
        wanted = self._desired_brain()
        wanted_key = wanted[2] if wanted else ""
        if self._brain.current_key != wanted_key:
            self._brain.stop()
        self._remote = None
        self._remote_failed = False
        self._remote_retry_at = 0.0
        self.last_error = ""
        self.last_call_note = ""
        self._ensure_brain()

    def _record_remote_call(self, category: str, label: str) -> None:
        """记录一次真正发生的外部 AI 调用与 token 用量。

        用户需要能验证「判断是 AI 做的、不是关键词规则」：这里把每次调用的
        token 计入统计并发一条审计（只记用量，不记对话内容），界面日志会
        显示「外部 AI 已参与候选挑选：本次 N tokens」。
        """
        self.remote_calls += 1
        usage = getattr(self._remote, "last_usage", None) or {}
        total = int(usage.get("total") or 0)
        self.remote_tokens += total
        self.last_error = ""
        self.last_call_note = (
            f"外部 AI 已参与{label}：本次 {total} tokens，"
            f"累计 {self.remote_tokens} tokens / {self.remote_calls} 次调用")
        audit.record("REMOTE_AI_CALL", category=category,
                     extra={"tokens": total,
                            "total_tokens": self.remote_tokens})

    def warmup(self) -> None:
        """应用启动后调用：模型已下载则后台异步加载，让首条对话就能用上大脑。"""
        self._ensure_brain()

    def _remote_ready(self) -> bool:
        """当前是否应尝试外部 AI。

        网络/认证类失败会熔断一段时间（避免每条消息都苦等超时），冷却结束
        后自动重试——一次网络抖动不再需要重启软件。内容类失败（模型这次
        没给出合法 JSON）从不熔断，见 ``RemoteLLMError.fatal``。
        """
        if self.settings.ai_backend != "remote":
            return False
        if self._remote_failed:
            if time.monotonic() < self._remote_retry_at:
                return False
            self._remote_failed = False
            self._remote_note = ""
        return True

    def shutdown(self) -> None:
        """应用退出时释放模型与推理线程。"""
        self._brain.stop()

    def brain_active(self) -> bool:
        """大脑推理线程是否已在运行（供 UI 显示思考耗时提示）。"""
        return bool(self._brain.running)

    def brain_state(self) -> str:
        """大脑加载状态（供 UI 徽标）：stopped/loading/loaded/failed。"""
        return self._brain.load_state

    def _desired_brain(self) -> tuple[str, int, str] | None:
        """根据当前设置返回应加载的本地模型 (路径, n_ctx, 标识)，否则 None。"""
        s = self.settings
        if s.ai_backend == "local":
            # 高级用户显式选择 local 并指定 GGUF：使用自定义模型
            if s.local_model_path:
                return (s.local_model_path, 4096, s.local_model_path)
            return None
        # brain 后端：大脑是唯一离线规划器，以模型文件是否已下载就绪为准；
        # remote 后端：大脑仅作为已下载用户的离线兜底，需同时勾选启用
        want = s.ai_backend == "brain" or (
            s.ai_backend == "remote" and s.local_brain_enabled)
        if want and brain.is_ready(s.local_brain_model):
            spec = brain.get_model(s.local_brain_model)
            return (str(brain.model_file(s.local_brain_model)),
                    spec.n_ctx, s.local_brain_model)
        return None

    def _ensure_brain(self) -> None:
        """按设置懒启动大脑线程（异步加载，不阻塞 UI）。

        加载失败（如内存不足）后线程虽存活但模型不可用，此时允许重新走
        start（预检是即时值）：用户关掉程序释放内存后无需重启软件即可恢复。
        """
        if self._brain.running and self._brain.load_state != "failed":
            return
        wanted = self._desired_brain()
        if wanted is not None:
            self._brain.start(wanted[0], wanted[1], key=wanted[2])

    # ------------------------------------------------------------------
    def ask(self, text: str) -> AIResponse:
        if not self.settings.ai_enabled:
            return AIResponse("AI 功能当前处于关闭状态。可在「设置」中重新开启；"
                              "软件的任务编排、自动化执行等全部功能仍可手动使用。")

        verdict = safety.evaluate(text)
        if verdict.blocked:
            return AIResponse(verdict.message, blocked=True)

        # 纯空白输入：不进对话记忆（否则下方 history[:-1] 会把上一轮真实
        # 追问错位裁掉，追问死循环护栏随之失效）
        if not text or not text.strip():
            return AIResponse("请输入你的需求，我来帮你安排。")

        # 高危但可能合法（关闭防火墙、改注册表等）：安全层给出确定性确认
        # 问题，转 clarify 态请用户确认后再进入规划。既不硬拒合法操作，
        # 也不在未确认时执行——判定由代码完成，不依赖模型概率。
        if verdict.review:
            self.messages.append({"role": "user", "content": text})
            self._dialogue_append("user", text)
            d = PlanDecision("clarify", None, [],
                             verdict.question or "这项操作有一定风险，确认继续吗？",
                             ["确认继续", "取消"])
            return self._reply_clarify(d, "safety")

        # 用户发言先进对话记忆（规划器历史块在构建 prompt 时读取，不含本条
        # 重复——本条作为 user_text 单独出现在 prompt 末尾）
        self._dialogue_append("user", text)
        history = self._dialogue[:-1][-6:]

        # 用户这句是在回答助手上一轮的追问吗？若是，判断他选的是哪个候选
        pending = self._pending_clarify(history)
        self._active_selection = self._match_last_option(text)

        decision: PlanDecision | None = None
        backend = "unavailable"
        self._remote_note = ""
        self._screen_note = ""
        self._last_plan_echo = False
        # 0) 显式本地文件指令：动作与绝对路径都明确时，直接生成白名单步骤，
        #    不依赖语言模型（大脑未下载/加载失败也能用），也不做意图猜测。
        command = file_command.parse(text)
        if command is not None:
            self.messages.append({"role": "user", "content": text})
            audit.record("PLAN_FILE_COMMAND", category="ai")
            return self._reply_act(
                PlanDecision("act", command.task, list(command.assumptions)),
                "file_command")
        # 屏幕理解：用户已授权且话术中涉及当前屏幕时，先做本机 OCR，
        # 把「文字 + 坐标」提供给规划器（截图不出本机）
        screen_ctx = self._maybe_screen_context(text)

        # 1) 外部 OpenAI 兼容 AI（用户显式配置后才走网络；失败熔断本次会话）
        if self._remote_ready():
            decision = self._try_remote_llm(text, screen_ctx, history)
            if decision is not None:
                backend = "remote"

        # 2) 本地大脑：brain/local 模式的唯一规划路径；remote 模式下仅当
        #    本机已下载模型且用户允许时作为离线兜底
        if decision is None:
            self._brain_note = ""
            self._ensure_brain()
            wanted = self._desired_brain()
            if wanted is not None:
                state = self._brain.load_state
                if state == "loading":
                    # 模型仍在后台加载（低配机约 1 分钟，内存紧张时更久）：
                    # 绝不能排队干等，更不能误导用户「去下载模型」
                    backend = "loading"
                elif state == "failed":
                    backend = "brain_failed"
                    self._brain_note = self._brain.load_error
                elif not self._brain.running:
                    # start() 静默失败（典型：自定义 GGUF 路径已失效，文件被
                    # 删除/改名后 start 因 exists() 直接 return False 且不改
                    # 状态）。这不是「模型在线但本次失败」，按不可用引导，
                    # 绝不能给出与事实相反的「无需重新下载」提示
                    backend = "unavailable"
                else:
                    decision = self._try_brain(text, screen_ctx, history)
                    if decision is not None:
                        backend = "local_llm"
                    else:
                        # 模型在线但本次无有效产出（推理异常/坏 JSON/回声）
                        backend = "plan_failed"

        # 3) 自检式一次修正：模型自己列出了多个动作点，steps 却只有打开类
        #    动作时，把**它自己的动作清单**回喂请同后端重规划一次——语义
        #    判断全部仍由模型完成，代码不提供任何关键词到动作的映射。
        decision = self._self_critic_if_needed(
            decision, text, screen_ctx, history, backend)

        # 4) 追问死循环护栏：用户刚回答了上一轮追问，模型却把同一个问题
        #    原样再问一遍（内存紧张时 1.7B 会确定性照抄）→ 拒绝重复并
        #    转入确定性恢复/明确告知，绝不能把同一追问弹第二次。
        loop_broken = False
        if (decision is not None and decision.kind == "clarify"
                and pending and self._same_question(decision.question,
                                                    pending[0])):
            audit.record("PLAN_CLARIFY_LOOP", category="ai")
            self._brain_note = "模型重复追问了同一个问题"
            decision = None
            loop_broken = True

        self.messages.append({"role": "user", "content": text})

        # 回声/追问循环都属于「模型应答了但内容无效」：若原始需求唯一提到
        # 一个已知官网，直接打开它作为安全第一步（确定性事实表，不做其他
        # 意图猜测）。加载中/加载失败等基础设施问题不走这个恢复。
        if decision is None and (self._last_plan_echo or loop_broken):
            target = pending[1] if pending else text
            recovered = self._recover_open_named_site(target)
            if recovered is not None:
                decision = recovered

        # 规划器不可用/未产出：按真实原因给不同口径——加载中请稍后重发、
        # 加载失败给原因、模型在线但本次失败请重试，只有「真没模型」才引导
        # 下载。注意与 clarify 区分——模型主动「读不懂/信息不足」是正常决策。
        if decision is None:
            reason = "clarify_loop" if loop_broken else backend
            reply = self._no_planner_reply(reason)
            self.messages.append({"role": "assistant", "content": reply})
            return AIResponse(reply, backend=backend, messages=self.messages,
                              need_confirm=True)

        # 规划器「空决策」失败兜底：双温度都 1-token 早退（{}）或没给出任何
        # 可执行内容、也没有明确追问时，若用户话术中唯一明确提到一个已知
        # 官网，就直接打开它作为安全的第一步（基于事实表数据，不做其他意图
        # 猜测）。模型真的提出了澄清问题时绝不覆盖。
        if decision.kind == "clarify" and not decision.question:
            recovered = self._recover_open_named_site(text)
            if recovered is not None:
                decision = recovered

        if decision.kind == "clarify":
            return self._reply_clarify(decision, backend)
        if decision.kind == "advise":
            return self._reply_advice(decision, backend)
        if decision.kind == "chat":
            return self._reply_chat(decision, backend)
        return self._reply_act(decision, backend)

    def _reply_act(self, d: PlanDecision, backend: str) -> AIResponse:
        task = d.task
        lines = "\n".join(f"  {i + 1}. {s.display_name()}"
                          for i, s in enumerate(task.steps))
        parts = []
        notes = [n for n in (self._screen_note, self._remote_note) if n]
        if notes:
            parts.append("⚠️ " + "\n".join(notes))
        if d.assumptions:
            assume = "\n".join(f"  • {a}" for a in d.assumptions)
            parts.append(f"🤔 我按以下理解执行（不对可直接纠正）：\n{assume}")
        risk = self._risk_scan(task)
        if risk:
            parts.append("⛔ 本计划含永久删除操作，点「立即执行」时会再次请你确认。")
        parts.append(f"已为你规划好任务：\n{lines}\n\n"
                     "你可以「立即执行」或「保存为任务」后在编辑器中调整。")
        reply = "\n\n".join(parts)
        self._remember_assistant(
            f"已规划任务「{task.name}」："
            + "、".join(self._step_brief(s) for s in task.steps))
        self.messages.append({"role": "assistant", "content": reply})
        return AIResponse(reply, task=task, backend=backend,
                          messages=self.messages, decision="act",
                          assumptions=list(d.assumptions),
                          risk_actions=risk)

    def _reply_clarify(self, d: PlanDecision, backend: str) -> AIResponse:
        question = d.question or (
            "我没太明白你想让我在电脑上做什么，可以再说具体一点吗？"
            "例如：打开某个网站、复制某个文件、搜索某个内容。")
        # 追问的候选选项必须进对话记忆：用户下一轮回答「KK GitHub」时，
        # 规划器需要知道这是他刚给的选项之一，而不是又去理解成 GitHub 官网
        memory = f"（向用户追问）{question}"
        if d.options:
            memory += "\n候选选项：" + "、".join(d.options)
        self._remember_assistant(memory)
        self._last_options = [str(o).strip() for o in d.options if str(o).strip()]
        self.messages.append({"role": "assistant", "content": question})
        return AIResponse(question, backend=backend, messages=self.messages,
                          decision="clarify", question=question,
                          options=list(d.options))

    def _reply_advice(self, d: PlanDecision, backend: str) -> AIResponse:
        advice = d.advice
        self._remember_assistant(advice)
        self.messages.append({"role": "assistant", "content": advice})
        return AIResponse(advice, backend=backend, messages=self.messages,
                          decision="advise", advice=advice)

    def _reply_chat(self, d: PlanDecision, backend: str) -> AIResponse:
        answer = d.answer
        self._remember_assistant(answer)
        self.messages.append({"role": "assistant", "content": answer})
        return AIResponse(answer, backend=backend, messages=self.messages,
                          decision="chat")

    # ------------------------------------------------------------------
    # 对话记忆（紧凑摘要，喂给规划器做指代消解）
    def _dialogue_append(self, role: str, content: str) -> None:
        content = (content or "").strip()
        if content:
            self._dialogue.append({"role": role, "content": content})
        # 只保留最近 12 条（约 6 轮），防止长会话上下文无限膨胀。裁剪必须放
        # 在这里而不是只放在 _remember_assistant：规划器不可用（加载中/失败）
        # 的分支只 append user 消息、从不走 _remember_assistant，会话一长就会
        # 无上限增长（2026-10-17 静态审计发现）。
        if len(self._dialogue) > 12:
            self._dialogue = self._dialogue[-12:]

    def _remember_assistant(self, content: str) -> None:
        self._dialogue_append("assistant", content)

    @staticmethod
    def _step_brief(step: Step) -> str:
        params = ",".join(f"{k}={v}" for k, v in step.params.items())
        return f"{step.type}({params})" if params else step.type

    @staticmethod
    def _risk_scan(task: Task) -> list[str]:
        """代码级风险扫描（不依赖模型自报）：仅永久删除需要执行前二次确认。

        回收站删除可恢复，不打扰；系统目录删除在执行层另有硬防护。
        """
        risks = []
        for step in task.steps:
            if step.type != "file_delete":
                continue
            if str(step.params.get("permanent", "")).strip().lower() in (
                    "true", "1", "yes", "是"):
                risks.append(
                    f"永久删除（不进回收站，无法恢复）：{step.params.get('src', '')}")
        return risks

    def _no_planner_reply(self, reason: str = "unavailable") -> str:
        """所有规划器都不可用/未产出时的明确引导（不再用规则静默兜底）。

        reason 区分真实原因，避免「模型已就绪却被引导去下载」的误导：
        - loading：模型在后台加载中，请稍后重发；
        - brain_failed：加载失败（如内存不足），给具体原因；
        - plan_failed：模型在线但本次推理无有效产出，请重试；
        - unavailable：按当前后端给下载/配置口径（brain/local/remote）。
        """
        notes = [n for n in (self._screen_note, self._remote_note) if n]
        parts = []
        if notes:
            parts.append("⚠️ " + "\n".join(notes))
        if reason == "loading":
            parts.append(
                "🧠 本地大脑还在后台加载模型（首次启动约 1 分钟，电脑较忙或"
                "内存紧张时可能更久）。模型已经在你电脑上，**不需要重新下载**。"
                "请稍等一会儿，把这句话再发一次，我就能直接帮你处理。\n"
                "如果等超过 3 分钟还没加载好，我会直接告诉你失败原因"
                "（通常是内存不足），不会让你一直干等。")
            parts.append(_HELP)
            return "\n\n".join(parts)
        if reason == "brain_failed":
            cause = self._brain_note or "原因未知"
            parts.append(
                f"🧠 本地大脑没能启动：{cause}\n"
                "处理好后把这句话再发一次即可（同一会话内会自动重试加载）；"
                "你也可以在「设置 → AI 引擎」配置外部 AI 兼容接口"
                "（如 DeepSeek、通义千问、Kimi 等）。")
            parts.append(_HELP)
            return "\n\n".join(parts)
        if reason == "plan_failed":
            detail = f"（{self._brain_note}）" if self._brain_note else ""
            parts.append(
                "🧠 本地大脑这次没能给出可用的计划" + detail + "。\n"
                "模型就在你电脑上、无需重新下载：请把这句话直接再发一次，"
                "或换个说法描述你想做的事；若多次失败，通常是内存不足所致——"
                "请关闭一些占内存的程序后重试，或在「设置 → AI 引擎」改用"
                "外部 AI 兼容接口。")
            parts.append(_HELP)
            return "\n\n".join(parts)
        if reason == "clarify_loop":
            parts.append(
                "🧠 抱歉，我在同一个问题上打转，没能接住你的选择。\n"
                "请换个说法直接描述目标（例如把具体网址发给我，或说明要在"
                "电脑上做的下一步）；这个情况通常是内存紧张导致本地大脑"
                "输出退化——关闭一些占内存的程序后重试，或在「设置 → AI "
                "引擎」改用外部 AI 兼容接口（如 DeepSeek、通义千问、Kimi）"
                "会更稳。")
            parts.append(_HELP)
            return "\n\n".join(parts)
        kind = self.settings.ai_backend
        if kind == "local":
            if not self.settings.local_model_path:
                parts.append("你选择了自定义本地模型，但还没有指定 GGUF 文件："
                             "请到「设置 → AI 引擎 → 本地模型(GGUF)」选择模型文件。")
            else:
                parts.append("本地 AI 大脑（自定义 GGUF）未就绪：请确认模型文件"
                             "路径有效、文件未损坏且已成功加载；或在「设置 → AI "
                             "引擎」配置外部 AI 兼容接口作为替代。在模型就绪前，"
                             "你仍可在「任务」页手动编排全部自动化能力。")
        elif kind == "remote":
            if self.settings.remote_base_url and self.settings.remote_model:
                parts.append(
                    "外部 AI 已配置但未能返回可执行计划。请依次核对：①接口地址"
                    "与模型名是否与你的服务商一致；②API 密钥是否有效、账户余额"
                    "是否充足；③到「设置 → AI 引擎 → 外部 AI」点「测试连接」"
                    "确认可用。修正并保存后即可恢复完整规划能力。")
            else:
                parts.append(
                    "你选择了外部 AI，但尚未完整配置：请在「设置 → AI 引擎」"
                    "填写接口地址、模型名与密钥，并点「测试连接」验证。")
        elif kind in ("brain", ""):
            parts.append(_BRAIN_GUIDE)
        parts.append(_HELP)
        return "\n\n".join(parts)

    # ------------------------------------------------------------------
    def _maybe_screen_context(self, text: str) -> str | None:
        """已授权且话术中涉及当前屏幕时，做一次本机 OCR 并生成文字上下文。

        外部 AI 与本地大脑拿到的上下文完全相同（文字+坐标，无图像）；
        识别失败时降级为无图规划，不阻断对话。
        """
        if not getattr(self.settings, "screen_vision_enabled", False):
            return None
        if not screen_vision.needs_screen_context(text):
            return None
        try:
            info = screen_vision.recognize()
            audit.record("SCREEN_OCR", category="plan",
                         extra={"lines": len(info.lines)})
            return screen_vision.describe(info)
        except Exception as exc:  # noqa: BLE001 - 识别失败降级为无图规划
            self._screen_note = f"屏幕识别暂不可用，计划未结合当前画面：{exc}"
            return None

    def _match_last_option(self, text: str) -> str:
        """用户这句话是否明确选择了上一轮追问里的某个候选。

        只做「完全相等 / 一方包含另一方」的浅匹配，命中后原样返回该选项，
        由规划器决定怎么执行；匹配不到返回空串（不猜）。
        """
        low = (text or "").strip().lower()
        if len(low) < 2:            # 单字符回答太含糊，不做匹配
            return ""
        for option in self._last_options:
            opt = option.strip()
            opt_low = opt.lower()
            if opt_low and (opt_low == low or opt_low in low or low in opt_low):
                return opt
        return ""

    def _try_brain(self, text: str, screen_ctx: str | None = None,
                   history: list[dict] | None = None,
                   feedback: str = "") -> "PlanDecision | None":
        return self._plan_with_brain(
            plan_prompt.build_plan_prompt(
                text, screen_ctx, history, feedback,
                selection=self._active_selection),
            text)

    def _try_remote_llm(self, text: str, screen_ctx: str | None = None,
                        history: list[dict] | None = None,
                        feedback: str = "") -> "PlanDecision | None":
        return self._plan_with_remote(
            plan_prompt.build_plan_prompt(
                text, screen_ctx, history, feedback,
                selection=self._active_selection),
            text)

    # 只算「打开/启动 + 等待/置前」的步骤类型：出现任何其他类型都说明计划
    # 已覆盖打开之后的动作（web_screenshot 也算实质动作，不在此集合内）
    _OPENING_ONLY_TYPES = {"web_open", "app_start", "wait", "window_focus"}

    def _self_critic_if_needed(self, decision: "PlanDecision | None",
                               text: str, screen_ctx: str | None,
                               history: list[dict] | None,
                               backend: str) -> "PlanDecision | None":
        """模型动作点自检与**一次**修正重规划（不做任何关键词意图判断）。

        触发条件全部来自模型自己的输出：它在 actions 里列了 ≥2 个动作点，
        steps 却全是打开/启动类步骤。引擎只指出「你自己列的动作没有被
        steps 覆盖」，如何覆盖（搜索/交接/其他）仍由模型决定。第二次结果
        只有在「变好」（act 且出现非打开类步骤）时才替换原计划，否则维持。
        """
        if (decision is None or decision.kind != "act"
                or decision.task is None or not decision.task.steps):
            return decision
        actions = [a.strip() for a in decision.actions if a.strip()]
        if len(actions) < 2:
            return decision
        if any(s.type not in self._OPENING_ONLY_TYPES
               for s in decision.task.steps):
            return decision
        audit.record("PLAN_SELFCRITIC", category="ai")
        # 反馈必须短（紧邻用户需求的长动态块会触发 1.7B 1-token 早退）
        feedback = (
            "自检修正：你列出了多个动作（" + "、".join(actions)
            + "），steps 却只有打开类动作。请重出覆盖全部动作的完整 JSON；"
              "无法自动完成的环节用 user_interaction 步骤交接。")
        if backend == "remote" and self._remote_ready():
            revised = self._try_remote_llm(text, screen_ctx, history, feedback)
        elif backend == "local_llm":
            revised = self._try_brain(text, screen_ctx, history, feedback)
        else:
            return decision
        if (revised is not None and revised.kind == "act"
                and revised.task is not None and revised.task.steps
                and any(s.type not in self._OPENING_ONLY_TYPES
                        for s in revised.task.steps)):
            return revised
        return decision

    def _plan_with_brain(self, prompt: str, validate_text: str) -> "PlanDecision | None":
        result = self._brain.plan(prompt)
        if not result or not result.get("ok"):
            # 真实失败原因必须留痕：此前这里被静默吞掉，用户只看到与事实
            # 不符的「去下载 1.2GB 模型」引导（模型其实早已下载就绪）
            self._brain_note = str(result.get("error", "")) if isinstance(
                result, dict) else "大脑线程未响应"
            audit.record("BRAIN_PLAN_FAILED", category="ai",
                         extra={"error": self._brain_note[:200]})
            return None
        decision = self._parse_decision(result.get("data"), validate_text)
        if decision is None:
            audit.record("BRAIN_PLAN_EMPTY", category="ai")
        return decision

    def _plan_with_remote(self, prompt: str, validate_text: str,
                          label: str = "任务规划") -> "PlanDecision | None":
        try:
            if self._remote is None:
                self._remote = RemoteLLM(
                    self.settings.remote_base_url,
                    apikey.load_api_key(),
                    self.settings.remote_model)
            # 与本地大脑对齐的 JSON 约束：response_format 强制合法 JSON，
            # 服务商不支持时由 RemoteLLM 自动降级重试
            data = self._remote.complete_json(
                prompt, json_mode=getattr(self.settings, "remote_json_mode", True))
            self._record_remote_call("plan", label)
            # 外部大模型不需要「照抄 few-shot」检测——那是为 1.7B 内存紧张时
            # 的病理输出设计的，套在大模型上会误杀正常计划
            return self._parse_decision(data, validate_text, echo_guard=False)
        except RemoteLLMError as exc:
            self.last_error = str(exc)
            self._remote_note = f"外部 AI 调用失败：{exc}"
            # 只有网络/认证/限流类才熔断（并带冷却自动恢复）；模型这次没给
            # 出合法 JSON 属于内容问题，下一条消息/下一次规划仍应继续尝试
            if getattr(exc, "fatal", True):
                self._remote_failed = True
                self._remote_retry_at = (
                    time.monotonic() + _REMOTE_RETRY_COOLDOWN_S)
            return None
        except Exception as exc:  # noqa: BLE001 - 真实原因必须留痕，不静默
            self.last_error = str(exc)
            self._remote_note = f"外部 AI 调用异常：{exc}"
            return None

    # ------------------------------------------------------------------
    # 候选挑选与页面校验（镜像/替代入口场景）
    # ------------------------------------------------------------------
    def _one_shot_json(self, prompt: str,
                       cancel_check=None, *,
                       label: str = "单次判断",
                       category: str = "one_shot") -> dict[str, Any] | None:
        """让当前可用后端只输出一个 JSON 对象（候选挑选 / 页面校验）。

        与 :meth:`replan` 共用同一后端顺序：外部 AI 已配置且未熔断时先问
        它，否则用本地大脑。区别在于这里**不套步骤白名单**——挑选候选与
        判定页面只需要一个小 JSON，不必经过任务规划解析。

        模型未就绪、加载超时、被取消或输出非法时一律返回 None，由调用方
        按可用性自行降级（绝不在这里替模型编一个答案）。
        """
        if not self.settings.ai_enabled:
            return None
        if self._remote_ready():
            try:
                if self._remote is None:
                    self._remote = RemoteLLM(
                        self.settings.remote_base_url,
                        apikey.load_api_key(),
                        self.settings.remote_model)
                data = self._remote.complete_json(
                    prompt,
                    json_mode=getattr(self.settings, "remote_json_mode", True),
                    system=plan_prompt.one_shot_system_prompt())
                self._record_remote_call(category, label)
                return data if isinstance(data, dict) and data else None
            except RemoteLLMError as exc:
                self.last_error = str(exc)
                self._remote_note = f"外部 AI 调用失败：{exc}"
                if getattr(exc, "fatal", True):
                    self._remote_failed = True
                    self._remote_retry_at = (
                        time.monotonic() + _REMOTE_RETRY_COOLDOWN_S)
                return None
            except Exception as exc:  # noqa: BLE001 - 输出不可信时按无结论处理
                self.last_error = str(exc)
                self._remote_note = f"外部 AI 调用异常：{exc}"
                return None

        self._ensure_brain()
        if self._desired_brain() is None:
            return None
        deadline = time.monotonic() + _REPLAN_LOAD_WAIT_S
        while not self._brain.is_loaded:
            if cancel_check is not None and cancel_check():
                return None
            if self._brain.load_state == "failed":
                return None
            if not self._brain.running:
                # start() 静默失败（模型文件被删/改名等）：不再无限等待
                self._ensure_brain()
                if self._brain.load_state != "loading":
                    return None
            if time.monotonic() >= deadline:
                return None
            time.sleep(_REPLAN_POLL_S)
        result = self._brain.plan(prompt)
        if isinstance(result, dict) and result.get("ok") \
                and isinstance(result.get("data"), dict):
            return result["data"]
        return None

    def plan_search(self, target: str, goal: str = "", failure: str = "",
                    cancel_check=None) -> dict | None:
        """让模型自己决定「用什么搜索词、在哪个搜索引擎找替代入口」。

        返回 ``{"queries": [...], "engine": "baidu"/"bing"/""}``；模型未就绪
        或输出不合法时返回 None——调用方回退到目标主机名本身，**绝不拼接
        「镜像」这类固定词**（那等于用模板冒充理解）。
        ``failure`` 为上一次打开失败的原因（如证书与域名不匹配），让模型
        知道该域名本身已失效，从而去找仍然有效的其他入口。
        """
        data = self._one_shot_json(
            plan_prompt.build_search_plan_prompt(target, goal, failure),
            cancel_check=cancel_check,
            label="搜索策略", category="search_plan")
        if not isinstance(data, dict):
            return None
        queries = data.get("queries")
        if not isinstance(queries, list):
            return None
        cleaned: list[str] = []
        for item in queries:
            text = " ".join(str(item).split())[:60]
            if text and text not in cleaned:
                cleaned.append(text)
            if len(cleaned) >= 2:
                break
        if not cleaned:
            return None
        engine = str(data.get("engine") or "").strip().lower()
        if engine not in ("baidu", "bing"):
            engine = ""
        return {"queries": cleaned, "engine": engine}

    def pick_candidate(self, target: str, candidates: list[dict],
                       cancel_check=None) -> list[int] | None:
        """让模型从真实搜索结果里挑出可用的替代入口。

        返回候选序号（1 起）按可用性从高到低的列表；模型未就绪或没给出
        合法序号时返回 None（调用方按原始顺序降级）。这里不截断条数：
        调用方会把模型没排到的候选按原顺序补在末尾，确保每个结果都被
        真实点开、读过、判断过，而不是试三条就放弃。
        """
        data = self._one_shot_json(
            plan_prompt.build_candidate_pick_prompt(target, candidates),
            cancel_check=cancel_check,
            label="候选挑选", category="candidate_pick")
        if not isinstance(data, dict):
            return None
        order = data.get("order")
        if not isinstance(order, list):
            return None
        picked: list[int] = []
        for item in order:
            try:
                index = int(item)
            except (TypeError, ValueError):
                continue
            if 1 <= index <= len(candidates) and index not in picked:
                picked.append(index)
        return picked

    def judge_page(self, target: str, url: str, title: str, text: str,
                   trust: str = "", cancel_check=None) -> bool | None:
        """让模型判断已打开的页面是否真是目标的可用镜像/替代入口。

        返回 True/False；模型未就绪或没给出明确结论时返回 None（调用方按
        已打开页面继续，不因校验器缺席而判失败）。``trust`` 是离线可信度
        评估（含扣分原因），作为参考交给模型——避免把「介绍镜像的教程
        文章」误判成可用入口。
        """
        data = self._one_shot_json(
            plan_prompt.build_page_judge_prompt(
                target, url, title, text, trust),
            cancel_check=cancel_check,
            label="页面校验", category="page_judge")
        if not isinstance(data, dict):
            return None
        usable = data.get("usable")
        if isinstance(usable, bool):
            return usable
        if isinstance(usable, str):
            return usable.strip().lower() in (
                "true", "yes", "1", "usable", "可用")
        return None

    def judge_entry_page(self, target: str, url: str, title: str, text: str,
                         links: list[dict] | None = None, trust: str = "",
                         cancel_check=None) -> dict | None:
        """整页语义 + 页内链接判断：页面是否可用，或该跟进哪条链接。

        返回 ``{"usable": bool|None, "follow": int, "reason": str}``：
        ``follow`` 是页面内链接序号（1 起，0 = 不跟进）。模型未就绪或没给出
        合法 JSON 时返回 None，调用方退回普通布尔校验或按已打开页面继续。
        """
        data = self._one_shot_json(
            plan_prompt.build_entry_judge_prompt(
                target, url, title, text, links, trust),
            cancel_check=cancel_check,
            label="入口判断", category="entry_judge")
        if not isinstance(data, dict):
            return None
        usable = data.get("usable")
        if isinstance(usable, str):
            usable = usable.strip().lower() in (
                "true", "yes", "1", "usable", "可用")
        if not isinstance(usable, bool):
            usable = None
        try:
            follow = int(str(data.get("follow") or 0).strip() or 0)
        except (TypeError, ValueError):
            follow = 0
        count = sum(1 for x in (links or [])
                    if isinstance(x, dict) and str(x.get("href", "")).strip())
        if follow < 1 or follow > count:
            follow = 0          # 越界序号等同「不跟进」，绝不猜别的链接
        if usable:
            follow = 0          # 页面本身可用就不必再往下跳
        return {"usable": usable, "follow": follow,
                "reason": str(data.get("reason") or "")[:200]}

    # ------------------------------------------------------------------
    def replan(self, request: ReplanRequest) -> ReplanReply | None:
        """执行中重规划（agent loop 回调）：带最新屏幕元素图重新规划剩余动作。

        与 :meth:`ask` 共用同一后端选择顺序（外部 AI → 本地大脑兜底）、
        同一份步骤白名单与站点护栏。与对话不同，任务已执行到一半：模型
        还在加载或内存刚不足时有界等待，等不到就把**真实原因**放进
        ``ReplanReply.note``（steps 为空），由执行引擎原样展示；模型在线
        但输出不可执行时返回 None，按普通失败收尾。
        """
        if not self.settings.ai_enabled:
            return None
        # 重规划源于用户已授权任务，但仍对动作描述做一次安全复检
        if safety.evaluate(request.goal).blocked:
            return None

        prompt = plan_prompt.build_replan_prompt(request.prompt_payload())
        validate_text = f"{request.goal} {request.task_name}"
        decision: PlanDecision | None = None
        if self._remote_ready():
            decision = self._plan_with_remote(
                prompt, validate_text, label="重新规划")
        note = ""
        if decision is None:
            decision, note = self._replan_with_brain(
                prompt, validate_text, request)
        # 重规划只接受可执行步骤（ replan 提示词无三态协议，空 steps 即放弃）
        if decision is not None and decision.kind == "act" \
                and decision.task is not None and decision.task.steps:
            return ReplanReply(steps=list(decision.task.steps))
        if note:
            return ReplanReply(steps=[], note=note)
        return None

    def _replan_with_brain(self, prompt: str, validate_text: str,
                           request: ReplanRequest,
                           ) -> tuple["PlanDecision | None", str]:
        """重规划专用的大脑调用：等待模型加载完成 / 内存恢复。

        返回 ``(决策, 不可用原因)``：第二项非空表示「基础设施不可用」，可直接
        展示给用户；大脑在线但输出不可执行时第二项为空串（那是模型判断，
        保持与对话一致的「本次没有给出可用计划」语义）。
        """
        wanted = self._desired_brain()
        if wanted is None:
            return None, (
                "本地大脑未启用或模型尚未下载完成（可在「设置 → AI 引擎」开启"
                "并下载，之后完全离线），本次无法让 AI 重新规划。")
        if not self._brain.running and not Path(wanted[0]).exists():
            return None, (
                f"本地大脑的模型文件已不存在（{wanted[0]}），请在「设置 →"
                " AI 引擎」中重新选择模型后再重试这一步。")
        cancel_check = request.cancel_check
        try:
            _size = Path(wanted[0]).stat().st_size
        except OSError:
            _size = 0
        # 等待内存恢复时按「所选模型」的水位判断：大模型不会沿用 1.7B 门槛
        required_mb = brain.model_required_mb(_size, wanted[1])
        load_deadline: float | None = None
        mem_deadline: float | None = None
        while True:
            if cancel_check is not None and cancel_check():
                return None, "任务已被你停止，已中止等待 AI 重新规划。"
            state = self._brain.load_state
            error = (getattr(self._brain, "load_error", "")
                     or "本地大脑加载失败（未返回具体原因）")
            if state == "failed":
                kind = getattr(self._brain, "load_error_kind", "other")
                if kind != "memory":
                    return None, error
                # 内存随用户关闭程序而恢复：窗口内直接轮询可用内存，够了才
                # 重新启动（避免每秒重建线程、反复记录失败审计）
                if mem_deadline is None:
                    mem_deadline = time.monotonic() + _REPLAN_MEM_WAIT_S
                elif time.monotonic() >= mem_deadline:
                    return None, error
                if brain.memory_check_to_load(required_mb):
                    time.sleep(_REPLAN_POLL_S)
                    continue
                self._ensure_brain()
                time.sleep(_REPLAN_POLL_S)
                continue
            if state == "loaded" and self._brain.is_loaded:
                # 大脑可用：输出为空/非法属于模型判断，不算基础设施故障
                return self._plan_with_brain(prompt, validate_text), ""
            if state != "loading":
                # stopped：首次调用；loaded 但线程已退出（is_loaded 为假）：
                # 两种情况都尝试重新启动，启动不了就如实说明
                self._ensure_brain()
                if self._brain.load_state != "loading" \
                        and not self._brain.running:
                    if getattr(self._brain, "load_error", ""):
                        # 有明确失败原因（如内存不足）：回到循环交由 failed
                        # 分支决定是短暂等待内存恢复还是如实放弃
                        continue
                    return None, (
                        f"本地大脑未能启动，请确认模型文件仍然存在"
                        f"（{wanted[0]}），或到「设置 → AI 引擎」重新选择模型。")
            # loading（含刚刚启动的加载）：有界等待，绝不无限排队
            if load_deadline is None:
                load_deadline = time.monotonic() + _REPLAN_LOAD_WAIT_S
            if time.monotonic() >= load_deadline:
                return None, (
                    f"本地大脑加载超过 {int(_REPLAN_LOAD_WAIT_S)} 秒仍未完成，"
                    "已停止等待。可用内存不足时加载会极慢，请关闭一些占内存的"
                    "程序后重试这一步。")
            time.sleep(_REPLAN_POLL_S)

    @staticmethod
    def _clean_text(value: Any, maxlen: int = 120) -> str:
        if not isinstance(value, str):
            return ""
        text = " ".join(value.split())
        return text[:maxlen].strip()

    @staticmethod
    def _clean_str_list(value: Any, cap: int, maxlen: int) -> list[str]:
        if not isinstance(value, list):
            return []
        out = []
        for item in value:
            text = AIEngine._clean_text(item, maxlen=maxlen) if isinstance(item, str) else ""
            if text and text not in out:
                out.append(text)
            if len(out) >= cap:
                break
        return out

    def _parse_decision(self, data: Any, validate_text: str,
                        *, echo_guard: bool = True) -> "PlanDecision | None":
        """把模型 JSON 解析为四态决策；非法载荷返回 None（按规划器不可用处理）。

        兼容旧格式：缺 decision 字段时按 steps 有无推断 act/clarify。
        安全原则：只要产出了通过白名单与护栏的 steps，就按 act 执行——
        模型声明态与动作冲突时不丢计划；无 steps 时 chat 需有 answer 文本、
        advise 需有 advice 文本，其余一律落 clarify（追问文案可为空，由回复
        层补兜底问句）。
        """
        if not isinstance(data, dict):
            return None
        declared = str(data.get("decision", "")).strip().lower()
        if declared not in ("act", "clarify", "advise", "chat"):
            declared = ""
        task = self._build_task_from_llm(data)
        task = self._validate_llm_task(task, validate_text) if task else None
        assumptions = self._clean_str_list(data.get("assumptions"), cap=5, maxlen=60)
        question = self._clean_text(data.get("question"), maxlen=120)
        options = self._clean_str_list(data.get("options"), cap=4, maxlen=20)
        advice = self._clean_text(data.get("advice"), maxlen=300)
        answer = self._clean_text(data.get("answer"), maxlen=300)
        actions = self._clean_str_list(data.get("actions"), cap=6, maxlen=40)

        if task is not None and task.steps:
            decision = PlanDecision(
                "act", task, assumptions, actions=actions)
            # act 回声取计划名 + 模型自报动作点 + 搜索词拼接判定
            blob = " ".join(
                [task.name] + actions
                + [s.params.get("query", "") for s in task.steps])
        elif declared == "chat" and answer:
            decision = PlanDecision("chat", None, [], answer=answer)
            blob = answer
        elif declared == "advise" and advice:
            decision = PlanDecision("advise", None, [], "", [], advice)
            blob = advice
        else:
            decision = PlanDecision("clarify", None, [], question, options)
            blob = question
        if echo_guard and self._is_example_echo(
                blob, validate_text,
                options=options if decision.kind == "clarify" else None):
            # 内存枯竭等情况下小模型会逐字（或只替换主题词）照抄 few-shot
            # 示例（实测问麦当劳积分却回「在哪个平台搜猫咪视频」、问下载
            # STEAM 却回「在哪个平台搜 STEAM」），不能当正常澄清弹给用户
            audit.record("BRAIN_PLAN_ECHO", category="ai")
            self._last_plan_echo = True
            return None
        return decision

    @staticmethod
    def _is_example_echo(text: str, user_text: str,
                         options: list[str] | None = None) -> bool:
        """模型输出是否为对提示词骨架的「照抄回声」（或同类历史病理输出）。

        必要条件：输出与用户原话零中文二元组交集——真相关需求与回复必有
        词汇重叠，不会误伤。英文不参与交集，防止只替换主题英文词就逃逸。

        指纹两类：①当前格式骨架的整句/专有标记词；②历史病理输出（旧版
        示例的整句、标记词、clarify 带槽模板——句子已不在提示词中，仅作
        输出侧异常模式继续拦截）。
        """
        t = " ".join((text or "").split())
        if not t:
            return False
        if _char_bigrams(t) & _char_bigrams(user_text or ""):
            return False
        if t in (plan_prompt.EXAMPLE_SENTENCES
                 | plan_prompt.PATHOLOGICAL_SENTENCES):
            return True
        if any(m in t for m in
               (plan_prompt.EXAMPLE_MARKERS
                + plan_prompt.PATHOLOGICAL_MARKERS)):
            return True
        if (options is not None
                and plan_prompt.PATHOLOGICAL_CLARIFY_RE.match(t)
                and set(options)
                == plan_prompt.PATHOLOGICAL_CLARIFY_OPTIONS):
            return True
        return False

    @staticmethod
    def _pending_clarify(
            history: list[dict] | None
    ) -> tuple[str, str] | None:
        """用户这句是否在回答助手上一轮的追问。

        是则返回 ``(上一轮追问问题, 触发该追问的原始用户需求)``；历史末
        条不是追问（或无历史）时返回 None。追问摘要格式见 _reply_clarify。
        """
        if not history:
            return None
        last = history[-1]
        if last.get("role") != "assistant":
            return None
        prefix = "（向用户追问）"
        content = (last.get("content") or "").strip()
        if not content.startswith(prefix):
            return None
        question = content[len(prefix):].strip()
        if not question:
            return None
        origin = ""
        for msg in reversed(history[:-1]):
            if msg.get("role") == "user":
                origin = (msg.get("content") or "").strip()
                break
        return question, origin

    @staticmethod
    def _norm_question(q: str) -> str:
        """归一化追问句：只保留字母/数字/汉字，去空白标点与句末语气差异。"""
        return "".join(ch for ch in (q or "") if ch.isalnum())

    @classmethod
    def _same_question(cls, a: str, b: str) -> bool:
        """两个追问是否为同一个问题（允许换标点/语气词）。"""
        na, nb = cls._norm_question(a), cls._norm_question(b)
        if not na or not nb:
            return False
        if na == nb:
            return True
        ga, gb = _char_bigrams(a), _char_bigrams(b)
        if ga and gb:
            return len(ga & gb) / len(ga | gb) >= 0.8
        return False

    @staticmethod
    def _build_task_from_llm(data: dict) -> Task | None:
        raw_steps = data.get("steps")
        if not isinstance(raw_steps, list) or not raw_steps:
            return None
        steps: list[Step] = []
        for item in raw_steps:
            if not isinstance(item, dict):
                return None
            stype = item.get("type", "")
            params = item.get("params") or {}
            if stype not in STEP_SCHEMAS or not isinstance(params, dict):
                return None  # 出现未知步骤直接拒绝整份计划（防注入）
            allowed = {p.key for p in STEP_SCHEMAS[stype]["params"]}
            steps.append(Step(stype, {k: str(v) for k, v in params.items() if k in allowed},
                              name=str(item.get("name", ""))))
        return Task(name=str(data.get("name") or "AI 任务"), steps=steps)

    # LLM 输出合理性护栏（本地小模型与外部 AI 共用）：
    # 小模型实测会出现三类问题——强网站语境却启动同名 App（豆包官网→app_start）、
    # 不确定域名时编造（淘宝→https://t.ao/）、输出引擎不支持的 XPath。
    # 护栏只在「LLM 与明确事实冲突」时纠偏或拒绝整份计划，不参与语义理解。
    _SITE_WORD_RE = re.compile(r"(官网|网站|网页|网址|主页|首页)")
    _SELECTOR_TYPES = {"web_fill", "web_click", "web_extract"}

    @staticmethod
    def _host_root(host: str) -> str:
        parts = host.lower().strip().split(".")
        return ".".join(parts[-2:]) if len(parts) >= 2 else host.lower()

    def _validate_llm_task(self, task: Task | None, text: str) -> Task | None:
        if task is None:
            return None
        # 话术里并存多个已知站点（如「对比京东和淘宝」）属歧义：不能拿其中
        # 一个把模型给的正确 URL 改写成另一个站点，唯一命中才可纠偏
        site_urls = site_knowledge.matched_site_urls(text)
        known_url = next(iter(site_urls)) if len(site_urls) == 1 else ""
        known_host = urlparse(known_url).netloc if known_url else ""
        # 1) 明确说「官网/主页」且该服务确有官网，模型却去启动本地程序：
        #    模型先验与强语境冲突，整份拒绝（交由上层提示，而不是乱执行）
        if (known_url and self._SITE_WORD_RE.search(text)
                and task.steps[0].type == "app_start"):
            return None
        # 话术中明确提到的站内搜索平台（唯一命中才可判定，多个平台并存=歧义不纠）
        search_hits = site_knowledge.find_search_sites_in_text(text)
        mentioned_site = next(iter(search_hits)) if len(search_hits) == 1 else ""
        for step in task.steps:
            if step.type == "web_open" and known_url:
                host = urlparse(step.params.get("url", "")).netloc
                # 2) 话术中服务名有确定官网，模型给的域名却对不上：纠正为官方域名。
                #    例外：镜像/加速站本身就是用户要的入口（实测「KK GitHub」
                #    被模型正确写成 kkgithub.com，旧逻辑却强改成 github.com，
                #    表现为反复打开官网）。判定用事实依据——候选主域名以官网
                #    主域名结尾，或用户话术里确实出现了这个域名标识。
                if host and self._host_root(host) != self._host_root(known_host):
                    official = self._host_root(known_host).split(".")[0]
                    cand = self._host_root(host).split(".")[0]
                    user_key = re.sub(r"\s+", "", text).lower()
                    related = bool(official) and bool(cand) and (
                        cand.endswith(official) or cand in user_key)
                    if not related:
                        step.params["url"] = known_url
            if step.type == "web_search":
                # 2b) 平台归属事实护栏（实测：「搜支付宝的活动」被 1.7B 按
                #     「阿里系」默认到淘宝）。只在模型显式给了平台且与话术
                #     确定性冲突时纠偏；模型没给/乱写平台则不动（兜底走必应）。
                picked = site_knowledge.explicit_search_site(step.params.get("site", ""))
                if not picked:
                    continue
                if mentioned_site and picked != mentioned_site:
                    step.params["site"] = mentioned_site
                elif (not search_hits and known_url
                      and picked != site_knowledge.DEFAULT_SEARCH_KEY):
                    # 话术提到有确定官网、但无站内搜索模板的品牌（如支付宝）：
                    # 找其官方入口只能通用搜索，不能跑去另一个商业平台；
                    # 话术中并存多个平台（如京东/淘宝对比）属歧义，不纠偏。
                    step.params["site"] = site_knowledge.DEFAULT_SEARCH_KEY
            # 3) 引擎只认 CSS 选择器，XPath 计划必然执行失败：整份拒绝
            if step.type in self._SELECTOR_TYPES:
                sel = step.params.get("selector", "").lstrip()
                if sel.startswith(("/", "(")):
                    return None
        return task

    # ------------------------------------------------------------------
    def _recover_open_named_site(self, text: str) -> "PlanDecision | None":
        """规划器空决策（如双温度 1-token 早退 {}）时的确定性失败兜底。

        只在「用户话术唯一明确提到一个已知官网」时产出 web_open 官网这一
        步——这是对用户显式文本最保守的执行，不推断报名/下单等后续意图；
        提到零个或多个站点时返回 None（维持 clarify，宁可不做也不瞎选）。
        """
        urls = site_knowledge.matched_site_urls(text)
        if len(urls) != 1:
            return None
        url = next(iter(urls))
        audit.record("PLAN_RECOVERY", category="ai")
        task = Task(name="打开网站", steps=[Step("web_open", {"url": url})])
        return PlanDecision(
            "act", task,
            ["本地大脑本次没能给出有效计划，已先打开你提到的网站官网"
             "（比搜索结果更安全，避免误入第三方下载站）；页面内的下载、"
             "登录、报名、提交等后续操作需要你在页面中手动完成。"])

    @staticmethod
    def help_text() -> str:
        return _HELP
