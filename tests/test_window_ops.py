# -*- coding: utf-8 -*-
"""窗口枚举与状态切换测试（枚举只读真实调用，状态切换用假窗口）。"""
from __future__ import annotations

import sys

import pytest

from dandanzhushou.core.automation import app_ops


class _FakeWin:
    def __init__(self, title):
        self.title = title
        self.calls: list[str] = []

    def minimize(self):
        self.calls.append("minimize")

    def maximize(self):
        self.calls.append("maximize")

    def restore(self):
        self.calls.append("restore")


@pytest.mark.skipif(sys.platform != "win32", reason="窗口枚举仅 Windows")
def test_list_windows_returns_dicts():
    wins = app_ops.list_windows()
    assert isinstance(wins, list)
    if wins:  # 有窗口会话时校验字段完整性
        w = wins[0]
        assert {"title", "x", "y", "width", "height",
                "minimized", "maximized"} <= set(w)
        assert w["title"]


def test_format_windows_empty_and_lines():
    assert app_ops.format_windows([]) == "当前没有可枚举的顶层窗口"
    text = app_ops.format_windows([
        {"title": "记事本", "x": 0, "y": 0, "width": 800, "height": 600,
         "minimized": False, "maximized": False},
        {"title": "设置", "x": 1, "y": 2, "width": 100, "height": 100,
         "minimized": True, "maximized": False},
    ])
    assert "共 2 个窗口" in text
    assert "记事本 [800×600]" in text
    assert "设置 [最小化]" in text


def test_set_window_state_dispatch(monkeypatch):
    fake = _FakeWin("测试窗口")
    monkeypatch.setattr(app_ops, "_match_window",
                        lambda title: ("win32", fake))
    assert app_ops.set_window_state("测试", "最小化").endswith("测试窗口")
    assert fake.calls == ["minimize"]
    app_ops.set_window_state("测试", "max")
    app_ops.set_window_state("测试", "还原")
    assert fake.calls == ["minimize", "maximize", "restore"]


def test_set_window_state_rejects_unknown():
    with pytest.raises(ValueError):
        app_ops.set_window_state("x", "explode")


def test_empty_window_title_rejected():
    # 空标题的子串匹配会命中任意窗口，激活/移动/状态设置必须先拒绝
    with pytest.raises(RuntimeError, match="不能为空"):
        app_ops._match_window("")
    with pytest.raises(RuntimeError, match="不能为空"):
        app_ops._match_window("   ")
