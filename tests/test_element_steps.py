# -*- coding: utf-8 -*-
"""元素级步骤（融合观察 -> 定位 -> 点击/等待）引擎测试：全程替身。"""
from __future__ import annotations

import pytest

from dandanzhushou.core import Step
from dandanzhushou.core.automation import human_input, input_ops, screen_model
from dandanzhushou.core.engine import InteractionBridge, TaskEngine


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


@pytest.fixture
def engine(monkeypatch):
    """双授权引擎，观察/点击全部替身化。"""
    monkeypatch.setattr(input_ops, "_require_windows", lambda: None)
    clicks = []
    monkeypatch.setattr(
        human_input, "human_click",
        lambda *a, **k: clicks.append(("human", a, k)) or "拟人点击完成")
    monkeypatch.setattr(
        input_ops, "mouse_click",
        lambda *a, **k: clicks.append(("raw", a, k)) or "点击完成")
    eng = TaskEngine(allow_input=True, allow_vision=True, allow_human=True)
    eng._observe_calls = 0
    return eng, clicks


def _patch_observe(monkeypatch, models):
    """models 可为单个模型或顺序返回的列表。"""
    seq = list(models) if isinstance(models, list) else [models]

    def fake_observe(force=False):
        return seq.pop(0) if len(seq) > 1 else seq[0]

    monkeypatch.setattr(screen_model, "observe", fake_observe)


def test_wait_element_hit(engine, monkeypatch):
    eng, _ = engine
    _patch_observe(monkeypatch, _model([_el(1, "button", "登录", 100, 100, 80, 36)]))
    msg = eng._execute(Step("screen_wait_element",
                            {"text": "登录", "timeout_s": "2"}))
    assert "界面元素已出现" in msg and "（140, 118）" in msg


def test_wait_element_timeout(engine, monkeypatch):
    eng, _ = engine
    _patch_observe(monkeypatch, _model([]))
    with pytest.raises(RuntimeError, match="等待超时"):
        eng._execute(Step("screen_wait_element",
                          {"text": "不存在", "timeout_s": "0"}))


def test_wait_element_requires_param(engine):
    eng, _ = engine
    with pytest.raises(ValueError):
        eng._execute(Step("screen_wait_element", {"timeout_s": "1"}))


def test_click_element_human(engine, monkeypatch):
    eng, clicks = engine
    # 动作前模型有按钮；动作后模型按钮消失（界面已变化）
    before = _model([_el(1, "button", "确定", 300, 400, 90, 36)])
    after = _model([], title="下一窗口")
    _patch_observe(monkeypatch, [before, after])
    msg = eng._execute(Step("screen_click_element",
                            {"text": "确定", "timeout_s": "2"}))
    assert clicks[0][0] == "human"
    assert clicks[0][1][0] == 345 and clicks[0][1][1] == 418  # 元素中心
    assert "界面已变化" in msg


def test_click_element_not_found(engine, monkeypatch):
    eng, _ = engine
    _patch_observe(monkeypatch, _model([]))
    with pytest.raises(RuntimeError, match="找不到元素"):
        eng._execute(Step("screen_click_element",
                          {"text": "确定", "timeout_s": "0"}))


def test_click_disabled_element(engine, monkeypatch):
    eng, _ = engine
    _patch_observe(monkeypatch, _model(
        [_el(1, "button", "灰色", 1, 1, 60, 30, clickable=False, enabled=False)]))
    with pytest.raises(RuntimeError, match="不可点击"):
        eng._execute(Step("screen_click_element", {"text": "灰色"}))


def test_click_region_without_bridge_rejected(engine, monkeypatch):
    eng, _ = engine
    region = _el(1, "region", "", 500, 500, 60, 40,
                 needs_confirm=True, confidence=0.5)
    _patch_observe(monkeypatch, _model([region]))
    with pytest.raises(RuntimeError, match="无法向用户请求确认"):
        eng._execute(Step("screen_click_element",
                          {"text": "", "type": "无文字区域"}))


def test_click_region_user_approves(engine, monkeypatch):
    eng, clicks = engine

    class FakeBridge:
        def ask_confirm(self, prompt):
            return True

    eng.interaction = FakeBridge()
    region = _el(1, "region", "", 500, 500, 60, 40,
                 needs_confirm=True, confidence=0.5)
    _patch_observe(monkeypatch, [_model([region]), _model([region])])
    msg = eng._execute(Step("screen_click_element",
                            {"text": "", "type": "无文字区域"}))
    assert clicks and "点击已执行" in msg


def test_click_region_user_denies(engine, monkeypatch):
    eng, clicks = engine

    class FakeBridge:
        def ask_confirm(self, prompt):
            return False

    eng.interaction = FakeBridge()
    region = _el(1, "region", "", 500, 500, 60, 40, needs_confirm=True)
    _patch_observe(monkeypatch, _model([region]))
    with pytest.raises(RuntimeError, match="用户取消"):
        eng._execute(Step("screen_click_element",
                          {"text": "", "type": "无文字区域"}))
    assert clicks == []


def test_element_steps_require_input_permission(monkeypatch):
    eng = TaskEngine(allow_input=False, allow_vision=True)
    with pytest.raises(RuntimeError, match="键鼠控制"):
        eng._execute(Step("screen_click_element", {"text": "确定"}))


def test_non_human_mode_uses_raw_click(monkeypatch):
    monkeypatch.setattr(input_ops, "_require_windows", lambda: None)
    clicks = []
    monkeypatch.setattr(human_input, "human_click",
                        lambda *a, **k: clicks.append("human") or "")
    monkeypatch.setattr(input_ops, "mouse_click",
                        lambda *a, **k: clicks.append("raw") or "")
    eng = TaskEngine(allow_input=True, allow_vision=True, allow_human=False)
    model = _model([_el(1, "button", "确定", 300, 400, 90, 36)])
    monkeypatch.setattr(screen_model, "observe",
                        lambda force=False: model)
    eng._execute(Step("screen_click_element", {"text": "确定"}))
    assert clicks[0] == "raw"


def test_click_type_hint_filters(engine, monkeypatch):
    eng, clicks = engine
    model = _model([
        _el(1, "text", "确定", 1, 1, 40, 20, clickable=False),
        _el(2, "button", "确定", 90, 90, 80, 36),
    ])
    monkeypatch.setattr(screen_model, "observe",
                        lambda force=False: model)
    eng._execute(Step("screen_click_element",
                      {"text": "确定", "type": "按钮"}))
    # 命中的是按钮（中心 130,108）而非普通文字
    assert clicks[0][1][0] == 130
