# -*- coding: utf-8 -*-
"""UIA 控件树解析测试：PowerShell 调用全部替身化。"""
from __future__ import annotations

import json

import pytest

from dandanzhushou.core.automation import screen_vision, uia_probe


_SAMPLE = [
    {"t": "Window", "n": "无标题 - 记事本", "x": -8, "y": -8,
     "w": 1000, "h": 700, "en": True, "kf": False},
    {"t": "Document", "n": "文本编辑器", "x": 0, "y": 50,
     "w": 984, "h": 600, "en": True, "kf": True},
    {"t": "Button", "n": "关闭", "x": 940, "y": 2,
     "w": 44, "h": 32, "en": True, "kf": False},
    {"t": "Text", "n": "文件(F)", "x": 10, "y": 10,
     "w": 40, "h": 20, "en": True, "kf": False},
    {"bad": "row"},
]


@pytest.fixture(autouse=True)
def _reset():
    uia_probe.reset_cache()
    yield
    uia_probe.reset_cache()


def test_parse_basic():
    info = uia_probe.parse_uia_json(
        "噪音前缀" + json.dumps(_SAMPLE) + "后缀")
    assert info.window_title == "无标题 - 记事本"
    assert len(info.elements) == 4      # 5 行样例中 1 行坏数据被跳过
    btn = info.elements[2]
    assert btn.type == "button" and btn.name == "关闭"
    assert (btn.cx, btn.cy) == (962, 18)
    assert btn.enabled and not btn.focusable
    doc = info.elements[1]
    assert doc.focusable and doc.type == "document"


def test_parse_rejects_garbage():
    with pytest.raises(RuntimeError):
        uia_probe.parse_uia_json("no json here")
    with pytest.raises(RuntimeError):
        uia_probe.parse_uia_json("{}")


def test_probe_uses_powershell(monkeypatch):
    calls = []

    def fake_run(cmd, timeout):
        calls.append(timeout)
        return json.dumps(_SAMPLE)

    monkeypatch.setattr(screen_vision, "_run_powershell", fake_run)
    info = uia_probe.probe_foreground(force=True)
    assert calls == [uia_probe.UIA_TIMEOUT]
    assert info.elements[0].type == "window"


def test_probe_caches_within_ttl(monkeypatch):
    n = {"count": 0}

    def fake_run(cmd, timeout):
        n["count"] += 1
        return json.dumps(_SAMPLE)

    monkeypatch.setattr(screen_vision, "_run_powershell", fake_run)
    uia_probe.probe_foreground()
    uia_probe.probe_foreground()
    assert n["count"] == 1
    uia_probe.probe_foreground(force=True)
    assert n["count"] == 2


def test_script_contains_dpi_and_bounds():
    s = uia_probe._script()
    assert "SetProcessDpiAwarenessContext" in s
    assert "GetForegroundWindow" in s
    assert "BoundingRectangle" in s
    assert str(uia_probe.MAX_ELEMENTS) in s
