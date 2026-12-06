# -*- coding: utf-8 -*-
"""人工介入等待机制测试（user_interaction 步骤 + 验证码实时扫描）。

覆盖：
- STEP_SCHEMAS 白名单含 user_interaction；
- 无交互桥（开放 API）时明确报错；
- 手动确认 done 后任务继续后续步骤；cancel/超时中止任务；
- 超时后用户选择继续完成的路径记录 timed_out；
- check_text 屏幕自动检测完成（close_user_action("auto_done")）；
- 执行中实时验证码扫描触发暂停（source=captcha_detect）；
- plan_prompt 教学提示含 user_interaction；
- 开放 API 对 user_interaction 步骤返回 409。
"""
from __future__ import annotations

import queue
import types

import pytest

from dandanzhushou.core import STEP_SCHEMAS, Step, Task


@pytest.fixture(autouse=True)
def _dispose_widgets():
    """用例结束后销毁残留对话框，避免它们的倒计时定时器在后续用例的
    Qt 事件循环里触发（曾导致整个 pytest 进程崩溃）。"""
    yield
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        return
    for w in list(app.topLevelWidgets()):
        w.close()
        w.deleteLater()
    app.processEvents()


class _FakeInteraction:
    """替身交互桥：begin_user_action 返回可预填/留空的结果队列。"""

    def __init__(self, result=None, autofill: bool = True) -> None:
        self.result = result
        self.autofill = autofill
        self.payloads: list[dict] = []
        self.closed: list[str] = []
        self.q: queue.Queue | None = None

    def begin_user_action(self, payload: dict) -> queue.Queue:
        self.payloads.append(payload)
        q: queue.Queue = queue.Queue(maxsize=16)
        self.q = q
        if self.autofill and self.result is not None:
            q.put(dict(self.result))
        return q

    def close_user_action(self, reason: str) -> None:
        self.closed.append(reason)


def _fake_screen(monkeypatch, find_lines=None):
    """让引擎内的 screen_vision 观察全部可用，并可选替换 find_lines。"""
    import dandanzhushou.core.automation.screen_vision as sv
    monkeypatch.setattr(sv, "is_available", lambda: True)
    info = types.SimpleNamespace(lines=[])
    monkeypatch.setattr(sv, "recognize", lambda force=True: info)
    if find_lines is not None:
        monkeypatch.setattr(sv, "find_lines", find_lines)
    else:
        monkeypatch.setattr(sv, "find_lines", lambda _i, _t, _c: [])
    return info


def _run(engine, task):
    """同步执行任务并返回 (success, summary, logs)。"""
    out: dict = {"ok": None, "summary": "", "logs": []}

    def _done(ok: bool, summary: str) -> None:
        out["ok"] = ok
        out["summary"] = summary

    def _log(_level: str, message: str) -> None:
        out["logs"].append(message)

    engine.task_finished.connect(_done)
    engine.log_message.connect(_log)
    engine.run_task(task)
    return out.get("ok"), out.get("summary", ""), out["logs"]


def _make_engine(interaction=None, allow_vision: bool = False, **kw):
    from dandanzhushou.core.engine import TaskEngine
    return TaskEngine(interaction_bridge=interaction,
                      allow_vision=allow_vision, **kw)


# ---------------------------------------------------------------------------
def test_schema_has_user_interaction():
    schema = STEP_SCHEMAS["user_interaction"]
    assert schema["category"] == "通用"
    keys = [p.key for p in schema["params"]]
    assert "prompt" in keys and "timeout_s" in keys and "check_text" in keys


def test_engine_requires_interaction_bridge():
    """无交互桥（开放 API 通道）时必须明确报错，不得静默等待。"""
    eng = _make_engine(interaction=None)
    ok, _summary, logs = _run(eng, Task(name="t", steps=[
        Step("user_interaction", {"prompt": "请完成验证码", "timeout_s": "1"}),
    ]))
    assert ok is False
    assert any("开放 API" in m or "无法弹出" in m for m in logs)


def test_done_continues_next_step():
    fake = _FakeInteraction({"status": "done", "timed_out": False,
                             "waited_s": 1.0, "auto": False})
    eng = _make_engine(interaction=fake)
    ok, _summary, logs = _run(eng, Task(name="t", steps=[
        Step("user_interaction", {"prompt": "请完成验证码", "timeout_s": "5"}),
        Step("wait", {"seconds": "0"}),
    ]))
    assert ok is True
    assert any("人工操作已结束" in m and "你已确认操作完成" in m for m in logs)
    assert fake.payloads[0]["source"] == "step"


def test_cancel_aborts_task():
    fake = _FakeInteraction({"status": "cancel", "timed_out": False,
                             "waited_s": 2.0, "auto": False})
    eng = _make_engine(interaction=fake)
    ok, _summary, logs = _run(eng, Task(name="t", steps=[
        Step("user_interaction", {"prompt": "请完成验证码", "timeout_s": "5"}),
        Step("wait", {"seconds": "0"}),
    ]))
    assert ok is False
    assert any("你已取消任务" in m for m in logs)


def test_timeout_aborts_task():
    fake = _FakeInteraction({"status": "timeout", "timed_out": True,
                             "waited_s": 5.0, "auto": False})
    eng = _make_engine(interaction=fake)
    ok, _summary, logs = _run(eng, Task(name="t", steps=[
        Step("user_interaction", {"prompt": "请完成验证码", "timeout_s": "5"}),
    ]))
    assert ok is False
    assert any("超时" in m for m in logs)


# ---------------------------------------------------------------------------
# 结果优先于 stop（本轮回归修复：完成与停止同帧竞态）
# ---------------------------------------------------------------------------
def test_wait_user_action_result_wins_over_stop():
    """用户点「完成」与点「停止」几乎同帧发生时，队列里已有真实操作
    结果——必须尊重它继续任务，而不是误报「任务已被用户中止」。"""
    fake = _FakeInteraction({"status": "done", "timed_out": False,
                             "waited_s": 1.0, "auto": False})
    eng = _make_engine(interaction=fake)
    eng._stop.set()  # 模拟同帧已按下停止
    result = eng._wait_user_action({"prompt": "请完成验证码",
                                    "timeout_s": "5"})
    assert result is not None
    assert "task_stopped" not in fake.closed  # 不得关闭并误判中止


def test_wait_user_action_stop_without_result_aborts():
    """stop 且队列里没有任何结果：照旧判中止并关闭对话框。"""
    fake = _FakeInteraction(result=None, autofill=False)
    eng = _make_engine(interaction=fake)
    eng._stop.set()
    with pytest.raises(RuntimeError, match="中止"):
        eng._wait_user_action({"prompt": "x", "timeout_s": "1"})
    assert fake.closed == ["task_stopped"]


def test_timed_out_then_done_records_flag():
    """对话框超时后用户选择继续/重试并最终完成：任务成功且标记 timed_out。"""
    fake = _FakeInteraction({"status": "done", "timed_out": True,
                             "waited_s": 130.0, "auto": False})
    eng = _make_engine(interaction=fake)
    ok, _summary, logs = _run(eng, Task(name="t", steps=[
        Step("user_interaction", {"prompt": "请完成验证码", "timeout_s": "5"}),
    ]))
    assert ok is True
    assert any("等待曾超时" in m for m in logs)


# ---------------------------------------------------------------------------
# shown 心跳：对话框已弹出即解除兜底 deadline（2026-10-22 GUI 实测 bug）
# ---------------------------------------------------------------------------
def test_deadline_without_any_message_aborts():
    """对话框从未给出任何信号（弹窗链路故障）：timeout+5s 兜底抛错。"""
    fake = _FakeInteraction(result=None, autofill=False)
    eng = _make_engine(interaction=fake)
    with pytest.raises(RuntimeError, match="超时"):
        eng._wait_user_action({"prompt": "x", "timeout_s": "1"})
    assert fake.closed == ["timeout"]


def test_shown_heartbeat_survives_past_deadline():
    """收到 shown 心跳后，用户在超时态慢慢选择（超过 timeout+5s）不再被
    工作线程按绝对时点误杀——对话框活着，等待时长由用户掌控。"""
    import threading
    import time as _time

    fake = _FakeInteraction(result=None, autofill=False)
    eng = _make_engine(interaction=fake)

    def _feeder() -> None:
        for _ in range(200):  # 等工作线程 begin_user_action 建好队列
            if fake.q is not None:
                break
            _time.sleep(0.05)
        assert fake.q is not None
        fake.q.put({"status": "shown"})
        _time.sleep(6.5)  # 越过旧兜底 deadline（timeout_s=1 → 6s）
        fake.q.put({"status": "done", "timed_out": True,
                    "waited_s": 7.0, "auto": False})

    threading.Thread(target=_feeder, daemon=True).start()
    msg = eng._wait_user_action({"prompt": "x", "timeout_s": "1"})
    assert "你已确认操作完成" in msg
    assert "等待曾超时" in msg
    assert "timeout" not in fake.closed  # 不得对活跃对话框收尸


def test_check_text_auto_detection_closes_dialog(monkeypatch):
    """check_text 在屏幕上出现时自动继续：close_user_action("auto_done")。"""
    fake = _FakeInteraction(result=None, autofill=False)
    _fake_screen(monkeypatch,
                 find_lines=lambda _i, t, _c: [object()] if t == "继续" else [])
    eng = _make_engine(interaction=fake, allow_vision=True)
    ok, _summary, logs = _run(eng, Task(name="t", steps=[
        Step("user_interaction", {"prompt": "请完成验证码",
                                  "check_text": "继续", "timeout_s": "30"}),
    ]))
    assert ok is True
    assert any("屏幕自动确认" in m for m in logs)
    assert fake.closed == ["auto_done"]


def test_captcha_scan_intervenes_before_step(monkeypatch):
    """执行中实时扫描命中验证码：暂停等待（source=captcha_detect）后继续。"""
    fake = _FakeInteraction({"status": "done", "timed_out": False,
                             "waited_s": 3.0, "auto": False})
    _fake_screen(monkeypatch,
                 find_lines=lambda _i, t, _c: [object()] if t == "验证码" else [])
    eng = _make_engine(interaction=fake, allow_vision=True)
    ok, _summary, logs = _run(eng, Task(name="t", steps=[
        Step("wait", {"seconds": "0"}),
    ]))
    assert ok is True
    assert fake.payloads and fake.payloads[0]["source"] == "captcha_detect"
    assert "验证码" in fake.payloads[0]["prompt"]
    # 证明暂停等待发生过并成功恢复执行
    assert any("人工操作已结束" in m for m in logs)


def test_captcha_scan_cancel_aborts(monkeypatch):
    """验证码等待中用户取消：任务中止。"""
    fake = _FakeInteraction({"status": "cancel", "timed_out": False,
                             "waited_s": 1.0, "auto": False})
    _fake_screen(monkeypatch,
                 find_lines=lambda _i, t, _c: [object()] if t == "验证码" else [])
    eng = _make_engine(interaction=fake, allow_vision=True)
    ok, _summary, logs = _run(eng, Task(name="t", steps=[
        Step("wait", {"seconds": "0"}),
    ]))
    assert ok is False
    assert any("你已取消任务" in m for m in logs)


def test_captcha_scan_skipped_without_vision():
    """未授权屏幕识别时不触发验证码扫描（不产生 OCR 开销）。"""
    fake = _FakeInteraction({"status": "done", "timed_out": False,
                             "waited_s": 0.0, "auto": False})
    eng = _make_engine(interaction=fake, allow_vision=False)
    ok, _summary, _logs = _run(eng, Task(name="t", steps=[
        Step("wait", {"seconds": "0"}),
    ]))
    assert ok is True
    assert fake.payloads == []


def test_plan_prompt_teaches_user_interaction():
    from dandanzhushou.ai import plan_prompt
    text = plan_prompt.build_plan_prompt("网站需要输入验证码")
    assert "user_interaction" in text
    assert "check_text" in text
    assert "不要尝试绕过" in plan_prompt.system_prompt()


# ---------------------------------------------------------------------------
# 等待对话框（GUI 冒烟：非模态弹出，结果走 close_from_worker / finished）
# ---------------------------------------------------------------------------
def test_dialog_is_non_modal():
    # 回归（2026-09-27 真机 bug）：exec() 默认应用级模态，网页登录窗口被
    # 整体禁用、点任务栏只弹回本框；对话框必须显式非模态
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from dandanzhushou.ui.user_interaction_dialog import UserInteractionDialog
    dlg = UserInteractionDialog({"prompt": "请在网页窗口中登录",
                                 "timeout_s": "120"})
    assert dlg.windowModality() == Qt.WindowModality.NonModal
    # WA_QuitOnClose 由主窗口弹出时再显式关掉，这里只验证属性默认可设置
    dlg.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
    assert not dlg.testAttribute(Qt.WidgetAttribute.WA_QuitOnClose)


def test_dialog_finished_emits_result_on_done():
    # show() 弹出后主窗口靠 finished 信号把结果回传工作线程队列
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from dandanzhushou.ui.user_interaction_dialog import UserInteractionDialog
    got = {}
    dlg = UserInteractionDialog({"prompt": "请完成登录", "timeout_s": "120"})
    dlg.finished.connect(lambda code: got.update(result=dlg.result_dict()))
    dlg._confirm_done()
    assert got["result"]["status"] == "done"


def test_dialog_close_from_worker_auto():
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from dandanzhushou.ui.user_interaction_dialog import UserInteractionDialog
    dlg = UserInteractionDialog({"prompt": "请完成验证码", "timeout_s": "120"})
    dlg.close_from_worker("auto_done")
    result = dlg.result_dict()
    assert result["status"] == "done"
    assert result["auto"] is True
    assert result["waited_s"] >= 0


def test_dialog_close_from_worker_stopped():
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from dandanzhushou.ui.user_interaction_dialog import UserInteractionDialog
    dlg = UserInteractionDialog({"prompt": "请完成验证码", "timeout_s": "120"})
    dlg.close_from_worker("task_stopped")
    assert dlg.result_dict()["status"] == "cancel"


def test_dialog_timeout_then_continue_records_flag():
    """超时 -> 用户点「继续等待」重置倒计时 -> 最终确认完成：timed_out 保留。"""
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from dandanzhushou.ui.user_interaction_dialog import UserInteractionDialog
    dlg = UserInteractionDialog({"prompt": "请完成验证码", "timeout_s": "120"})
    dlg._enter_timeout()
    assert dlg._timed_out is True and dlg._timeout_shown is True
    dlg._reset_wait(False)
    assert dlg._timed_out is True        # 超时标记保留到最终结果
    assert dlg._timeout_shown is False   # 回到等待态重新倒计时
    assert dlg._timeout_btns == []
    dlg._confirm_done()
    result = dlg.result_dict()
    assert result["status"] == "done"
    assert result["timed_out"] is True
