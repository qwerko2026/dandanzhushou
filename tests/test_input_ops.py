# -*- coding: utf-8 -*-
"""系统级键鼠模块测试。

所有用例都把底层 SendInput / 鼠标位置 / 屏幕尺寸替换为内存替身，
绝不向真实操作系统发送输入事件。
"""
import pytest

from dandanzhushou.core import CATEGORY_ORDER, STEP_SCHEMAS, Step, Task
from dandanzhushou.core.automation import input_ops
from dandanzhushou.core.engine import TaskEngine

INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_SHIFT = 0x10


@pytest.fixture
def isolated_input(monkeypatch):
    sent: list = []
    monkeypatch.setattr(input_ops, "_metrics", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(input_ops, "_get_cursor", lambda: (100, 100))
    monkeypatch.setattr(input_ops, "_send_inputs", lambda items: sent.extend(items) or len(items))
    monkeypatch.setattr(input_ops, "_sleep", lambda s=0.05: None)
    return sent


def test_schema_registers_input_steps():
    new_types = ["input_mouse_move", "input_mouse_click", "input_mouse_drag",
                 "input_mouse_scroll", "input_type", "input_key",
                 "input_hotkey", "input_screen_capture"]
    for t in new_types:
        assert t in STEP_SCHEMAS
        assert STEP_SCHEMAS[t]["category"] == "键鼠"
    assert "键鼠" in CATEGORY_ORDER


def test_normalize_maps_virtual_desktop():
    import dandanzhushou.core.automation.input_ops as m
    original = m._metrics
    m._metrics = lambda: (0, 0, 1920, 1080)
    try:
        nx, ny = m._normalize(960, 540)
        assert 32700 < nx < 32900 and 32700 < ny < 32900
        assert m._normalize(0, 0) == (0, 0)
        assert m._normalize(1919, 1079) == (65535, 65535)
    finally:
        m._metrics = original


def test_move_to_uses_absolute_virtualdesk(isolated_input):
    msg = input_ops.move_to(960, 540)
    assert "960" in msg and "540" in msg
    assert len(isolated_input) == 1
    mi = isolated_input[0].u.mi
    assert mi.dwFlags & input_ops.MOUSEEVENTF_ABSOLUTE
    assert mi.dwFlags & input_ops.MOUSEEVENTF_VIRTUALDESK
    assert mi.dwFlags & input_ops.MOUSEEVENTF_MOVE


def test_failsafe_aborts_at_top_left_corner(isolated_input, monkeypatch):
    monkeypatch.setattr(input_ops, "_get_cursor", lambda: (2, 2))
    with pytest.raises(RuntimeError, match="故障保险"):
        input_ops.move_to(500, 500)
    assert isolated_input == []  # 一个事件都不允许发出


def test_failsafe_can_be_observed_before_type(isolated_input, monkeypatch):
    monkeypatch.setattr(input_ops, "_get_cursor", lambda: (0, 0))
    with pytest.raises(RuntimeError):
        input_ops.type_text("hello")


def test_mouse_click_without_coords(isolated_input):
    input_ops.mouse_click(None, None, "left", 1)
    flags = [i.u.mi.dwFlags for i in isolated_input]
    assert input_ops.MOUSEEVENTF_LEFTDOWN in flags
    assert input_ops.MOUSEEVENTF_LEFTUP in flags


def test_mouse_click_rejects_bad_button(isolated_input):
    with pytest.raises(ValueError):
        input_ops.mouse_click(1, 1, button="x1")


def test_type_text_unicode_events(isolated_input):
    input_ops.type_text("A中")
    # 每个字符一组 down(UNICODE)/up(UNICODE|KEYUP)
    chars = [(i.u.ki.wScan, i.u.ki.dwFlags) for i in isolated_input]
    assert (ord("A"), KEYEVENTF_UNICODE) in chars
    assert (ord("A"), KEYEVENTF_UNICODE | KEYEVENTF_KEYUP) in chars
    assert (ord("中"), KEYEVENTF_UNICODE) in chars


def test_parse_hotkey():
    mods, main = input_ops.parse_hotkey("ctrl+c")
    assert mods == [VK_CONTROL] and main == ord("C")
    mods, main = input_ops.parse_hotkey("alt+shift+s")
    assert mods == [VK_MENU, VK_SHIFT] and main == ord("S")
    with pytest.raises(ValueError):
        input_ops.parse_hotkey("foo+bar")
    with pytest.raises(ValueError):
        input_ops.parse_hotkey("")


def test_hotkey_event_order(isolated_input):
    input_ops.hotkey("ctrl+c")
    events = [(i.u.ki.wVk, i.u.ki.dwFlags) for i in isolated_input]
    assert events[0] == (VK_CONTROL, 0)          # ctrl 按下
    assert (ord("C"), 0) in events               # c 按下
    assert (ord("C"), KEYEVENTF_KEYUP) in events  # c 抬起
    assert events[-1] == (VK_CONTROL, KEYEVENTF_KEYUP)  # ctrl 最后抬起


def test_press_named_key(isolated_input):
    input_ops.press_key("enter")
    events = [(i.u.ki.wVk, i.u.ki.dwFlags) for i in isolated_input]
    assert (0x0D, 0) in events and (0x0D, KEYEVENTF_KEYUP) in events


def test_engine_gate_blocks_when_disabled():
    engine = TaskEngine(allow_input=False)
    step = Step("input_key", {"key": "enter"})
    with pytest.raises(RuntimeError, match="键鼠控制未启用"):
        engine._exec_input(step.type, step.params)


def test_engine_gate_dispatches_when_enabled(monkeypatch):
    captured = {}

    def _fake_press(key):
        captured["k"] = key
        return "ok"

    monkeypatch.setattr(input_ops, "press_key", _fake_press)
    engine = TaskEngine(allow_input=True)
    msg = engine._exec_input("input_key", {"key": "f5"})
    assert captured["k"] == "f5" and msg == "ok"


def test_engine_dispatch_unknown_input_step(monkeypatch):
    engine = TaskEngine(allow_input=True)
    with pytest.raises(ValueError):
        engine._exec_input("input_does_not_exist", {})


def test_task_with_input_steps_runs_through_engine(isolated_input):
    task = Task(name="键鼠任务", steps=[
        Step("input_hotkey", {"keys": "ctrl+c"}),
        Step("input_type", {"text": "hi"}),
    ])
    engine = TaskEngine(allow_input=True)
    engine.run_task(task)
    # 真实事件已被替身记录，证明步骤链跑通
    assert any(i.type == INPUT_KEYBOARD for i in isolated_input)


# ---------------------------------------------------------------------------
# 异常路径安全（本轮回归修复）
# ---------------------------------------------------------------------------
def test_type_text_astral_chars_use_surrogate_pairs(isolated_input):
    """emoji（ord>0xFFFF）必须拆成 UTF-16 高低代理对：直接塞 ord 会因
    WORD 溢出抛 TypeError，文本输入整个失败。"""
    input_ops.type_text("\U0001F600")  # 😀 U+1F600
    scans = [i.u.ki.wScan for i in isolated_input]
    # down/up 成对出现，且是合法代理对（0xD83D, 0xDE00），无溢出异常
    assert scans == [0xD83D, 0xD83D, 0xDE00, 0xDE00]


def test_mouse_drag_releases_button_on_failure(isolated_input, monkeypatch):
    """拖拽中途触发故障保险：异常路径仍必须发送 BUTTON_UP，
    否则系统级左键卡在按下状态，用户桌面变成拖选地狱。"""
    state = {"failsafe": 0}

    def _failsafe():
        state["failsafe"] += 1
        # 按下前有 2 次检查（move_to 内 + 显式），第 3 次在按下后的移动循环中
        if state["failsafe"] > 2:
            raise RuntimeError("🛑 故障保险触发")

    monkeypatch.setattr(input_ops, "_failsafe_check", _failsafe)
    with pytest.raises(RuntimeError, match="故障保险"):
        input_ops.mouse_drag(100, 100, 200, 200, duration_ms=60)
    downs = [i for i in isolated_input
             if i.u.mi.dwFlags & input_ops.MOUSEEVENTF_LEFTDOWN]
    ups = [i for i in isolated_input
           if i.u.mi.dwFlags & input_ops.MOUSEEVENTF_LEFTUP]
    assert len(downs) == 1 and len(ups) == 1  # 异常路径仍成对松开


def test_hotkey_releases_modifiers_on_failure(isolated_input, monkeypatch):
    """主键发送失败（SendInput 拒绝）时，已按下的 ctrl 必须被释放，
    否则 ctrl 卡在系统层按下状态劫持用户所有后续操作。"""
    import ctypes

    def _send(items):
        isolated_input.extend(items)
        if any(i.type == INPUT_KEYBOARD and i.u.ki.wVk == ord("C")
               and not (i.u.ki.dwFlags & KEYEVENTF_KEYUP) for i in items):
            raise ctypes.WinError()  # 主键按下这一包失败
        return len(items)

    monkeypatch.setattr(input_ops, "_send_inputs", _send)
    with pytest.raises(OSError):
        input_ops.hotkey("ctrl+c")
    events = [(i.u.ki.wVk, i.u.ki.dwFlags) for i in isolated_input]
    assert events[0] == (VK_CONTROL, 0)                  # ctrl 先按下
    assert (VK_CONTROL, KEYEVENTF_KEYUP) in events       # 失败后仍被释放
