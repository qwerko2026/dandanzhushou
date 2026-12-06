# -*- coding: utf-8 -*-
"""观察-重规划闭环（agent loop）测试。

- 屏幕观察/OCR 可用性/键鼠全部替身，不触碰真实屏幕；
- 规划回调使用内存假规划器，覆盖：换方案成功、最多 2 次、放弃回显元素、
  无回调走旧失败路径、非视觉失败不重规划、规划器异常不炸引擎、
  替代步骤的新凭据一次性收集；
- AIEngine.replan 与大脑/外部后端的衔接在文件后半部（fake brain）。
"""
from __future__ import annotations

import pytest

from dandanzhushou.core import Step, Task
from dandanzhushou.core import agent_loop
from dandanzhushou.core.automation import human_input, input_ops, screen_model, screen_vision
from dandanzhushou.core.engine import TaskEngine


# ---------------------------------------------------------------------------
# 公共替身
# ---------------------------------------------------------------------------
def _el(id_, type_, name, x, y, w, h, **kw):
    base = dict(id=id_, type=type_, name=name, x=x, y=y, w=w, h=h,
                clickable=True, editable=False, enabled=True,
                confidence=0.9, needs_confirm=False, sources=["uia"])
    base.update(kw)
    return screen_model.UIElement(**base)


def _model(elements, title="测试窗口"):
    return screen_model.ScreenModel(
        width=1920, height=1080, window_title=title,
        elements=elements, sources_ok={"uia": True, "ocr": False, "shape": False})


def _missing_wait(timeout="0"):
    """一执行就超时找不到元素的视觉步骤。"""
    return Step("screen_wait_element", {"text": "登录", "timeout_s": timeout})


class _RecordingReplanner:
    """记录请求并按脚本返回（脚本项可以是 ReplanReply/None/异常）。"""

    def __init__(self, script):
        self.script = list(script)
        self.requests: list[agent_loop.ReplanRequest] = []

    def __call__(self, request):
        self.requests.append(request)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _make_engine(monkeypatch, replanner=None, *, allow_input=False,
                 interaction=None, vault=None):
    monkeypatch.setattr(screen_vision, "is_available", lambda: True)
    monkeypatch.setattr(input_ops, "_require_windows", lambda: None)
    monkeypatch.setattr(
        human_input, "human_type_text",
        lambda text: f"拟人输入 {len(text)} 字")
    monkeypatch.setattr(screen_model, "observe",
                        lambda force=False: _model([]))
    return TaskEngine(allow_input=allow_input, allow_vision=True,
                      allow_human=True, interaction_bridge=interaction,
                      vault=vault, replanner=replanner)


def _run(engine, task):
    logs: list[tuple[str, str]] = []
    finished: list[tuple[bool, str]] = []
    engine.log_message.connect(lambda level, msg: logs.append((level, msg)))
    engine.task_finished.connect(lambda ok, summary: finished.append((ok, summary)))
    engine.run_task(task)
    return finished[0], logs


# ---------------------------------------------------------------------------
# core：闭环行为
# ---------------------------------------------------------------------------
def test_replan_recovers_with_alternative_steps(monkeypatch):
    """找不到元素 -> 假规划器返回替代步骤 -> 任务成功，只重规划 1 次。"""
    planner = _RecordingReplanner([
        agent_loop.ReplanReply(steps=[Step("wait", {"seconds": "0"})]),
    ])
    eng = _make_engine(monkeypatch, planner)
    (ok, summary), _ = _run(eng, Task(name="登录测试", steps=[_missing_wait()]))

    assert ok, summary
    assert "重规划 1 次" in summary
    assert len(planner.requests) == 1
    req = planner.requests[0]
    assert req.attempt == 1
    assert req.failed_step["type"] == "screen_wait_element"
    assert "登录" in req.error
    assert req.completed == []
    assert req.elements == []
    assert "元素图" in req.screen


def test_replan_gives_failed_step_a_terminal_error_state(monkeypatch):
    """回归（2026-10-17 静态审计）：失败步被替代计划取代后必须补发终态。

    旧实现下重规划成功时只把剩余步骤换成 reply.steps，失败步的 orig_index
    从未收到 done/error → 任务页上该步图标永远停在「running」。
    """
    planner = _RecordingReplanner([
        agent_loop.ReplanReply(steps=[Step("wait", {"seconds": "0"})]),
    ])
    eng = _make_engine(monkeypatch, planner)
    states: list[tuple[int, str]] = []
    eng.step_state.connect(lambda i, s: states.append((i, s)))
    (ok, summary), _ = _run(eng, Task(name="登录测试", steps=[_missing_wait()]))

    assert ok, summary
    assert (0, "running") in states
    assert (0, "error") in states          # 失败步有终态
    assert states[-1] == (0, "error")      # 不是停在 running


def test_replan_caps_at_two_attempts(monkeypatch):
    """规划器每次都仍指向不存在的元素：最多重规划 2 次后优雅失败。"""
    bad_reply = agent_loop.ReplanReply(steps=[_missing_wait()])
    planner = _RecordingReplanner([bad_reply, bad_reply, bad_reply])
    eng = _make_engine(monkeypatch, planner)
    (ok, summary), logs = _run(eng, Task(name="t", steps=[_missing_wait()]))

    assert ok is False
    assert "重规划 2 次" in summary
    assert len(planner.requests) == 2
    assert [r.attempt for r in planner.requests] == [1, 2]
    joined = "\n".join(m for _, m in logs)
    assert "停止自动换招" in joined


def test_replanner_none_echoes_element_list(monkeypatch):
    """规划器放弃：任务停止，日志回显当前屏幕元素清单供用户手动调整。"""
    monkeypatch.setattr(screen_vision, "is_available", lambda: True)
    model = _model([_el(1, "button", "取消", 100, 100, 90, 36)])
    monkeypatch.setattr(screen_model, "observe", lambda force=False: model)
    planner = _RecordingReplanner([None])
    eng = TaskEngine(allow_vision=True, replanner=planner)
    (ok, _), logs = _run(eng, Task(name="t", steps=[_missing_wait()]))

    assert ok is False
    assert len(planner.requests) == 1
    assert planner.requests[0].elements[0]["name"] == "取消"
    joined = "\n".join(m for _, m in logs)
    assert "替代步骤" in joined and "取消" in joined


def test_without_replanner_fails_as_before(monkeypatch):
    """未注入规划回调：视觉失败按普通步骤失败终止（旧行为不变）。"""
    eng = _make_engine(monkeypatch, replanner=None)
    (ok, summary), logs = _run(eng, Task(name="t", steps=[_missing_wait()]))
    assert ok is False
    assert "失败 1 步" in summary
    assert not any("重规划" in m for _, m in logs)


def test_non_visual_error_does_not_trigger_replan(monkeypatch):
    """未知步骤类型等非视觉失败绝不触发重规划。"""
    planner = _RecordingReplanner([])
    eng = _make_engine(monkeypatch, planner)
    (ok, _), _ = _run(eng, Task(name="t", steps=[Step("no_such_type", {})]))
    assert ok is False
    assert planner.requests == []


# ---------------------------------------------------------------------------
# 网页失败 → 第二条重规划通道（stage=web，不带屏幕元素图）
# ---------------------------------------------------------------------------
_FAIL_DIAG = ("❌ 无法打开目标网站：https://store.steampowered.com/about/\n"
              "原因：连接目标服务器超时——通常是网络不通、被防火墙拦截，"
              "或该站点在当前网络被限制访问（境外站点常见）")


class _FakeBridge:
    """按脚本返回 submit 结果的假 WebBridge（记录收到的步骤）。"""

    def __init__(self, *results):
        self.results = list(results)
        self.steps: list[dict] = []

    def submit(self, step, timeout=60.0):
        # 静默模式切换是镜像搜索的内部控制步骤：不消耗脚本化的真实结果，
        # 也不计入 bridge.steps，避免干扰对真实网页步骤序列的断言。
        if isinstance(step, dict) and step.get("type") == "web_set_silent":
            return {"ok": True, "message": "静默模式已切换"}
        self.steps.append(step)
        return self.results.pop(0)


def test_web_failure_replans_without_screen_probe(monkeypatch):
    """网页打不开时不直接终止：原因如实回显，并交给 AI 换做法（不观察屏幕）。"""
    observed: list[int] = []
    monkeypatch.setattr(screen_model, "observe",
                        lambda force=False: observed.append(1) or _model([]))

    bridge = _FakeBridge({"ok": False, "message": _FAIL_DIAG})
    planner = _RecordingReplanner([
        agent_loop.ReplanReply(steps=[Step("wait", {"seconds": "0"})]),
    ])
    eng = TaskEngine(web_bridge=bridge, allow_vision=True, replanner=planner)
    (ok, summary), logs = _run(eng, Task(name="打开官网", steps=[
        Step("web_open", {"url": "https://store.steampowered.com/about/"})]))

    assert ok, summary
    assert "重规划 1 次" in summary
    assert observed == []                       # 网页失败不重新观察屏幕
    req = planner.requests[0]
    assert req.stage == "web"
    assert req.screen == "" and req.elements == []
    assert "无法打开目标网站" in req.error       # 失败原因进了大脑提示
    joined = "\n".join(m for _, m in logs)
    assert "无法打开目标网站" in joined           # 用户先看到具体原因
    assert "网页步骤失败" in joined                 # 再看到「换做法」提示


def test_web_failure_can_be_recovered_by_self_searched_steps(monkeypatch):
    """模型自行决定改走「联网搜索」时，替代步骤必须真的被执行。"""
    bridge = _FakeBridge(
        {"ok": False, "message": _FAIL_DIAG},
        {"ok": True, "message": "已打开搜索结果页"},
    )
    planner = _RecordingReplanner([
        agent_loop.ReplanReply(steps=[
            Step("web_search", {"query": "steam 国内 替代 入口", "site": "baidu",
                                "open": "0"})]),
    ])
    eng = TaskEngine(web_bridge=bridge, allow_vision=True, replanner=planner)
    (ok, summary), _ = _run(eng, Task(name="下载 Steam", steps=[
        Step("web_open", {"url": "https://store.steampowered.com/about/"})]))

    assert ok, summary
    assert [s["type"] for s in bridge.steps] == ["web_open", "web_search"]


def test_web_failure_without_replanner_still_reports_reason(monkeypatch):
    """未注入规划回调：网页失败按普通失败终止，但原因诊断仍必须回显。"""
    bridge = _FakeBridge(
        {"ok": False, "message": _FAIL_DIAG},
        {"ok": False, "message": "❌ 搜索结果页也打不开"},
    )
    eng = TaskEngine(web_bridge=bridge, allow_vision=True, replanner=None)
    (ok, summary), logs = _run(eng, Task(name="t", steps=[
        Step("web_open", {"url": "https://x.invalid"})]))

    assert ok is False
    assert "失败 1 步" in summary
    assert not any("重规划" in m for _, m in logs)
    assert any("无法打开目标网站" in m for _, m in logs)


def test_replanner_exception_does_not_crash(monkeypatch):
    """规划回调抛异常：引擎记录错误并优雅失败，不把异常抛到循环外。"""
    planner = _RecordingReplanner([RuntimeError("brain boom")])
    eng = _make_engine(monkeypatch, planner)
    (ok, _), logs = _run(eng, Task(name="t", steps=[_missing_wait()]))
    assert ok is False
    assert any("重规划调用失败" in m and "brain boom" in m for _, m in logs)


def test_replan_credentials_collected_once(monkeypatch):
    """替代步骤引用新站点凭据：执行前经交互桥一次性问齐后继续执行。"""

    class Bridge:
        def __init__(self):
            self.requests_seen = []

        def ask_credentials(self, requests):
            self.requests_seen.append(requests)
            return [{"site": "新站点", "username": "alice",
                     "secret": "pwd123", "remember": False, "purpose": ""}]

    bridge = Bridge()
    planner = _RecordingReplanner([
        agent_loop.ReplanReply(steps=[
            Step("input_type", {"text": "${新站点:secret}"})]),
    ])
    eng = _make_engine(monkeypatch, planner, allow_input=True,
                       interaction=bridge)
    (ok, summary), _ = _run(eng, Task(name="登录", steps=[_missing_wait()]))

    assert ok, summary
    assert bridge.requests_seen and bridge.requests_seen[0][0]["site"] == "新站点"


def test_summarize_elements_helper():
    text, items = agent_loop.summarize_elements(
        _model([_el(1, "edit", "账号", 0, 0, 120, 30, clickable=False,
                    editable=True)]))
    assert items == [{
        "id": 1, "type": "edit", "name": "账号", "cx": 60, "cy": 15,
        "clickable": False, "enabled": True}]
    assert "账号" in text and "输入框" in text


# ---------------------------------------------------------------------------
# AIEngine.replan：白名单/护栏/安全复检（fake brain，不加载真实模型）
# ---------------------------------------------------------------------------
from dandanzhushou.ai.engine import AIEngine  # noqa: E402
from dandanzhushou.config import Settings  # noqa: E402


class _FakeBrain:
    def __init__(self, result):
        self._result = result
        self.running = True
        self.is_loaded = True   # replan 只在模型已加载时才调用
        self.load_state = "loaded"
        self.prompts: list[str] = []

    def plan(self, prompt):
        self.prompts.append(prompt)
        return self._result


def _engine_with_fake_brain(result):
    settings = Settings(ai_backend="local", local_model_path="fake-brain.gguf")
    eng = AIEngine(settings)
    eng._brain = _FakeBrain(result)
    return eng


def _request():
    return agent_loop.ReplanRequest(
        task_name="登录", goal="完成动作：点击登录按钮",
        failed_step={"type": "screen_click_element",
                     "params": {"text": "登录"}},
        error="屏幕上找不到元素「登录」",
        completed=[], remaining=[],
        screen="当前屏幕元素图：#1 [按钮] 立即登录 中心(140,120)",
        elements=[{"id": 1, "name": "立即登录"}],
        attempt=1)


def test_ai_replan_accepts_valid_steps():
    eng = _engine_with_fake_brain({"ok": True, "data": {
        "name": "换方案", "steps": [
            {"type": "screen_click_element",
             "params": {"text": "立即登录", "type": "按钮"}}]}})
    reply = eng.replan(_request())
    assert reply is not None and len(reply.steps) == 1
    assert reply.steps[0].type == "screen_click_element"
    # 元素图与失败信息确实进入了大脑提示
    prompt = eng._brain.prompts[0]
    assert "立即登录" in prompt and "重新规划" in prompt


def test_ai_replan_web_stage_prompt_drops_screen_and_keeps_reason():
    """stage=web 的重规划提示不带屏幕元素图，但必须带上失败原因。"""
    eng = _engine_with_fake_brain({"ok": True, "data": {
        "name": "换个渠道", "steps": [
            {"type": "web_search",
             "params": {"query": "steam 国内 替代入口", "site": "baidu"}}]}})
    req = _request()
    req.stage = "web"
    req.error = "❌ 无法打开目标网站：https://store.steampowered.com/about/\n原因：连接超时"
    reply = eng.replan(req)
    assert reply is not None and reply.steps[0].type == "web_search"
    prompt = eng._brain.prompts[0]
    assert "重新规划" in prompt
    assert "无法打开目标网站" in prompt       # 失败原因确实喂给了大脑
    assert "立即登录" not in prompt           # 屏幕元素图不得混入


def test_ai_replan_rejects_unknown_step_type():
    eng = _engine_with_fake_brain({"ok": True, "data": {
        "name": "x", "steps": [{"type": "rm_rf", "params": {}}]}})
    assert eng.replan(_request()) is None


def test_ai_replan_rejects_xpath():
    eng = _engine_with_fake_brain({"ok": True, "data": {
        "name": "x", "steps": [
            {"type": "web_click", "params": {"selector": "//button[1]"}}]}})
    assert eng.replan(_request()) is None


def test_ai_replan_safety_blocks_before_brain():
    eng = _engine_with_fake_brain({"ok": True, "data": {
        "name": "x", "steps": [{"type": "wait", "params": {}}]}})
    req = _request()
    req.goal = "完成动作：帮我制作冰毒"
    assert eng.replan(req) is None
    assert eng._brain.prompts == []


def test_ai_replan_without_backend_explains_reason():
    """默认设置 + 沙箱无模型：不死锁等待，返回带真实原因的放弃回复。

    旧实现只返回 None，执行引擎只能打印误导性的「AI 未能给出可行的替代
    做法」；用户看不出到底是没开大脑、没下载，还是内存不足。
    """
    eng = AIEngine(Settings(ai_backend="brain"))
    reply = eng.replan(_request())
    assert reply is not None
    assert reply.steps == []
    assert reply.note
    assert "本地大脑" in reply.note


def test_ai_replan_disabled_when_ai_off():
    eng = _engine_with_fake_brain({"ok": True, "data": {
        "name": "x", "steps": [{"type": "wait", "params": {}}]}})
    eng.settings.ai_enabled = False
    assert eng.replan(_request()) is None
    assert eng._brain.prompts == []


# ---------------------------------------------------------------------------
# 重规划通道：模型加载中/内存刚不足时的有界等待（任务跑到一半不能空手停）
# ---------------------------------------------------------------------------
class _WaitBrain:
    """每次 sleep 推进一步：loading 若干轮后就绪的假大脑。"""

    def __init__(self, result, polls=2):
        self._result = result
        self._polls = polls
        self.running = True
        self.load_state = "loading"
        self.is_loaded = False
        self.load_error = ""
        self.load_error_kind = ""
        self.prompts: list[str] = []

    def tick(self, _seconds=0):
        self._polls -= 1
        if self._polls <= 0:
            self.load_state = "loaded"
            self.is_loaded = True

    def start(self, *a, **k):
        return True

    def stop(self):
        pass

    def plan(self, prompt):
        self.prompts.append(prompt)
        return self._result


_OK_PLAN = {"ok": True, "data": {
    "name": "换方案", "steps": [{"type": "wait", "params": {"seconds": "0"}}]}}


def test_ai_replan_waits_for_loading_brain(monkeypatch):
    """大脑正在加载：重规划必须等待就绪后再推理，而不是立即放弃。"""
    from dandanzhushou.ai import engine as ai_engine

    fake = _WaitBrain(_OK_PLAN)
    monkeypatch.setattr(ai_engine.time, "sleep", fake.tick)
    eng = _engine_with_fake_brain(None)
    eng._brain = fake

    reply = eng.replan(_request())
    assert reply is not None
    assert [s.type for s in reply.steps] == ["wait"]
    assert len(fake.prompts) == 1


def test_ai_replan_stops_waiting_when_user_cancels(monkeypatch):
    """等待加载期间用户点「停止」：立刻放弃，不误导成规划失败。"""
    from dandanzhushou.ai import engine as ai_engine

    fake = _WaitBrain(_OK_PLAN, polls=1000)
    monkeypatch.setattr(ai_engine.time, "sleep", fake.tick)
    eng = _engine_with_fake_brain(None)
    eng._brain = fake
    req = _request()
    req.cancel_check = lambda: True

    reply = eng.replan(req)
    assert reply is not None and reply.steps == []
    assert "停止" in reply.note
    assert fake.prompts == []


def test_ai_replan_times_out_waiting_for_load(monkeypatch):
    """加载迟迟不完成：有界等待后放弃，并把「加载超时」原因交给执行引擎。"""
    from dandanzhushou.ai import engine as ai_engine

    fake = _WaitBrain(_OK_PLAN, polls=10 ** 6)
    monkeypatch.setattr(ai_engine.time, "sleep", fake.tick)
    monkeypatch.setattr(ai_engine, "_REPLAN_LOAD_WAIT_S", 0.0)
    eng = _engine_with_fake_brain(None)
    eng._brain = fake

    reply = eng.replan(_request())
    assert reply is not None and reply.steps == []
    assert "加载超过" in reply.note
    assert fake.prompts == []


class _MemBrain(_WaitBrain):
    """内存不足失败态：start 成功即视为内存恢复、模型就绪。"""

    def __init__(self, result):
        super().__init__(result, polls=1)
        self.running = True
        self.load_state = "failed"
        self.load_error = "电脑可用内存不足（当前约 480 MB，建议至少保留 2900 MB）。"
        self.load_error_kind = "memory"
        self.start_calls = 0

    def start(self, *a, **k):
        self.start_calls += 1
        self.load_state = "loaded"
        self.is_loaded = True
        return True


def test_ai_replan_retries_after_memory_recovers(monkeypatch):
    """内存刚不足：短窗口内轮询可用内存，恢复后自动重新加载并完成重规划。"""
    from dandanzhushou.ai import brain as brain_mod
    from dandanzhushou.ai import engine as ai_engine

    fake = _MemBrain(_OK_PLAN)
    monkeypatch.setattr(ai_engine.time, "sleep", lambda _s: None)
    checks = {"n": 0}

    def _mem_check(required_mb=None):
        checks["n"] += 1
        return "可用内存不足" if checks["n"] <= 2 else ""

    monkeypatch.setattr(brain_mod, "memory_check_to_load", _mem_check)
    eng = _engine_with_fake_brain(None)
    eng._brain = fake

    reply = eng.replan(_request())
    assert reply is not None
    assert [s.type for s in reply.steps] == ["wait"]
    assert fake.start_calls == 1


def test_ai_replan_reports_memory_shortage_after_window(monkeypatch):
    """内存窗口内始终没恢复：如实回传内存不足原因（含可操作建议）。"""
    from dandanzhushou.ai import brain as brain_mod
    from dandanzhushou.ai import engine as ai_engine

    fake = _MemBrain(_OK_PLAN)
    monkeypatch.setattr(ai_engine.time, "sleep", lambda _s: None)
    monkeypatch.setattr(ai_engine, "_REPLAN_MEM_WAIT_S", 0.0)
    monkeypatch.setattr(brain_mod, "memory_check_to_load",
                        lambda required_mb=None: "可用内存不足")
    eng = _engine_with_fake_brain(None)
    eng._brain = fake

    reply = eng.replan(_request())
    assert reply is not None and reply.steps == []
    assert "内存不足" in reply.note
    assert fake.start_calls == 0


def test_web_replan_note_reaches_task_log(monkeypatch):
    """执行引擎必须原样展示规划器给出的不可用原因，而不是笼统的「未能给出」。"""

    class _FailingBridge:
        def submit(self, step, timeout=60.0):
            return {"ok": False, "message": "❌ 无法打开目标网站：连接超时"}

    planner = _RecordingReplanner([
        agent_loop.ReplanReply(
            steps=[], note="本地大脑加载超过 90 秒仍未完成，已停止等待。"),
    ])
    eng = TaskEngine(web_bridge=_FailingBridge(), allow_vision=True,
                     replanner=planner)
    (ok, _), logs = _run(eng, Task(name="打开官网", steps=[
        Step("web_open", {"url": "https://store.steampowered.com/about/"})]))

    assert ok is False
    joined = "\n".join(m for _, m in logs)
    assert "加载超过 90 秒" in joined
    assert "未能给出可行的替代做法" not in joined
    # 等待期间可随时被「停止」打断（回调已注入请求）
    assert planner.requests[0].cancel_check is not None


# ---------------------------------------------------------------------------
# 智能搜索（open="ai"）：AI 挑候选 + 打开后页面校验 + 失败自动顺延
# ---------------------------------------------------------------------------
_MIRROR_CANDIDATES = [
    {"text": "镜像 A", "href": "https://mirror-a.example/"},
    {"text": "镜像 B", "href": "https://mirror-b.example/"},
    {"text": "镜像 C", "href": "https://mirror-c.example/"},
]


def _ai_search_step():
    return Step("web_search", {"query": "某站 国内可用镜像", "site": "bing",
                               "open": "ai"})


def test_ai_search_follows_ai_order_and_verifies_page():
    """按 AI 排序逐条尝试：第 1 条打不开就跳过，第 3 条通过校验后回报网址。"""
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
        {"ok": False, "message": "❌ 点不开"},
        {"ok": True, "message": "已点击第 3 条并跳转"},
        {"ok": True, "title": "镜像 C 首页", "text": "镜像源配置",
         "url": "https://mirror-c.example/"},
    )
    seen: dict = {}

    def picker(target, candidates, cancel_check=None):
        seen["pick"] = (target, len(candidates))
        return [1, 3]

    def judge(target, url, title, text, trust="", cancel_check=None):
        seen.setdefault("judged", []).append(url)
        return True

    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     candidate_picker=picker, page_judge=judge)
    (ok, summary), logs = _run(eng, Task(name="找镜像",
                                         steps=[_ai_search_step()]))

    assert ok, summary
    assert seen["pick"] == ("某站 国内可用镜像", 3)
    assert seen["judged"] == ["https://mirror-c.example/"]
    assert [s["type"] for s in bridge.steps] == [
        "web_search", "web_result_click", "web_result_click",
        "web_page_digest"]
    assert bridge.steps[0]["params"]["collect"] == "6"
    joined = "\n".join(m for _, m in logs)
    assert "点不开，试下一条" in joined          # 第 1 条点击失败有如实提示
    assert "https://mirror-c.example/" in joined
    assert "AI 已校验为可用入口" in joined


def test_ai_search_tries_next_when_page_fails_verification():
    """页面能打开但不是可用入口（教程/无关页）：校验 False → 自动试下一条。"""
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "某教程", "text": "如何配置镜像",
         "url": "https://mirror-a.example/"},
        {"ok": True, "message": "已点击第 2 条"},
        {"ok": True, "title": "镜像 B", "text": "镜像源地址",
         "url": "https://mirror-b.example/"},
    )
    eng = TaskEngine(
        web_bridge=bridge, allow_vision=True,
        candidate_picker=lambda t, c, cancel_check=None: [1, 2],
        page_judge=lambda t, url, title, text, trust="", cancel_check=None:
            url == "https://mirror-b.example/")
    (ok, summary), logs = _run(eng, Task(name="找镜像",
                                         steps=[_ai_search_step()]))

    assert ok, summary
    joined = "\n".join(m for _, m in logs)
    assert "未通过校验" in joined
    assert "已选第 2 条" in joined


def test_ai_search_tries_every_candidate_not_only_ai_picks():
    """AI 只给了 [1]：其余候选仍要按原顺序逐个真实打开、读整页、判断。

    真人找镜像会翻完整个结果页，而不是模型说前三名就放弃；所以模型只
    负责优先顺序，没被排到的候选必须补在末尾全部试一遍。
    """
    candidates = [{"text": f"镜像入口 {i}",
                   "href": f"https://mirror{i}.example/"} for i in range(1, 6)]
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": candidates},
        *[item for i in range(1, 6) for item in (
            {"ok": True, "message": f"已点击第 {i} 条"},
            {"ok": True, "title": f"页面 {i}", "text": "镜像说明",
             "url": f"https://mirror{i}.example/"},
        )],
    )
    seen: list[str] = []

    def judge(target, url, title, text, links, trust="", cancel_check=None):
        seen.append(url)
        usable = url == "https://mirror5.example/"
        return {"usable": usable, "follow": 0,
                "reason": "可用镜像" if usable else "只是介绍页"}

    eng = TaskEngine(
        web_bridge=bridge, allow_vision=True,
        candidate_picker=lambda t, c, cancel_check=None: [1],
        page_entry_judge=judge)
    (ok, summary), logs = _run(eng, Task(name="找镜像",
                                         steps=[_ai_search_step()]))

    assert ok, summary
    # 每一条候选都被真实点开并送进 AI 判断，顺序是 AI 优先 + 原始补全
    assert seen == [f"https://mirror{i}.example/" for i in range(1, 6)]
    assert [s["params"]["index"] for s in bridge.steps
            if s["type"] == "web_result_click"] == ["1", "2", "3", "4", "5"]
    joined = "\n".join(m for _, m in logs)
    assert "已选第 5 条" in joined


def test_mirror_entry_message_states_mirror_and_url():
    """找到并打开镜像入口后：消息与任务结局都要写明「这是镜像站」和网址。"""
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES[:1]},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "镜像 A", "text": "镜像源",
         "url": "https://mirror-a.example/"},
    )
    eng = TaskEngine(
        web_bridge=bridge, allow_vision=True,
        candidate_picker=lambda t, c, cancel_check=None: [1],
        page_judge=lambda *a, **k: True)
    (ok, summary), logs = _run(eng, Task(name="找镜像",
                                         steps=[_ai_search_step()]))

    assert ok, summary
    joined = "\n".join(m for _, m in logs)
    assert "已选第 1 条「镜像 A」作为可用入口" in joined
    assert ("这是目标站点的镜像/替代入口，网址：https://mirror-a.example/"
            in joined)
    assert "已打开的镜像/替代入口：https://mirror-a.example/" in summary
    assert eng._web_entry_url == "https://mirror-a.example/"


def test_ai_entry_judge_follows_inner_link_then_accepts():
    """AI 判断「该页只是介绍，真正入口在页内第 2 条链接」：跟进进入再判断。
    用户要求：打开镜像站候选页后要往下滑、读整篇，按语义与域名判断；
    如果它只是介绍某镜像的文章，就顺着页面里的真实入口继续进去再判断。
    """
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "某导航文", "text": "本文推荐一个镜像",
         "url": "https://blog.example/post/1",
         "links": [{"text": "首页", "href": "https://blog.example/"},
                   {"text": "真实镜像", "href": "https://mirror-x.example/"}]},
        {"ok": True,
         "message": "已点击第 2 条页面链接并跳转到：https://mirror-x.example/"},
        {"ok": True, "title": "Mirror X", "text": "镜像首页",
         "url": "https://mirror-x.example/", "links": []},
    )
    seen: dict = {"urls": []}

    def entry_judge(target, url, title, text, links,
                    trust="", cancel_check=None):
        seen["urls"].append(url)
        if url == "https://blog.example/post/1":
            return {"usable": False, "follow": 2, "reason": "本文只是介绍"}
        return {"usable": True, "follow": 0, "reason": "镜像首页"}

    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     candidate_picker=lambda t, c, cancel_check=None: [1],
                     page_entry_judge=entry_judge)
    (ok, summary), logs = _run(eng, Task(name="找镜像",
                                         steps=[_ai_search_step()]))

    assert ok, summary
    # 两次判断：先文章页，再跟进入的真实镜像页
    assert seen["urls"] == ["https://blog.example/post/1",
                            "https://mirror-x.example/"]
    assert [s["type"] for s in bridge.steps] == [
        "web_search", "web_result_click", "web_page_digest",
        "web_link_click", "web_page_digest"]
    # 取正文前必须先滚动到底，否则只看首屏会把整页语义判错
    assert bridge.steps[2]["params"]["scroll"] == "1"
    assert bridge.steps[2]["params"]["chars"] == "6000"
    joined = "\n".join(m for _, m in logs)
    assert "跟进进入后重新判断" in joined
    assert "本文只是介绍" in joined          # AI 的判断理由对用户可见
    assert "已选第 1 条" in joined


def test_ai_entry_judge_without_follow_tries_next_candidate():
    """AI 判断页面不可用且没有可跟进的入口：换下一条候选，不硬当成功。"""
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "纯教程", "text": "如何配置镜像",
         "url": "https://blog.example/post/2", "links": []},
        {"ok": True, "message": "已点击第 2 条"},
        {"ok": True, "title": "镜像 B", "text": "镜像源地址",
         "url": "https://mirror-b.example/", "links": []},
    )
    eng = TaskEngine(
        web_bridge=bridge, allow_vision=True,
        candidate_picker=lambda t, c, cancel_check=None: [1, 2],
        page_entry_judge=lambda t, url, title, text, links,
        trust="", cancel_check=None: {
            "usable": url == "https://mirror-b.example/",
            "follow": 0, "reason": "教程" if "blog" in url else "镜像"})
    (ok, summary), logs = _run(eng, Task(name="找镜像",
                                         steps=[_ai_search_step()]))

    assert ok, summary
    joined = "\n".join(m for _, m in logs)
    assert "未通过校验" in joined
    assert "已选第 2 条" in joined
    assert "web_link_click" not in [s["type"] for s in bridge.steps]


def _follow_chain_bridge(depths: int):
    """构造一条「每页只有一条下一跳链接」的跟进链，最深到第 depths 跳。"""
    results = [{"ok": True, "message": "已搜索",
                "candidates": _MIRROR_CANDIDATES[:1]},
               {"ok": True, "message": "已点击第 1 条"}]
    for d in range(depths + 1):
        results.append({
            "ok": True, "title": f"第 {d} 跳", "text": "导航/介绍",
            "url": f"https://hop{d}.example/",
            "links": [{"text": "入口",
                       "href": f"https://hop{d + 1}.example/"}]})
        if d < depths:
            results.append({
                "ok": True,
                "message": "已点击第 1 条页面链接并跳转到："
                           f"https://hop{d + 1}.example/"})
    return _FakeBridge(*results)


def test_ai_entry_follow_reaches_ten_layers():
    """多级跳板（导航站→分类页→…→真实入口）要能一路跟进到第 10 层。

    用户要求把跟进层数推进到 10：层数不足时，真实入口在第 10 跳的站点
    会在到达之前就被判「不是可用入口」而放弃。
    """
    depths = 10
    bridge = _follow_chain_bridge(depths)
    final = f"https://hop{depths}.example/"

    def entry_judge(target, url, title, text, links,
                    trust="", cancel_check=None):
        return {"usable": url == final, "follow": 0 if url == final else 1,
                "reason": "真实入口" if url == final else "还要再下一层"}

    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     candidate_picker=lambda t, c, cancel_check=None: [1],
                     page_entry_judge=entry_judge)
    (ok, summary), logs = _run(eng, Task(name="找镜像",
                                         steps=[_ai_search_step()]))

    assert ok, summary
    assert [s["type"] for s in bridge.steps].count("web_link_click") == depths
    assert "已选第 1 条" in "\n".join(m for _, m in logs)


def test_ai_entry_follow_stops_at_ten_layers():
    """跟进链永远指不到真实入口时，10 层后必须收手，不能无休止点下去。"""
    bridge = _follow_chain_bridge(11)
    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     candidate_picker=lambda t, c, cancel_check=None: [1],
                     page_entry_judge=lambda t, url, title, text, links,
                     trust="", cancel_check=None: {
                         "usable": False, "follow": 1, "reason": "永远还有下一层"})
    (ok, summary), logs = _run(eng, Task(name="找镜像",
                                         steps=[_ai_search_step()]))

    assert not ok
    assert [s["type"] for s in bridge.steps].count("web_link_click") == 10
    assert "未通过校验" in "\n".join(m for _, m in logs)


def test_ai_entry_follow_ignored_when_page_already_usable():
    """AI 既说页面可用、又给了 follow 序号：按可用接受，不再往下跳。"""
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES[:1]},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "镜像首页", "text": "镜像服务",
         "url": "https://mirror-x.example/",
         "links": [{"text": "入口", "href": "https://mirror-y.example/"}]},
    )
    eng = TaskEngine(
        web_bridge=bridge, allow_vision=True,
        candidate_picker=lambda t, c, cancel_check=None: [1],
        page_entry_judge=lambda t, url, title, text, links, trust="",
        cancel_check=None: {"usable": True, "follow": 1, "reason": "可用"})
    (ok, summary), logs = _run(eng, Task(name="找镜像",
                                         steps=[_ai_search_step()]))

    assert ok, summary
    assert "web_link_click" not in [s["type"] for s in bridge.steps]


def test_ai_entry_follow_out_of_range_link_tries_next_candidate():
    """AI 给的页内序号超出真实链接数：点不开就换下一条候选，绝不猜别的链接。"""
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "导航文", "text": "介绍",
         "url": "https://blog.example/1",
         "links": [{"text": "首页", "href": "https://blog.example/"}]},
        {"ok": False, "message": "页内第 99 条链接不存在"},
        {"ok": True, "message": "已点击第 2 条"},
        {"ok": True, "title": "镜像 B", "text": "镜像源地址",
         "url": "https://mirror-b.example/", "links": []},
    )

    def judge(target, url, title, text, links, trust="", cancel_check=None):
        if url == "https://blog.example/1":
            return {"usable": False, "follow": 99, "reason": "入口在链接里"}
        return {"usable": True, "follow": 0, "reason": "镜像"}

    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     candidate_picker=lambda t, c, cancel_check=None: [1, 2],
                     page_entry_judge=judge)
    (ok, summary), logs = _run(eng, Task(name="找镜像",
                                         steps=[_ai_search_step()]))

    assert ok, summary
    clicks = [s for s in bridge.steps if s["type"] == "web_link_click"]
    assert [s["params"]["index"] for s in clicks] == ["99"]
    joined = "\n".join(m for _, m in logs)
    assert "页内入口链接点不开" in joined
    assert "已选第 2 条" in joined


def test_ai_entry_follow_digest_failure_tries_next_candidate():
    """跟进后页面读不出来：如实记「页面读取失败」，换下一条候选。"""
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "导航文", "text": "介绍",
         "url": "https://blog.example/1",
         "links": [{"text": "入口", "href": "https://mirror-b.example/"}]},
        {"ok": True, "message": "已点击页内第 1 条"},
        {"ok": False, "message": "页面读取超时"},
        {"ok": True, "message": "已点击第 2 条"},
        {"ok": True, "title": "镜像 B", "text": "镜像源地址",
         "url": "https://mirror-b.example/", "links": []},
    )

    def judge(target, url, title, text, links, trust="", cancel_check=None):
        if url == "https://blog.example/1":
            return {"usable": False, "follow": 1, "reason": "入口在链接里"}
        return {"usable": True, "follow": 0, "reason": "镜像"}

    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     candidate_picker=lambda t, c, cancel_check=None: [1, 2],
                     page_entry_judge=judge)
    (ok, summary), logs = _run(eng, Task(name="找镜像",
                                         steps=[_ai_search_step()]))

    assert ok, summary
    joined = "\n".join(m for _, m in logs)
    assert "页面读取失败" in joined
    assert "已选第 2 条" in joined


def test_ai_entry_follow_back_to_target_host_is_rejected():
    """跟进的页内链接又跳回目标站点本身：不是镜像，换下一条候选。"""
    step = Step("web_search", {"query": "GitHub 镜像", "site": "bing",
                               "open": "ai", "target": "https://github.com/"})
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "导航文", "text": "介绍",
         "url": "https://blog.example/1",
         "links": [{"text": "官网", "href": "https://github.com/"}]},
        {"ok": True, "message": "已点击页内第 1 条"},
        {"ok": True, "title": "GitHub", "text": "官网首页",
         "url": "https://github.com/", "links": []},
        {"ok": True, "message": "已点击第 2 条"},
        {"ok": True, "title": "镜像 B", "text": "镜像源地址",
         "url": "https://mirror-b.example/", "links": []},
    )

    def judge(target, url, title, text, links, trust="", cancel_check=None):
        if url == "https://blog.example/1":
            return {"usable": False, "follow": 1, "reason": "入口在链接里"}
        return {"usable": True, "follow": 0, "reason": "镜像"}

    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     candidate_picker=lambda t, c, cancel_check=None: [1, 2],
                     page_entry_judge=judge)
    (ok, summary), logs = _run(eng, Task(name="找镜像", steps=[step]))

    assert ok, summary
    joined = "\n".join(m for _, m in logs)
    assert "原站本身" in joined
    assert "已选第 2 条" in joined


def test_ai_entry_follow_rechecks_trust_after_each_hop():
    """每层都要重跑可信度：跟进后的页面被判风险，就换下一条候选。"""
    class _Blocked:
        score = 0
        level = "风险"
        blocked = True
        reasons = ["页面索要登录密码，疑似钓鱼"]

        def summary(self):
            return "风险（0/100）"

    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "导航文", "text": "介绍",
         "url": "https://blog.example/1",
         "links": [{"text": "入口", "href": "https://evil.example/"}]},
        {"ok": True, "message": "已点击页内第 1 条"},
        {"ok": True, "title": "钓鱼页", "text": "请输入账号密码",
         "url": "https://evil.example/", "links": []},
        {"ok": True, "message": "已点击第 2 条"},
        {"ok": True, "title": "镜像 B", "text": "镜像源地址",
         "url": "https://mirror-b.example/", "links": []},
    )

    def judge(target, url, title, text, links, trust="", cancel_check=None):
        if url == "https://blog.example/1":
            return {"usable": False, "follow": 1, "reason": "入口在链接里"}
        return {"usable": True, "follow": 0, "reason": "镜像"}

    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     candidate_picker=lambda t, c, cancel_check=None: [1, 2],
                     page_entry_judge=judge,
                     trust_scorer=lambda u, d, t: (
                         _Blocked() if "evil" in u else None))
    (ok, summary), logs = _run(eng, Task(name="找镜像",
                                         steps=[_ai_search_step()]))

    assert ok, summary
    joined = "\n".join(m for _, m in logs)
    assert "被过滤" in joined
    assert "已选第 2 条" in joined


def test_ai_entry_follow_budget_resets_for_next_candidate():
    """10 层预算按候选计：第 1 条耗尽后，第 2 条仍能完整跟进到真实入口。"""
    results = [{"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
               {"ok": True, "message": "已点击第 1 条"}]
    for d in range(11):                      # 第 1 条：永远指不到真实入口
        results.append({"ok": True, "title": f"坏链 {d}", "text": "导航",
                        "url": f"https://bad{d}.example/", "links": []})
        if d < 10:
            results.append({"ok": True, "message": "已点击页内第 1 条"})
    results.append({"ok": True, "message": "已点击第 2 条"})
    for d in range(11):                      # 第 2 条：第 10 跳才是真实入口
        results.append({"ok": True, "title": f"好链 {d}", "text": "导航",
                        "url": f"https://good{d}.example/", "links": []})
        if d < 10:
            results.append({"ok": True, "message": "已点击页内第 1 条"})
    bridge = _FakeBridge(*results)

    def judge(target, url, title, text, links, trust="", cancel_check=None):
        if url == "https://good10.example/":
            return {"usable": True, "follow": 0, "reason": "真实入口"}
        return {"usable": False, "follow": 1, "reason": "还要再下一层"}

    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     candidate_picker=lambda t, c, cancel_check=None: [1, 2],
                     page_entry_judge=judge)
    (ok, summary), logs = _run(eng, Task(name="找镜像",
                                         steps=[_ai_search_step()]))

    assert ok, summary
    assert [s["type"] for s in bridge.steps].count("web_link_click") == 20
    assert "已选第 2 条" in "\n".join(m for _, m in logs)


def test_ai_entry_follow_stops_immediately_when_user_cancels():
    """AI 判断期间用户点了停止：不再点下一条页内链接，任务立即中止。"""
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES[:1]},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "导航文", "text": "介绍",
         "url": "https://blog.example/1",
         "links": [{"text": "入口", "href": "https://mirror-x.example/"}]},
    )
    holder: dict = {}

    def judge(target, url, title, text, links, trust="", cancel_check=None):
        holder["engine"].request_stop()
        return {"usable": False, "follow": 1, "reason": "还要再下一层"}

    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     candidate_picker=lambda t, c, cancel_check=None: [1],
                     page_entry_judge=judge)
    holder["engine"] = eng
    (ok, _), logs = _run(eng, Task(name="找镜像", steps=[_ai_search_step()]))

    assert ok is False
    assert "web_link_click" not in [s["type"] for s in bridge.steps]
    assert "已放弃候选尝试" in "\n".join(m for _, m in logs)


def test_ai_entry_follow_judge_failure_keeps_current_page():
    """跟进到一半 AI 判断抛异常：按已打开页面接受，不把任务判失败。"""
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES[:1]},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "导航文", "text": "介绍",
         "url": "https://blog.example/1",
         "links": [{"text": "入口", "href": "https://mirror-x.example/"}]},
        {"ok": True, "message": "已点击页内第 1 条"},
        {"ok": True, "title": "Mirror X", "text": "镜像首页",
         "url": "https://mirror-x.example/", "links": []},
    )

    def judge(target, url, title, text, links, trust="", cancel_check=None):
        if url == "https://blog.example/1":
            return {"usable": False, "follow": 1, "reason": "入口在链接里"}
        raise RuntimeError("模型进程异常")

    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     candidate_picker=lambda t, c, cancel_check=None: [1],
                     page_entry_judge=judge)
    (ok, summary), logs = _run(eng, Task(name="找镜像",
                                         steps=[_ai_search_step()]))

    assert ok, summary
    assert "AI 校验页面失败" in "\n".join(m for _, m in logs)


def test_ai_entry_follow_self_cycle_terminates_after_ten_layers():
    """页内链接指回同一页面（自循环）：同样受 10 层预算约束，必须收手。

    「一直往下指」的链条至少还能靠深度收敛；站内互链（导航页→导航页）是
    真正的死循环，若预算判断写错会一直点下去。这里每层链接都指回本页，
    断言真实点击恰好 10 次、随后如实判失败。
    """
    page = {"ok": True, "title": "循环导航页", "text": "导航",
            "url": "https://loop.example/",
            "links": [{"text": "入口", "href": "https://loop.example/"}]}
    results = [{"ok": True, "message": "已搜索",
                "candidates": _MIRROR_CANDIDATES[:1]},
               {"ok": True, "message": "已点击第 1 条"}]
    for d in range(11):
        results.append(dict(page))
        if d < 10:
            results.append({"ok": True, "message": "已点击第 1 条页面链接"})
    bridge = _FakeBridge(*results)

    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     candidate_picker=lambda t, c, cancel_check=None: [1],
                     page_entry_judge=lambda t, url, title, text, links,
                     trust="", cancel_check=None: {
                         "usable": False, "follow": 1, "reason": "入口在下一页"})
    (ok, summary), logs = _run(eng, Task(name="找镜像",
                                         steps=[_ai_search_step()]))

    assert not ok
    assert [s["type"] for s in bridge.steps].count("web_link_click") == 10
    assert "未通过校验" in "\n".join(m for _, m in logs)


def test_ai_entry_follow_non_numeric_index_is_ignored():
    """AI 把 follow 写成「下一层」这类非数字：不得抛异常，也不得瞎点链接。

    模型输出不受控，把序号写成自然语言很常见；坏值必须按「不跟进」处理，
    换下一条候选，而不是让整个任务崩在 int() 上。
    """
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "导航文", "text": "介绍",
         "url": "https://blog.example/1",
         "links": [{"text": "入口", "href": "https://mirror-b.example/"}]},
        {"ok": True, "message": "已点击第 2 条"},
        {"ok": True, "title": "镜像 B", "text": "镜像源地址",
         "url": "https://mirror-b.example/", "links": []},
    )

    def judge(target, url, title, text, links, trust="", cancel_check=None):
        if url == "https://blog.example/1":
            return {"usable": False, "follow": "下一层", "reason": "入口在链接里"}
        return {"usable": True, "follow": 0, "reason": "镜像"}

    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     candidate_picker=lambda t, c, cancel_check=None: [1, 2],
                     page_entry_judge=judge)
    (ok, summary), logs = _run(eng, Task(name="找镜像",
                                         steps=[_ai_search_step()]))

    assert ok, summary
    assert "web_link_click" not in [s["type"] for s in bridge.steps]
    assert "已选第 2 条" in "\n".join(m for _, m in logs)


def test_ai_entry_follow_negative_index_never_clicks_link():
    """AI 给出负数 follow：按「不跟进」处理，绝不拿 -3 去点页内链接。"""
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "导航文", "text": "介绍",
         "url": "https://blog.example/1",
         "links": [{"text": "入口", "href": "https://mirror-b.example/"}]},
        {"ok": True, "message": "已点击第 2 条"},
        {"ok": True, "title": "镜像 B", "text": "镜像源地址",
         "url": "https://mirror-b.example/", "links": []},
    )

    def judge(target, url, title, text, links, trust="", cancel_check=None):
        if url == "https://blog.example/1":
            return {"usable": False, "follow": -3, "reason": "入口在链接里"}
        return {"usable": True, "follow": 0, "reason": "镜像"}

    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     candidate_picker=lambda t, c, cancel_check=None: [1, 2],
                     page_entry_judge=judge)
    (ok, summary), logs = _run(eng, Task(name="找镜像",
                                         steps=[_ai_search_step()]))

    assert ok, summary
    assert "web_link_click" not in [s["type"] for s in bridge.steps]
    assert "已选第 2 条" in "\n".join(m for _, m in logs)


def test_ai_entry_follow_usable_wins_on_last_allowed_layer():
    """第 10 层（预算用尽的最后一跳）AI 判可用：即使同时给了 follow 也直接接受。"""
    depths = 10
    final = f"https://hop{depths}.example/"
    bridge = _follow_chain_bridge(depths)

    def entry_judge(target, url, title, text, links,
                    trust="", cancel_check=None):
        if url == final:
            return {"usable": True, "follow": 5, "reason": "真实入口"}
        return {"usable": False, "follow": 1, "reason": "还要再下一层"}

    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     candidate_picker=lambda t, c, cancel_check=None: [1],
                     page_entry_judge=entry_judge)
    (ok, summary), logs = _run(eng, Task(name="找镜像",
                                         steps=[_ai_search_step()]))

    assert ok, summary
    assert [s["type"] for s in bridge.steps].count("web_link_click") == depths
    assert "已选第 1 条" in "\n".join(m for _, m in logs)


def test_ai_entry_follow_link_click_fails_on_third_hop_switches_candidate():
    """跟进到第 3 跳时页内链接点不开：如实记失败原因并换下一条候选。"""
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "跳 0", "text": "导航",
         "url": "https://h0.example/",
         "links": [{"text": "入口", "href": "https://h1.example/"}]},
        {"ok": True, "message": "已点击页内第 1 条"},
        {"ok": True, "title": "跳 1", "text": "导航",
         "url": "https://h1.example/",
         "links": [{"text": "入口", "href": "https://h2.example/"}]},
        {"ok": True, "message": "已点击页内第 1 条"},
        {"ok": True, "title": "跳 2", "text": "导航",
         "url": "https://h2.example/",
         "links": [{"text": "入口", "href": "https://h3.example/"}]},
        {"ok": False, "message": "链接已失效"},
        {"ok": True, "message": "已点击第 2 条"},
        {"ok": True, "title": "镜像 B", "text": "镜像源地址",
         "url": "https://mirror-b.example/", "links": []},
    )

    def judge(target, url, title, text, links, trust="", cancel_check=None):
        if url.startswith("https://h"):
            return {"usable": False, "follow": 1, "reason": "入口在链接里"}
        return {"usable": True, "follow": 0, "reason": "镜像"}

    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     candidate_picker=lambda t, c, cancel_check=None: [1, 2],
                     page_entry_judge=judge)
    (ok, summary), logs = _run(eng, Task(name="找镜像",
                                         steps=[_ai_search_step()]))

    assert ok, summary
    assert [s["type"] for s in bridge.steps].count("web_link_click") == 3
    joined = "\n".join(m for _, m in logs)
    assert "页内入口链接点不开" in joined
    assert "已选第 2 条" in joined


def test_ai_entry_follow_digest_fails_on_tenth_hop_switches_candidate():
    """第 10 跳页面读不出来：跟进预算已用尽，如实记「页面读取失败」换候选。"""
    results = [{"ok": True, "message": "已搜索",
                "candidates": _MIRROR_CANDIDATES},
               {"ok": True, "message": "已点击第 1 条"}]
    for d in range(10):
        results.append({"ok": True, "title": f"跳 {d}", "text": "导航",
                        "url": f"https://hop{d}.example/",
                        "links": [{"text": "入口",
                                   "href": f"https://hop{d + 1}.example/"}]})
        results.append({"ok": True, "message": "已点击页内第 1 条"})
    results.append({"ok": False, "message": "页面读取超时"})
    results.append({"ok": True, "message": "已点击第 2 条"})
    results.append({"ok": True, "title": "镜像 B", "text": "镜像源地址",
                    "url": "https://mirror-b.example/", "links": []})
    bridge = _FakeBridge(*results)

    def judge(target, url, title, text, links, trust="", cancel_check=None):
        if url.startswith("https://hop"):
            return {"usable": False, "follow": 1, "reason": "还要再下一层"}
        return {"usable": True, "follow": 0, "reason": "镜像"}

    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     candidate_picker=lambda t, c, cancel_check=None: [1, 2],
                     page_entry_judge=judge)
    (ok, summary), logs = _run(eng, Task(name="找镜像",
                                         steps=[_ai_search_step()]))

    assert ok, summary
    assert [s["type"] for s in bridge.steps].count("web_link_click") == 10
    joined = "\n".join(m for _, m in logs)
    assert "页面读取失败" in joined
    assert "已选第 2 条" in joined


def test_ai_entry_follow_uses_judge_link_index_each_layer():
    """每层都要按 AI 当层给出的合法序号点击，不能沿用上一层的序号。"""
    pages = [("https://p0.example/", "https://q0.example/"),
             ("https://p2.example/", "https://q1.example/"),
             ("https://p3.example/", "https://q2.example/")]
    links = [{"text": "a", "href": "https://x1.example/"},
             {"text": "b", "href": "https://x2.example/"},
             {"text": "c", "href": "https://x3.example/"}]
    results = [{"ok": True, "message": "已搜索",
                "candidates": _MIRROR_CANDIDATES[:1]},
               {"ok": True, "message": "已点击第 1 条"}]
    for i, (url, _) in enumerate(pages):
        results.append({"ok": True, "title": f"跳 {i}", "text": "导航",
                        "url": url, "links": links})
        results.append({"ok": True, "message": "已点击页内链接"})
    results.append({"ok": True, "title": "镜像", "text": "镜像源",
                    "url": "https://p4.example/", "links": []})
    bridge = _FakeBridge(*results)

    follows = {"https://p0.example/": 2, "https://p2.example/": 3,
               "https://p3.example/": 1}

    def judge(target, url, title, text, links, trust="", cancel_check=None):
        if url in follows:
            return {"usable": False, "follow": follows[url], "reason": "下一层"}
        return {"usable": True, "follow": 0, "reason": "镜像"}

    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     candidate_picker=lambda t, c, cancel_check=None: [1],
                     page_entry_judge=judge)
    (ok, summary), logs = _run(eng, Task(name="找镜像",
                                         steps=[_ai_search_step()]))

    assert ok, summary
    clicks = [s for s in bridge.steps if s["type"] == "web_link_click"]
    assert [s["params"]["index"] for s in clicks] == ["2", "3", "1"]


def test_ai_entry_follow_stop_on_ninth_layer_halts():
    """跟进到第 9 层时用户点停止：不再点第 10 次，任务立即中止。"""
    bridge = _follow_chain_bridge(10)
    holder: dict = {}

    def judge(target, url, title, text, links, trust="", cancel_check=None):
        if url == "https://hop9.example/":
            holder["engine"].request_stop()
        return {"usable": False, "follow": 1, "reason": "还要再下一层"}

    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     candidate_picker=lambda t, c, cancel_check=None: [1],
                     page_entry_judge=judge)
    holder["engine"] = eng
    (ok, _), logs = _run(eng, Task(name="找镜像", steps=[_ai_search_step()]))

    assert ok is False
    assert [s["type"] for s in bridge.steps].count("web_link_click") == 9
    assert "已放弃候选尝试" in "\n".join(m for _, m in logs)


def test_low_trust_reasons_are_passed_to_ai_judge():
    """可信度评分与扣分原因必须喂给 AI 校验。

    实测教训：一篇「GitHub 镜像收集文」能正常打开，离线评估判低分
    （内容不符），但只看正文的 AI 容易把它当成可用入口。把评分与原因
    一起给模型，它才能判断"这只是介绍，不是入口"。
    """
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES[:1]},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "2026 最新镜像收集", "text": "github 镜像介绍",
         "url": "https://article.example/post/1"},
    )
    seen: dict = {}

    class _Report:
        score = 45
        level = "低"
        blocked = False
        reasons = ["页面未提及目标站点或查询关键词，内容不符"]

        def summary(self):
            return "低（45/100）"

    def judge(target, url, title, text, trust="", cancel_check=None):
        seen["trust"] = trust
        return True

    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     candidate_picker=lambda t, c, cancel_check=None: [1],
                     page_judge=judge,
                     trust_scorer=lambda u, d, t: _Report())
    (ok, summary), _ = _run(eng, Task(name="找镜像",
                                      steps=[_ai_search_step()]))

    assert ok, summary
    assert "低（45/100）" in seen["trust"]
    assert "内容不符" in seen["trust"]


def test_ai_search_all_candidates_fail_enters_web_replan():
    """所有候选都打不开：抛 WebAccessFailure，进入既有网页重规划通道。"""
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES[:2]},
        {"ok": False, "message": "❌ 打不开 A"},
        {"ok": False, "message": "❌ 打不开 B"},
    )
    planner = _RecordingReplanner([agent_loop.ReplanReply(steps=[])])
    eng = TaskEngine(web_bridge=bridge, allow_vision=True, replanner=planner,
                     page_judge=lambda *a, **k: True)
    (ok, _), logs = _run(eng, Task(name="t", steps=[_ai_search_step()]))

    assert ok is False
    assert planner.requests and planner.requests[0].stage == "web"
    joined = "\n".join(m for _, m in logs)
    assert "均打不开或未通过页面校验" in joined


def test_ai_search_without_callbacks_falls_back_to_result_order():
    """未注入 AI 回调：按搜索结果原始顺序尝试，页面摘要失败也不误判。"""
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
        {"ok": True, "message": "已打开 A"},
        {"ok": False, "message": "摘要失败"},
    )
    eng = TaskEngine(web_bridge=bridge, allow_vision=True)
    (ok, summary), logs = _run(eng, Task(name="t", steps=[_ai_search_step()]))

    assert ok, summary
    joined = "\n".join(m for _, m in logs)
    assert "按离线上网特征" in joined
    assert "AI 未给出校验结论" in joined


def test_ai_search_stops_between_candidates():
    """挑选期间用户点了停止：不再继续打开候选，任务被中止。"""
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES})
    holder: dict = {}

    def picker(target, candidates, cancel_check=None):
        holder["engine"].request_stop()
        return [1]

    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     candidate_picker=picker)
    holder["engine"] = eng
    (ok, _), logs = _run(eng, Task(name="t", steps=[_ai_search_step()]))

    assert ok is False
    assert [s["type"] for s in bridge.steps] == ["web_search"]
    assert "已放弃候选尝试" in "\n".join(m for _, m in logs)


def test_ai_search_filters_low_trust_and_annotates_level():
    """可信度过滤：低可信/风险站点被跳过，最终选用高可信并标注等级。"""
    from dandanzhushou.ai import trust as trust_mod

    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "A", "text": "x",
         "url": "https://mirror-a.example/"},
        {"ok": True, "message": "已点击第 2 条"},
        {"ok": True, "title": "镜像 B", "text": "镜像源",
         "url": "https://mirror-b.example/"},
    )

    def scorer(url, digest, target):
        if "mirror-a" in url:
            return trust_mod.TrustReport(score=20, level="风险", blocked=True,
                                         reasons=["镜像页面向用户索要密码（高危）"])
        return trust_mod.TrustReport(score=88, level="高", blocked=False,
                                     reasons=[])

    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     candidate_picker=lambda t, c, cancel_check=None: [1, 2],
                     page_judge=lambda *a, **k: True,
                     trust_scorer=scorer)
    (ok, summary), logs = _run(eng, Task(name="t", steps=[_ai_search_step()]))

    assert ok, summary
    joined = "\n".join(m for _, m in logs)
    assert "被过滤：可信度风险" in joined        # 第 1 条命中安全底线被拦截
    assert "可信度参考：高" in joined             # 第 2 条只作参考，由 AI 判断
    assert "可信度：高（88/100）" in joined        # 最终结果标注等级
    # 被过滤的站点没有进入 AI 语义校验
    assert joined.index("被过滤") < joined.index("已选第 2 条")


def test_ai_search_without_trust_scorer_marks_unassessed():
    """未注入评估器（测试环境）：流程不中断，结果如实标注「未评估」。"""
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "镜像 A", "text": "镜像源",
         "url": "https://mirror-a.example/"},
    )
    eng = TaskEngine(web_bridge=bridge, allow_vision=True)
    (ok, _), logs = _run(eng, Task(name="t", steps=[_ai_search_step()]))
    assert ok
    assert "可信度：未评估" in "\n".join(m for _, m in logs)


def test_ai_search_uses_failed_site_as_target():
    """原站失败后改走智能搜索：AI 判定目标必须是刚才失败的那个站点。"""
    bridge = _FakeBridge(
        {"ok": False, "message": _FAIL_DIAG},
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "镜像 A", "text": "镜像源",
         "url": "https://mirror-a.example/"},
    )
    seen: dict = {}

    def picker(target, candidates, cancel_check=None):
        seen["target"] = target
        return [1]

    planner = _RecordingReplanner([
        agent_loop.ReplanReply(steps=[_ai_search_step()]),
    ])
    eng = TaskEngine(web_bridge=bridge, allow_vision=True, replanner=planner,
                     candidate_picker=picker,
                     page_judge=lambda *a, **k: True)
    (ok, summary), _ = _run(eng, Task(name="t", steps=[
        Step("web_open", {"url": "https://target.example/page"})]))

    assert ok, summary
    assert seen["target"] == "https://target.example/page"


# ---------------------------------------------------------------------------
# 不依赖模型守规矩的自动筛选：open 留空 + 模型规划失败时的离线兜底
# ---------------------------------------------------------------------------
def test_web_search_without_open_auto_selects_entry():
    """open 留空也必须自动挑选并打开入口，而不是只把结果页摆给用户。"""
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "镜像 A", "text": "镜像源",
         "url": "https://mirror-a.example/"},
    )
    eng = TaskEngine(web_bridge=bridge, allow_vision=True)
    (ok, summary), logs = _run(eng, Task(name="t", steps=[
        Step("web_search", {"query": "某站 镜像"})]))

    assert ok, summary
    assert [s["type"] for s in bridge.steps] == [
        "web_search", "web_result_click", "web_page_digest"]
    joined = "\n".join(m for _, m in logs)
    assert "已选第 1 条" in joined
    assert "https://mirror-a.example/" in joined


def test_ai_search_prefers_safe_url_shape_without_ai():
    """无 AI 排序时按本地特征排序：明文+高风险后缀排后，先试正常 HTTPS 站点。"""
    candidates = [
        {"text": "广告页", "href": "http://mirror-a.tk/"},
        {"text": "镜像 B", "href": "https://mirror-b.example/"},
    ]
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": candidates},
        {"ok": True, "message": "已点击第 2 条"},
        {"ok": True, "title": "镜像 B", "text": "镜像源",
         "url": "https://mirror-b.example/"},
    )
    eng = TaskEngine(web_bridge=bridge, allow_vision=True)
    (ok, summary), logs = _run(eng, Task(name="t", steps=[
        _ai_search_step()]))

    assert ok, summary
    assert bridge.steps[1]["type"] == "web_result_click"
    assert bridge.steps[1]["params"]["index"] == "2"
    assert "按离线上网特征" in "\n".join(m for _, m in logs)


def test_web_open_failure_auto_retrieves_mirror_when_ai_cannot_plan():
    """模型规划不出来（如内存不足）时不许直接失败：自动检索并打开替代入口。"""
    bridge = _FakeBridge(
        {"ok": False, "message": _FAIL_DIAG},
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "镜像 A", "text": "镜像源与配置说明",
         "url": "https://mirror-a.example/"},
    )
    planner = _RecordingReplanner([
        agent_loop.ReplanReply(
            steps=[], note="电脑可用内存不足（当前约 400 MB，需要约 2955 MB）"),
    ])
    eng = TaskEngine(web_bridge=bridge, allow_vision=True, replanner=planner)
    (ok, summary), logs = _run(eng, Task(name="打开站点", steps=[
        Step("web_open", {"url": "https://target.example/page"})]))

    assert ok, summary
    joined = "\n".join(m for _, m in logs)
    assert "内存不足" in joined                 # 真实原因如实展示
    assert "改为自动检索" in joined              # 不因模型缺席而终止
    # 检索词只用失败站点主机名本身，不拼接「镜像」这类固定词模板
    assert bridge.steps[1]["params"]["query"] == "target.example"
    assert "镜像" not in bridge.steps[1]["params"]["query"]
    assert "已选第 1 条" in joined
    assert "https://mirror-a.example/" in joined
    assert [s["type"] for s in bridge.steps] == [
        "web_open", "web_search", "web_result_click", "web_page_digest"]


def test_auto_search_uses_ai_generated_query():
    """失败后搜什么词、在哪个搜索站，由 AI 决定，不是程序拼词模板。"""

    class _Planner:
        last_call_note = ("外部 AI 已参与搜索策略：本次 88 tokens，"
                          "累计 88 tokens / 1 次调用")

        def __init__(self):
            self.seen_failure = ""

        def plan(self, target, goal, failure="", cancel_check=None):
            self.seen_failure = failure
            return {"queries": ["GitHub 国内加速访问"], "engine": "bing"}

    planner = _Planner()
    bridge = _FakeBridge(
        {"ok": False, "message": _FAIL_DIAG},
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "镜像 A", "text": "GitHub 镜像",
         "url": "https://mirror-a.example/"},
    )
    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     search_planner=planner.plan)
    (ok, summary), logs = _run(eng, Task(name="用镜像站访问 GitHub", steps=[
        Step("web_open", {"url": "https://github.com/"})]))

    assert ok, summary
    params = bridge.steps[1]["params"]
    assert params["query"] == "GitHub 国内加速访问"     # AI 给的词
    assert params["site"] == "bing"
    assert "88 tokens" in "\n".join(m for _, m in logs)
    # 失败原因必须一并交给 AI：它才知道这个域名已失效、该找别的入口
    assert "无法打开目标网站" in planner.seen_failure


def test_ai_judge_can_accept_low_trust_page():
    """AI 可用时可信度只作参考：模型判断可用就采用，规则不再替它过滤。"""
    from dandanzhushou.ai import trust as trust_mod

    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "镜像 A", "text": "GitHub 镜像",
         "url": "https://mirror-a.example/"},
    )
    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     page_judge=lambda *a, **k: True,
                     trust_scorer=lambda u, d, t: trust_mod.TrustReport(
                         score=40, level="低", blocked=False,
                         reasons=["正文偏短"]))
    (ok, summary), logs = _run(eng, Task(name="t", steps=[
        Step("web_search", {"query": "GitHub 镜像站"})]))

    assert ok, summary
    joined = "\n".join(m for _, m in logs)
    assert "可信度参考：低（40/100）" in joined
    assert "已选第 1 条" in joined


def test_low_trust_filtered_when_no_ai_judge():
    """没有 AI 校验时仍按离线档位过滤：低可信换下一条。"""
    from dandanzhushou.ai import trust as trust_mod

    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES[:2]},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "A", "text": "x",
         "url": "https://mirror-a.example/"},
        {"ok": True, "message": "已点击第 2 条"},
        {"ok": True, "title": "B", "text": "y",
         "url": "https://mirror-b.example/"},
    )

    def scorer(url, digest, target):
        low = "mirror-a" in url
        return trust_mod.TrustReport(
            score=40 if low else 88, level="低" if low else "高",
            blocked=False, reasons=["正文偏短"] if low else [])

    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     trust_scorer=scorer)      # 无 page_judge
    (ok, summary), logs = _run(eng, Task(name="t", steps=[
        Step("web_search", {"query": "GitHub 镜像站"})]))

    assert ok, summary
    joined = "\n".join(m for _, m in logs)
    assert "第 1 条被过滤：可信度低" in joined
    assert "已选第 2 条" in joined


def test_medium_trust_accepted_when_no_ai_judge():
    """离线档位只拒绝「低/风险」：中等可信照常采用。"""
    from dandanzhushou.ai import trust as trust_mod

    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "A", "text": "x",
         "url": "https://mirror-a.example/"},
    )
    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     trust_scorer=lambda u, d, t: trust_mod.TrustReport(
                         score=60, level="中", blocked=False, reasons=[]))
    (ok, summary), logs = _run(eng, Task(name="t", steps=[
        Step("web_search", {"query": "GitHub 镜像站"})]))

    assert ok, summary
    assert "可信度评估：中（60/100）" in "\n".join(m for _, m in logs)


def test_search_planner_exception_falls_back_to_host():
    """AI 生成搜索词抛异常：退回主机名继续，不因 AI 故障中断任务。"""
    def boom(target, goal, failure="", cancel_check=None):
        raise RuntimeError("网络中断")

    bridge = _FakeBridge(
        {"ok": False, "message": _FAIL_DIAG},
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "镜像 A", "text": "镜像",
         "url": "https://mirror-a.example/"},
    )
    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     search_planner=boom)
    (ok, summary), logs = _run(eng, Task(name="t", steps=[
        Step("web_open", {"url": "https://target.example/page"})]))

    assert ok, summary
    assert bridge.steps[1]["params"]["query"] == "target.example"
    assert "AI 生成搜索策略失败（网络中断）" in "\n".join(
        m for _, m in logs)


def test_search_planner_bad_payload_falls_back_to_host():
    """AI 没给出有效搜索词：退回主机名，并如实标注不是 AI 决定的。"""
    bridge = _FakeBridge(
        {"ok": False, "message": _FAIL_DIAG},
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "镜像 A", "text": "镜像",
         "url": "https://mirror-a.example/"},
    )
    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     search_planner=lambda t, g, failure="", cancel_check=None: {
                         "queries": [], "engine": "bing"})
    (ok, summary), logs = _run(eng, Task(name="t", steps=[
        Step("web_open", {"url": "https://target.example/page"})]))

    assert ok, summary
    params = bridge.steps[1]["params"]
    assert params["query"] == "target.example" and params["site"] == ""
    assert "当前没有可用的 AI，检索词改用目标主机名本身" in "\n".join(
        m for _, m in logs)


def test_candidate_equal_to_target_site_is_skipped():
    """候选打开后仍是目标域名：不算镜像/替代入口，必须跳过（防反复开官网）。"""
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES[:2]},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "GitHub", "text": "GitHub 官网",
         "url": "https://www.github.com/"},
        {"ok": True, "message": "已点击第 2 条"},
        {"ok": True, "title": "KK GitHub", "text": "GitHub 镜像",
         "url": "https://kkgithub.com/"},
    )
    eng = TaskEngine(web_bridge=bridge, allow_vision=True)
    (ok, summary), logs = _run(eng, Task(name="t", steps=[
        Step("web_search", {"query": "KK GitHub",
                            "target": "https://github.com/"})]))

    assert ok, summary
    joined = "\n".join(m for _, m in logs)
    assert "第 1 条打开的就是原站本身" in joined      # www 变体也算同站
    assert "已选第 2 条" in joined
    assert "https://kkgithub.com/" in joined


def test_web_open_failure_falls_back_only_once():
    """兜底只跑一次：自动检索也失败时如实收尾，不无限自我触发。"""
    bridge = _FakeBridge(
        {"ok": False, "message": _FAIL_DIAG},
        {"ok": False, "message": "❌ 搜索页也打不开"},
    )
    eng = TaskEngine(web_bridge=bridge, allow_vision=True, replanner=None)
    (ok, summary), logs = _run(eng, Task(name="t", steps=[
        Step("web_open", {"url": "https://target.example/page"})]))

    assert ok is False
    assert "失败 1 步" in summary
    assert [s["type"] for s in bridge.steps] == ["web_open", "web_search"]
    assert "自动检索也未找到可用入口" in "\n".join(m for _, m in logs)


def test_ai_search_deprioritizes_promoted_results():
    """推广位标题常带目标站名：无 AI 排序时必须排到最后，先试自然结果。"""
    candidates = [
        {"text": "GitHub 镜像 - 官方推荐", "href": "https://ad.example/",
         "promoted": True},
        {"text": "GitHub 镜像站合集", "href": "https://mirror.example/",
         "promoted": False},
    ]
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": candidates},
        {"ok": True, "message": "已点击第 2 条"},
        {"ok": True, "title": "镜像站", "text": "GitHub 镜像",
         "url": "https://mirror.example/"},
    )
    eng = TaskEngine(web_bridge=bridge, allow_vision=True)
    (ok, summary), logs = _run(eng, Task(name="t", steps=[
        Step("web_search", {"query": "GitHub 镜像站"})]))

    assert ok, summary
    assert bridge.steps[1]["params"]["index"] == "2"
    assert "推广/广告结果排到最后" in "\n".join(m for _, m in logs)


def test_auto_opened_entry_skips_redundant_screen_click():
    """搜索已自动点开入口后，模型额外规划的「按文字点结果」必须跳过。"""
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "镜像 A", "text": "GitHub 镜像",
         "url": "https://mirror-a.example/"},
    )
    eng = TaskEngine(web_bridge=bridge, allow_vision=True, allow_input=True)
    (ok, summary), logs = _run(eng, Task(name="t", steps=[
        Step("web_search", {"query": "GitHub 镜像站"}),
        Step("wait", {"seconds": "0"}),
        Step("screen_click_text", {"text": "GitHub", "timeout_s": "1"}),
    ]))

    assert ok, summary
    assert eng._web_entry_terms, "智能搜索成功后未记录目标词"
    joined = "\n".join(m for _, m in logs)
    assert "跳过重复的屏幕点击" in joined
    # 只走了智能搜索链路，没有真的去屏幕上按文字点击
    assert [s["type"] for s in bridge.steps] == [
        "web_search", "web_result_click", "web_page_digest"]


def test_screen_click_with_unrelated_text_is_not_skipped():
    """与搜索目标无关的屏幕点击必须照常执行，不能借「去重」误跳用户步骤。"""
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "镜像 A", "text": "GitHub 镜像",
         "url": "https://mirror-a.example/"},
    )
    eng = TaskEngine(web_bridge=bridge, allow_vision=True, allow_input=True)
    # 让屏幕观察直接失败，证明该步骤确实被尝试执行（而不是被跳过）
    (ok, _), logs = _run(eng, Task(name="t", steps=[
        Step("web_search", {"query": "GitHub 镜像站"}),
        Step("screen_click_text", {"text": "下载客户端", "timeout_s": "0"}),
    ]))
    joined = "\n".join(m for _, m in logs)
    assert "跳过重复的屏幕点击" not in joined


def test_web_search_open_zero_still_stops_at_results():
    """显式 open=0 保留原义：只停在结果页，不自动挑选打开。"""
    bridge = _FakeBridge({"ok": True, "message": "已打开搜索结果页"})
    eng = TaskEngine(web_bridge=bridge, allow_vision=True)
    (ok, summary), _ = _run(eng, Task(name="t", steps=[
        Step("web_search", {"query": "rust", "open": "0"})]))

    assert ok, summary
    assert [s["type"] for s in bridge.steps] == ["web_search"]


def test_ai_search_still_tries_when_all_results_promoted():
    """全部候选都是推广位时也必须照常尝试，不能一条都不点。"""
    candidates = [
        {"text": "推广 A", "href": "https://ad-a.example/", "promoted": True},
        {"text": "推广 B", "href": "https://ad-b.example/", "promoted": True},
    ]
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": candidates},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "结果", "text": "镜像",
         "url": "https://ad-a.example/"},
    )
    eng = TaskEngine(web_bridge=bridge, allow_vision=True)
    (ok, summary), _ = _run(eng, Task(name="t", steps=[
        Step("web_search", {"query": "镜像站"})]))

    assert ok, summary
    assert bridge.steps[1]["params"]["index"] == "1"


def test_ai_order_is_respected_even_if_result_is_promoted():
    """模型明确给了顺序就按模型来：推广排序只在没有 AI 排序时兜底。"""
    candidates = [
        {"text": "推广 A", "href": "https://ad-a.example/", "promoted": True},
        {"text": "自然 B", "href": "https://mirror-b.example/", "promoted": False},
    ]
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": candidates},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "结果", "text": "镜像",
         "url": "https://ad-a.example/"},
    )
    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     candidate_picker=lambda t, c, cancel_check=None: [1])
    (ok, summary), logs = _run(eng, Task(name="t", steps=[
        Step("web_search", {"query": "镜像站"})]))

    assert ok, summary
    assert bridge.steps[1]["params"]["index"] == "1"
    assert "推广/广告结果排到最后" not in "\n".join(m for _, m in logs)


def test_redundant_screen_click_case_insensitive_and_type_bounded():
    """去重判定：大小写不敏感；只针对无坐标的文字点击，坐标点击/CSS 点击不跳。"""
    eng = TaskEngine()
    eng._web_entry_terms = ["GitHub"]
    assert eng._redundant_screen_click(
        Step("screen_click_text", {"text": "GITHUB"})) == "GitHub"
    assert eng._redundant_screen_click(
        Step("input_mouse_click", {"x": "1", "y": "2"})) == ""
    assert eng._redundant_screen_click(
        Step("web_click", {"selector": "#github"})) == ""
    assert eng._redundant_screen_click(
        Step("screen_click_text", {"text": ""})) == ""


def test_click_dedup_is_reset_between_tasks(monkeypatch):
    """上一个任务的搜索目标词不得影响下一个任务：每任务开始都要清零。"""
    monkeypatch.setattr(screen_model, "observe",
                        lambda force=False: _model([]))
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "镜像 A", "text": "GitHub 镜像",
         "url": "https://mirror-a.example/"},
    )
    eng = TaskEngine(web_bridge=bridge, allow_vision=True, allow_input=True)
    _run(eng, Task(name="t1", steps=[
        Step("web_search", {"query": "GitHub 镜像站"})]))
    assert eng._web_entry_terms

    (_, _), logs2 = _run(eng, Task(name="t2", steps=[
        Step("screen_click_text", {"text": "GitHub", "timeout_s": "0"})]))
    assert "跳过重复的屏幕点击" not in "\n".join(m for _, m in logs2)


def test_ai_participation_is_logged_with_token_usage():
    """AI 真的参与挑选时，日志必须显示调用次数与 token 用量（可验证）。"""

    class _Picker:
        last_error = ""
        last_call_note = ("外部 AI 已参与候选挑选：本次 312 tokens，"
                          "累计 312 tokens / 1 次调用")

        def pick(self, target, candidates, cancel_check=None):
            return [1]

    picker = _Picker()
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES},
        {"ok": True, "message": "已点击第 1 条"},
        {"ok": True, "title": "镜像 A", "text": "镜像",
         "url": "https://mirror-a.example/"},
    )
    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     candidate_picker=picker.pick)
    (ok, summary), logs = _run(eng, Task(name="t", steps=[
        Step("web_search", {"query": "镜像站"})]))

    assert ok, summary
    assert "312 tokens" in "\n".join(m for _, m in logs)


def test_ai_configured_but_failing_fails_instead_of_rule_fallback():
    """配了 AI 却调用失败：必须如实报错，不能偷偷用规则冒充智能筛选。"""

    class _Picker:
        last_error = "模型名「deepseek-flash」不存在或不可用（HTTP 400）"

        def pick(self, target, candidates, cancel_check=None):
            return None

    picker = _Picker()
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": _MIRROR_CANDIDATES})
    eng = TaskEngine(web_bridge=bridge, allow_vision=True,
                     candidate_picker=picker.pick)
    (ok, summary), logs = _run(eng, Task(name="t", steps=[
        Step("web_search", {"query": "镜像站"})]))

    assert ok is False
    joined = "\n".join(m for _, m in logs)
    assert "外部 AI 未能参与候选判断" in joined
    assert "deepseek-flash" in joined
    # 一条候选都没去点：没有用规则猜
    assert [s["type"] for s in bridge.steps] == ["web_search"]


def test_failed_search_does_not_enable_click_dedup():
    """搜索失败（没有候选）时不得记录目标词，避免误跳后续点击步骤。"""
    bridge = _FakeBridge(
        {"ok": True, "message": "已搜索", "candidates": []})
    eng = TaskEngine(web_bridge=bridge, allow_vision=True, allow_input=True)
    (ok, _), logs = _run(eng, Task(name="t", steps=[
        Step("web_search", {"query": "GitHub 镜像站"}),
        Step("screen_click_text", {"text": "GitHub", "timeout_s": "0"}),
    ]))

    assert ok is False
    assert eng._web_entry_terms == []
    assert "跳过重复的屏幕点击" not in "\n".join(m for _, m in logs)

