# -*- coding: utf-8 -*-
"""三源融合屏幕模型测试：合成 OCR/UIA/形状数据，不做真实截屏。"""
from __future__ import annotations

import pytest

from dandanzhushou.core.automation import screen_model as sm
from dandanzhushou.core.automation import screen_vision as sv
from dandanzhushou.core.automation import shape_probe, uia_probe


def _ocr_line(text, x, y, w, h, idx=0):
    return sv.OcrLine(text=text, x=x, y=y, w=w, h=h,
                      key=sv._key(text), idx=idx)


def _ocr(lines, width=1920, height=1080):
    return sv.ScreenInfo(width=width, height=height, lines=lines, words=[])


def _uia(els, title="测试窗口"):
    first = uia_probe.UiaElement(
        "window", title, 0, 0, 800, 600, enabled=True, focusable=False)
    return uia_probe.UiaInfo(window_title=title,
                             elements=[first, *els])


def _btn(name, x, y, w, h, focusable=True, enabled=True, t="button"):
    return uia_probe.UiaElement(t, name, x, y, w, h,
                                enabled=enabled, focusable=focusable)


def _shape(x, y, w, h, score=0.8):
    return shape_probe.ShapeRegion(x, y, w, h, score)


# ---------------------------------------------------------------------------
def test_uia_only_strips_window_shell_and_numbers():
    model = sm.fuse(uia_info=_uia([
        _btn("确定", 300, 400, 90, 36),
        _btn("取消", 200, 400, 90, 36),
    ]))
    assert model.window_title == "测试窗口"
    assert all(e.type != "window" for e in model.elements)
    assert [e.id for e in model.elements] == [1, 2]
    # 阅读序：取消(x=200) 在 确定(x=300) 前
    assert model.elements[0].name == "取消"
    assert model.elements[0].clickable
    assert model.elements[0].confidence == 0.9
    assert model.sources_ok == {"uia": True, "ocr": False, "shape": False}


def test_ocr_enriches_uia_name():
    uia = _uia([_btn("", 100, 100, 80, 40)])
    ocr = _ocr([_ocr_line("登 录", 110, 108, 60, 24)])
    model = sm.fuse(ocr_info=ocr, uia_info=uia)
    btn = model.elements[0]
    assert "登" in btn.name and "录" in btn.name
    assert set(btn.sources) == {"uia", "ocr"}


def test_ocr_standalone_short_text_clickable():
    ocr = _ocr([
        _ocr_line("确定", 100, 100, 56, 28),                 # 短 -> 可点
        _ocr_line("这是一行很长的普通说明文字内容用来测试", 100, 200, 500, 24),
    ])
    model = sm.fuse(ocr_info=ocr)
    short, long = model.elements
    assert short.type == "text" and short.clickable is True
    assert long.clickable is False


def test_isolated_shape_needs_confirm():
    model = sm.fuse(shapes=[_shape(500, 500, 60, 40)])
    el = model.elements[0]
    assert el.type == "region"
    assert el.needs_confirm and el.clickable
    assert el.sources == ["shape"]


def test_shape_upgrades_ocr_short_text_to_button():
    ocr = _ocr([_ocr_line("搜索", 500, 300, 50, 26)])
    model = sm.fuse(ocr_info=ocr,
                    shapes=[_shape(495, 296, 60, 36)])
    el = model.elements[0]
    assert el.type == "button"
    assert "shape" in el.sources
    assert el.confidence >= 0.7


def test_shape_covered_by_uia_is_absorbed():
    uia = _uia([_btn("确定", 100, 100, 90, 36)])
    model = sm.fuse(uia_info=uia, shapes=[_shape(104, 104, 80, 28)])
    assert len(model.elements) == 1
    assert "shape" in model.elements[0].sources


def test_disabled_uia_element_not_clickable():
    model = sm.fuse(uia_info=_uia(
        [_btn("灰色按钮", 10, 10, 80, 30, enabled=False)]))
    assert model.elements[0].clickable is False
    assert model.elements[0].enabled is False


# ---------------------------------------------------------------------------
def test_match_by_text_and_index():
    ocr = _ocr([
        _ocr_line("确定", 100, 100, 56, 28),
        _ocr_line("确定并保存", 100, 200, 120, 28),
    ])
    model = sm.fuse(ocr_info=ocr)
    m1 = sm.match_element(model, "确定")
    assert m1 is not None and m1.name == "确定"
    m2 = sm.match_element(model, "确定", index=2)
    assert m2 is not None and m2.name == "确定并保存"


def test_match_chinese_spacing_normalized():
    uia = _uia([_btn("登 录", 50, 50, 80, 36)])
    model = sm.fuse(uia_info=uia)
    assert sm.match_element(model, "登录") is not None


def test_match_type_hint_alias():
    uia = _uia([
        uia_probe.UiaElement("Edit", "用户名", 10, 10, 200, 30,
                             enabled=True, focusable=True),
        _btn("提交", 10, 60, 80, 32),
    ])
    model = sm.fuse(uia_info=uia)
    edit = sm.match_element(model, "用户名", "输入框")
    assert edit is not None and edit.type == "edit" and edit.editable
    btn = sm.match_element(model, "提交", "button")
    assert btn is not None and btn.type == "button"
    assert sm.match_element(model, "提交", "edit") is None


def test_match_region_without_text():
    model = sm.fuse(shapes=[_shape(1, 2, 40, 30)])
    hit = sm.match_element(model, "", "无文字区域", index=1)
    assert hit is not None and hit.type == "region"
    assert sm.match_element(model, "随便点哪", "") is None


def test_describe_contains_numbered_rules():
    model = sm.fuse(uia_info=_uia([_btn("确定", 1, 1, 80, 30)]))
    text = sm.describe_model(model)
    assert "#1" in text and "按钮" in text and "确定" in text
    assert "screen_click_element" in text
    assert model.to_dict()["elements"][0]["cx"] == 41


def test_observe_falls_back_when_one_source_fails(monkeypatch):
    calls = {"shape": 0}

    def boom(force=False):
        raise RuntimeError("ocr down")

    def fake_shape(force=False):
        calls["shape"] += 1
        return shape_probe.ShapeInfo(1920, 1080, regions=[])

    monkeypatch.setattr(sv, "recognize", boom)
    monkeypatch.setattr(shape_probe, "capture_and_detect", fake_shape)
    model = sm.observe()  # OCR 挂了，UIA 真实返回（Windows）
    assert model.sources_ok["ocr"] is False
    assert model.sources_ok["uia"] is True


def test_observe_all_sources_fail(monkeypatch):
    monkeypatch.setattr(sv, "recognize",
                        lambda force=False: (_ for _ in ()).throw(RuntimeError()))
    monkeypatch.setattr(uia_probe, "probe_foreground",
                        lambda force=False: (_ for _ in ()).throw(RuntimeError()))
    monkeypatch.setattr(shape_probe, "capture_and_detect",
                        lambda: shape_probe.ShapeInfo(0, 0, regions=[]))
    with pytest.raises(RuntimeError):
        sm.observe()
