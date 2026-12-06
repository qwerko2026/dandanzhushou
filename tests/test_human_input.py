# -*- coding: utf-8 -*-
"""拟人输入层测试：全部替身化，不真实移动鼠标（非 Windows 也可跑）。"""
from __future__ import annotations

import math

import pytest

from dandanzhushou.core.automation import human_input, input_ops


@pytest.fixture
def stubbed(monkeypatch):
    """替换全部系统副作用，记录发送事件与睡眠时长。"""
    sends: list[int] = []
    sleeps: list[float] = []
    cursor = {"x": 0, "y": 0}
    failsafe = {"calls": 0, "raise": False}

    monkeypatch.setattr(input_ops, "_require_windows", lambda: None)

    def fake_cursor():
        return cursor["x"], cursor["y"]

    def fake_send(inputs):
        sends.append(len(inputs))
        # 模拟真实移动：从绝对事件无法反算坐标，这里由 human 层不再读光标，
        # 仅保证事件被计数；轨迹正确性由 plan_path 纯函数测试覆盖
        return len(inputs)

    def fake_sleep(seconds=0.05):
        sleeps.append(seconds)

    def fake_failsafe():
        failsafe["calls"] += 1
        if failsafe["raise"]:
            raise RuntimeError("failsafe")

    monkeypatch.setattr(input_ops, "_get_cursor", fake_cursor)
    monkeypatch.setattr(input_ops, "_send_inputs", fake_send)
    monkeypatch.setattr(input_ops, "_sleep", fake_sleep)
    monkeypatch.setattr(input_ops, "_failsafe_check", fake_failsafe)
    return {"sends": sends, "sleeps": sleeps,
            "cursor": cursor, "failsafe": failsafe}


# ---------------------------------------------------------------------------
# 轨迹数学
# ---------------------------------------------------------------------------
def _cfg(**kw):
    base = {"seed": 7, "overshoot": True}
    base.update(kw)
    return human_input.HumanBehaviorConfig(**base)


def test_path_starts_and_ends_exactly():
    cfg = _cfg()
    path = human_input.plan_path((10, 20), (410, 320), cfg)
    assert path[0] == pytest.approx((10, 20), abs=0.01)
    assert path[-1] == (410.0, 320.0)          # 末帧无抖动、精确命中
    assert len(path) > 5


def test_path_is_continuous():
    path = human_input.plan_path((0, 0), (600, 400), _cfg())
    for (x1, y1), (x2, y2) in zip(path, path[1:]):
        # 相邻帧跨度受 step_ms 限制，不应出现瞬移
        assert math.hypot(x2 - x1, y2 - y1) < 60


def test_long_move_overshoots_then_returns():
    cfg = _cfg(overshoot=True)
    path = human_input.plan_path((0, 0), (800, 0), cfg)
    # 过冲段：轨迹中存在越过目标 x 的点
    assert max(x for x, _ in path) > 800 + 4
    # 但最终仍精确回到目标
    assert path[-1] == (800.0, 0.0)


def test_short_move_no_overshoot():
    cfg = _cfg(overshoot=True)
    path = human_input.plan_path((0, 0), (40, 0), cfg)
    assert max(x for x, _ in path) <= 40 + 3
    assert path[-1] == (40.0, 0.0)


def test_overshoot_disabled():
    cfg = _cfg(overshoot=False)
    path = human_input.plan_path((0, 0), (900, 500), cfg)
    # 单段贝塞尔不会越过终点包围盒太多（控制点只影响弧度，端点精确）
    assert path[-1] == (900.0, 500.0)


def test_seeded_path_reproducible():
    a = human_input.plan_path((0, 0), (500, 300), _cfg(seed=123))
    b = human_input.plan_path((0, 0), (500, 300), _cfg(seed=123))
    assert a == b


# ---------------------------------------------------------------------------
# 执行层
# ---------------------------------------------------------------------------
def test_human_move_emits_one_event_per_frame(stubbed):
    path = human_input.plan_path(
        (0, 0), (300, 200), _cfg(seed=1))
    human_input.human_move_to(300, 200, _cfg(seed=1))
    # 每个轨迹帧恰好发送一个移动事件
    assert len(stubbed["sends"]) == len(path)
    assert all(n == 1 for n in stubbed["sends"])
    assert stubbed["failsafe"]["calls"] >= 1


def test_human_move_failsafe_aborts(stubbed):
    stubbed["failsafe"]["raise"] = True
    with pytest.raises(RuntimeError, match="failsafe"):
        human_input.human_move_to(100, 100, _cfg())


def test_human_click_down_up_pairs(stubbed):
    human_input.human_click(None, None, "left", 2, _cfg(seed=2))
    # 两次点击 = 2 个按下 + 2 个抬起；无坐标时没有移动事件
    assert len(stubbed["sends"]) == 4
    assert stubbed["sleeps"]                  # 悬停/保持/双击间隔都产生停顿


def test_human_click_bad_button(stubbed):
    with pytest.raises(ValueError):
        human_input.human_click(0, 0, "x1", 1, _cfg())


def test_human_click_with_coordinates_moves_first(stubbed):
    path = human_input.plan_path((0, 0), (200, 100), _cfg(seed=3))
    human_input.human_click(200, 100, "left", 1, _cfg(seed=3))
    # 事件总数 = 轨迹移动帧 + 按下 + 抬起
    assert len(stubbed["sends"]) == len(path) + 2


def test_human_type_counts_events(stubbed):
    human_input.human_type_text("ab", _cfg(seed=4))
    # 每个普通字符 down+up 两个事件
    assert len(stubbed["sends"]) == 4
    assert len(stubbed["sleeps"]) >= 2        # 字符节奏停顿


def test_human_type_cjk_and_enter(stubbed):
    human_input.human_type_text("你好\n", _cfg(seed=5))
    # 2 个中文字符（各 2 事件）+ 回车 _tap_vk（down+up 两事件）
    assert len(stubbed["sends"]) == 6


def test_human_type_empty_rejected(stubbed):
    with pytest.raises(ValueError):
        human_input.human_type_text("", _cfg())


def test_configure_updates_global():
    old = human_input.get_config()
    try:
        human_input.configure(enabled=False, step_ms=20)
        assert human_input.get_config().enabled is False
        assert human_input.get_config().step_ms == 20
    finally:
        human_input.configure(old)
