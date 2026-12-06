# -*- coding: utf-8 -*-
"""自研屏幕理解引擎：三源融合为统一的界面元素图（ScreenModel）。

三个信息源（全部本机离线）各有盲区，融合后互补：

1. UI Automation 控件树（语义最强）：按钮/输入框/复选框等标准控件的
   类型、名称、矩形、可用性——但对 Chromium/Electron/自绘界面暴露不全；
2. WinRT OCR（文字定位）：屏幕上所有文字的精确位置，能覆盖网页与自绘 UI，
   但不区分「文字」与「文字按钮」；
3. 形状检测（无文字热点）：发现图标/位图工具栏等没有文字的疑似可点区域，
   置信度最低，仅作补充且默认需要用户确认。

融合规则
--------
- UIA 元素直接入图；OCR 文字行若落在某控件包围盒内则**增强其名称**，
  否则成为独立文字元素（短文字行启发为可点）；
- 形状候选若与已有元素明显重叠则丢弃（已被更强来源覆盖）；
  与 OCR 短文字重叠时合并为「文字按钮」；孤立形状标记为需确认区域；
- 全部坐标统一为虚拟桌面物理像素，元素按从上到下、从左到右阅读序编号。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from dandanzhushou.core.automation import (
    screen_vision, shape_probe, uia_probe)

# 单帧元素上限（防止异常界面产生超大清单拖慢大脑）
MAX_ELEMENTS = 120
# OCR 短文字行启发为「疑似可点文字」的长度（字符数）
_SHORT_TEXT_MAX = 10
_CLICKABLE_TYPES = {
    "button", "link", "listitem", "menuitem", "tabitem", "checkbox",
    "radio", "treeitem", "slider", "spinner",
}
_EDITABLE_TYPES = {"edit", "combo"}
# UIA ControlType -> 统一元素类型
_TYPE_MAP = {
    "button": "button", "splitbutton": "button", "hyperlink": "link",
    "edit": "edit", "document": "edit", "combobox": "combo",
    "checkbox": "checkbox", "radiobutton": "radio",
    "listitem": "listitem", "dataitem": "listitem",
    "menuitem": "menuitem", "tabitem": "tabitem", "treeitem": "treeitem",
    "slider": "slider", "spinner": "spinner",
    "text": "text", "edit_text": "text", "image": "image",
    "window": "window", "pane": "pane", "custom": "pane",
    "titlebar": "pane", "toolbar": "pane", "menubar": "pane",
    "statusbar": "pane", "scrollbar": "pane", "group": "pane",
    "thumb": "region",
}
_TYPE_CN = {
    "button": "按钮", "link": "链接", "edit": "输入框", "combo": "下拉框",
    "checkbox": "复选框", "radio": "单选框", "listitem": "列表项",
    "menuitem": "菜单项", "tabitem": "标签页", "treeitem": "树节点",
    "slider": "滑块", "spinner": "数字框", "text": "文字",
    "image": "图片", "window": "窗口", "pane": "区域",
    "region": "无文字区域",
}


@dataclass
class UIElement:
    """融合后的界面元素（物理像素）。"""

    id: int
    type: str
    name: str
    x: int
    y: int
    w: int
    h: int
    clickable: bool = False
    editable: bool = False
    enabled: bool = True
    confidence: float = 0.75
    needs_confirm: bool = False       # 低置信来源（形状）点击前需用户确认
    sources: list[str] = field(default_factory=list)

    @property
    def cx(self) -> int:
        return self.x + self.w // 2

    @property
    def cy(self) -> int:
        return self.y + self.h // 2

    def type_cn(self) -> str:
        return _TYPE_CN.get(self.type, self.type)


@dataclass
class ScreenModel:
    width: int
    height: int
    origin_x: int = 0
    origin_y: int = 0
    window_title: str = ""
    elements: list[UIElement] = field(default_factory=list)
    sources_ok: dict[str, bool] = field(default_factory=dict)
    ts: float = 0.0

    def to_dict(self) -> dict:
        return {"width": self.width, "height": self.height,
                "window_title": self.window_title,
                "sources_ok": self.sources_ok,
                "elements": [
                    {"id": e.id, "type": e.type, "name": e.name,
                     "x": e.x, "y": e.y, "w": e.w, "h": e.h,
                     "cx": e.cx, "cy": e.cy, "clickable": e.clickable,
                     "editable": e.editable, "enabled": e.enabled,
                     "confidence": round(e.confidence, 2),
                     "needs_confirm": e.needs_confirm,
                     "sources": e.sources} for e in self.elements]}


# ---------------------------------------------------------------------------
# 几何工具
# ---------------------------------------------------------------------------
def _center_in(ax, ay, aw, ah, bx, by, bw, bh) -> bool:
    """A 的中心是否落在 B 内。"""
    cx, cy = ax + aw / 2, ay + ah / 2
    return bx <= cx <= bx + bw and by <= cy <= by + bh


def _overlap_ratio(a: tuple, b: tuple) -> float:
    """交集面积占较小矩形的比例（OCR 行通常比控件小，用 IoU 会漏配）。"""
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    ix1, iy1 = max(ax, bx), max(ay, by)
    ix2, iy2 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    iw, ih = max(0, ix2 - ix1), max(0, iy2 - iy1)
    inter = iw * ih
    smallest = max(1, min(aw * ah, bw * bh))
    return inter / smallest


def _iou(a: tuple, b: tuple) -> float:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    ix1, iy1 = max(ax, bx), max(ay, by)
    ix2, iy2 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    iw, ih = max(0, ix2 - ix1), max(0, iy2 - iy1)
    inter = iw * ih
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0 else 0.0


# ---------------------------------------------------------------------------
# 融合（纯函数，三源均可为空——对应各源降级场景）
# ---------------------------------------------------------------------------
def fuse(ocr_info=None, uia_info=None, shapes=None,
         screen_size: tuple[int, int] | None = None,
         origin: tuple[int, int] = (0, 0)) -> ScreenModel:
    """把 OCR/UIA/形状三源融合成 ScreenModel。"""
    elements: list[UIElement] = []

    # 1) UIA 控件骨架
    if uia_info is not None:
        for u in uia_info.elements:
            if u.type.lower() == "window" and u is uia_info.elements[0]:
                continue  # 首元素是窗口外壳，元信息已取，不入元素清单
            etype = _TYPE_MAP.get(u.type.lower(), "pane")
            el = UIElement(
                id=0, type=etype, name=u.name, x=u.x, y=u.y, w=u.w, h=u.h,
                clickable=(u.focusable or etype in _CLICKABLE_TYPES)
                and u.enabled,
                editable=etype in _EDITABLE_TYPES and u.enabled,
                enabled=u.enabled,
                confidence=0.9 if u.enabled else 0.55,
                sources=["uia"])
            elements.append(el)

    # 2) OCR 文字：增强控件名 或 独立成元素
    if ocr_info is not None:
        for line in ocr_info.lines:
            box = (line.x, line.y, line.w, line.h)
            host = next((e for e in elements
                         if _center_in(line.x, line.y, line.w, line.h,
                                       e.x, e.y, e.w, e.h)
                         or _overlap_ratio(box, (e.x, e.y, e.w, e.h)) > 0.55),
                        None)
            text = line.text.strip()
            if host is not None:
                if text and text not in host.name:
                    host.name = (host.name + " " + text).strip() if host.name else text
                    if "ocr" not in host.sources:
                        host.sources.append("ocr")
                    host.confidence = min(0.95, host.confidence + 0.05)
                continue
            short = len(screen_vision._key(text)) <= _SHORT_TEXT_MAX  # noqa: SLF001
            elements.append(UIElement(
                id=0, type="text", name=text,
                x=line.x, y=line.y, w=line.w, h=line.h,
                clickable=short and 18 <= line.h <= 72,
                confidence=0.65 if short else 0.75,
                sources=["ocr"]))

    # 3) 形状候选：补无文字热点
    for shape in (shapes or []):
        sbox = (shape.x, shape.y, shape.w, shape.h)
        owner = next((e for e in elements
                      if _iou(sbox, (e.x, e.y, e.w, e.h)) > 0.32
                      or _overlap_ratio(sbox, (e.x, e.y, e.w, e.h)) > 0.5),
                     None)
        if owner is not None:
            # 与短文字重叠且无 UIA 语义：升级为文字按钮
            if "uia" not in owner.sources and owner.type == "text" \
                    and owner.clickable:
                owner.type = "button"
                owner.confidence = max(owner.confidence, 0.7)
            if "shape" not in owner.sources:
                owner.sources.append("shape")
            continue
        elements.append(UIElement(
            id=0, type="region", name="",
            x=shape.x, y=shape.y, w=shape.w, h=shape.h,
            clickable=True, confidence=min(0.55, 0.35 + shape.score * 0.25),
            needs_confirm=True, sources=["shape"]))

    # 4) 阅读序编号（先 y 后 x，容差半行高避免同行抖动）
    elements = [e for e in elements
                if e.w > 0 and e.h > 0 and (e.name or e.type != "pane")]
    elements.sort(key=lambda e: (e.y + e.h // 4, e.x))
    elements = elements[:MAX_ELEMENTS]
    for i, el in enumerate(elements, 1):
        el.id = i

    width, height = screen_size or (
        ocr_info.width if ocr_info else 0,
        ocr_info.height if ocr_info else 0)
    title = uia_info.window_title if uia_info is not None else ""
    return ScreenModel(
        width=width or 0, height=height or 0,
        origin_x=origin[0], origin_y=origin[1], window_title=title,
        elements=elements,
        sources_ok={"uia": uia_info is not None,
                    "ocr": ocr_info is not None,
                    "shape": bool(shapes)},
        ts=time.time())


# ---------------------------------------------------------------------------
# 运行时观察（三源各自降级，互不阻断；全部失败才抛错）
# ---------------------------------------------------------------------------
def observe(force: bool = False, *, use_shape: bool = True) -> ScreenModel:
    """截屏并融合三源，返回当前屏幕元素图。"""
    ocr_info = None
    uia_info = None
    shapes: list = []
    try:
        ocr_info = screen_vision.recognize(force=force)
    except Exception:  # noqa: BLE001 - 单源失败降级
        pass
    try:
        uia_info = uia_probe.probe_foreground(force=force)
    except Exception:  # noqa: BLE001
        pass
    if use_shape:
        try:
            shapes = shape_probe.capture_and_detect().regions
        except Exception:  # noqa: BLE001
            pass
    if ocr_info is None and uia_info is None:
        raise RuntimeError(
            "屏幕观察失败：OCR 与 UI Automation 均不可用。请确认系统为 "
            "Windows 10/11 且已安装中文/英文 OCR 语言包。")
    from dandanzhushou.core.automation import input_ops
    ox, oy = input_ops._metrics()[0:2]  # noqa: SLF001
    size = None
    if ocr_info is not None:
        size = (ocr_info.width, ocr_info.height)
    return fuse(ocr_info, uia_info, shapes, screen_size=size, origin=(ox, oy))


# ---------------------------------------------------------------------------
# 元素清单描述与匹配（供大脑规划 / 元素级步骤运行时定位）
# ---------------------------------------------------------------------------
def describe_model(model: ScreenModel, max_elements: int = 60) -> str:
    """渲染成给大脑的编号元素清单（只有文字与坐标，无图像）。"""
    lines = [
        "当前屏幕元素图（本机离线融合：控件树+OCR+形状检测；"
        "坐标为屏幕物理像素，图像未离开本机）：",
        f"前台窗口：{model.window_title or '未知'}；屏幕 {model.width}×"
        f"{model.height}；可用来源：" + "/".join(
            k for k, ok in model.sources_ok.items() if ok),
    ]
    for e in model.elements[:max_elements]:
        flags = []
        if e.clickable:
            flags.append("可点")
        if e.editable:
            flags.append("可输入")
        if not e.enabled:
            flags.append("禁用")
        if e.needs_confirm:
            flags.append("需确认")
        tag = "（" + "/".join(flags) + "）" if flags else ""
        name = e.name[:40] or "（无文字）"
        lines.append(
            f"#{e.id} [{e.type_cn()}] {name} 中心({e.cx},{e.cy}){tag}")
    if len(model.elements) > max_elements:
        lines.append(f"（其余 {len(model.elements) - max_elements} 个已省略）")
    lines.append(
        "定位规则：要点击/输入/等待某元素时，优先输出 screen_click_element / "
        "screen_wait_element，text 填上面的元素原文（可简称）、type 填中文或"
        "英文类型（可留空）、index 填同序号；运行时会重新感知定位，不要照抄"
        "坐标。仅当元素为「无文字区域」时才考虑 input_mouse_click 绝对坐标，"
        "且该类元素必须请用户确认后再点。")
    return "\n".join(lines)


def match_element(model: ScreenModel, text: str,
                  type_hint: str = "", index: int = 1,
                  contains: bool = True,
                  confirm_regions: bool = False) -> UIElement | None:
    """在元素图中按文字/类型匹配第 index 个元素；无文字区域按序号匹配。

    - text 归一化后做包含匹配（复用 OCR 的中英文去标点规则）；
    - type_hint 可给中英文类型（按钮/button、输入框/edit 等）；
    - 无文字的 region 元素仅当 text 为空且类型指向区域时参与匹配；
    - needs_confirm 元素由调用方决定是否拦截。
    """
    key = screen_vision._key(text)  # noqa: SLF001
    hint = _canon_type(type_hint)
    candidates: list[UIElement] = []
    for e in model.elements:
        if hint and e.type != hint:
            continue
        if not key:
            if e.type == "region":
                candidates.append(e)
            continue
        if e.type == "region" or not e.name:
            continue
        name_key = screen_vision._key(e.name)  # noqa: SLF001
        if (key in name_key) if contains else (key == name_key):
            candidates.append(e)
    # 可点/可交互元素优先，其次按阅读序（元素 id 已是阅读序）
    candidates.sort(key=lambda e: (not e.clickable, e.id))
    index = max(1, index)
    return candidates[index - 1] if index <= len(candidates) else None


def _canon_type(hint: str) -> str:
    """把「按钮/button/Button」等写法归一到统一类型 token。"""
    h = (hint or "").strip().lower()
    if not h:
        return ""
    if h in _TYPE_CN:
        return h
    for token, cn in _TYPE_CN.items():
        if h == cn:
            return token
    # 常见别名
    alias = {"input": "edit", "textbox": "edit", "submit": "button",
             "label": "text", "hyperlink": "link", "list": "listitem",
             "menu": "menuitem", "tab": "tabitem", "checkbox": "checkbox"}
    return alias.get(h, h)
