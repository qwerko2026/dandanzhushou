# -*- coding: utf-8 -*-
"""轻量图像形状检测：发现屏幕上「无文字的疑似可点区域」（图标/自绘按钮）。

这是自研屏幕理解引擎的第三信息源，定位为**低置信补充**：
- UI Automation 给语义、OCR 给文字，但图标按钮、工具栏位图、自绘 Canvas
  里的热点既没有控件名也没有文字；
- 桌面 UI 的人工控件绝大多数是「轴对齐矩形 + 清晰边界 + 内部相对平坦」，
  因此用 Sobel 边缘 + 矩形边界覆盖评分 + 积分图加速来发现候选区域；
- 候选只提供位置与置信度，不提供语义。融合层会把它排在 UIA/OCR 之后，
  默认需要用户确认才允许点击（宁漏点勿点错）。

性能：输入先缩到约 480px 宽，边缘与评分全部基于 numpy 积分图 O(1) 查表，
单次检测通常几十毫秒，内存仅一张缩小灰度图，8GB 机器无压力。
"""
from __future__ import annotations

import sys
import time
from dataclasses import dataclass, field

import numpy as np

from dandanzhushou.core.automation import input_ops

# 检测输入宽度（与 OCR 的 1600 不同：形状检测不需要文字级精度）
MAX_DETECT_WIDTH = 480
# 候选矩形尺寸集合（缩小后像素）：(宽, 高)
_WINDOW_SIZES = [(32, 24), (48, 32), (80, 40), (80, 48),
                 (120, 48), (120, 64), (160, 48)]
_BORDER = 2                  # 边界条带厚度（像素）
_INSET = 4                   # 内部平坦区缩进
# 单侧边覆盖率阈值与综合评分阈值（保守，宁可少报）
_EDGE_COVER_MIN = 0.22
_SCORE_MIN = 0.34
_MAX_SHAPES = 12
_NMS_IOU = 0.3


@dataclass
class ShapeRegion:
    """疑似可点区域（物理像素坐标）。"""

    x: int
    y: int
    w: int
    h: int
    score: float
    source: str = "shape"

    @property
    def cx(self) -> int:
        return self.x + self.w // 2

    @property
    def cy(self) -> int:
        return self.y + self.h // 2


@dataclass
class ShapeInfo:
    width: int
    height: int
    regions: list[ShapeRegion] = field(default_factory=list)
    ts: float = 0.0


# ---------------------------------------------------------------------------
# 图像前端
# ---------------------------------------------------------------------------
def _to_gray(bgra: bytes, w: int, h: int) -> np.ndarray:
    """BGRA 裸数据 -> uint8 灰度（BT.601 系数）。"""
    arr = np.frombuffer(bgra, dtype=np.uint8).reshape(h, w, 4)
    b = arr[:, :, 0].astype(np.float32)
    g = arr[:, :, 1].astype(np.float32)
    r = arr[:, :, 2].astype(np.float32)
    return (0.114 * b + 0.587 * g + 0.299 * r).astype(np.uint8)


def _edge_maps(gray: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """返回 (水平边缘, 垂直边缘, 总边缘) 二值图。

    水平边缘图标记「上下明暗跳变」的行（矩形的横边），垂直边缘图同理；
    阈值取 max(固定下限, 均值+2σ)：既挡住传感器噪声，也能适应整体明暗。
    """
    f = gray.astype(np.float32)
    dy = np.zeros_like(f)
    dx = np.zeros_like(f)
    dy[1:-1, :] = np.abs(f[2:, :] - f[:-2, :])
    dx[:, 1:-1] = np.abs(f[:, 2:] - f[:, :-2])
    mag = np.maximum(dx, dy)
    thr = max(64.0, float(mag.mean()) + 2.0 * float(mag.std()))
    eh = (dy >= thr).astype(np.float32)   # 横向边界所在像素
    ev = (dx >= thr).astype(np.float32)   # 纵向边界所在像素
    return eh, ev, np.maximum(eh, ev)


def _integral(img: np.ndarray) -> np.ndarray:
    """零填充积分图：rect_sum 可 O(1) 取任意矩形像素和。"""
    h, w = img.shape
    out = np.zeros((h + 1, w + 1), dtype=np.float64)
    np.cumsum(np.cumsum(img, axis=0), axis=1, out=out[1:, 1:])
    return out


def _rect_sum(ii: np.ndarray, x: int, y: int, w: int, h: int) -> float:
    return float(ii[y + h, x + w] - ii[y, x + w] - ii[y + h, x] + ii[y, x])


# ---------------------------------------------------------------------------
# 矩形评分
# ---------------------------------------------------------------------------
def _detect_native(gray: np.ndarray) -> list[tuple[int, int, int, int, float]]:
    """在缩小灰度图上检测候选矩形（图像坐标）。"""
    eh, ev, eall = _edge_maps(gray)
    ih_h, ih_v, ih_a = _integral(eh), _integral(ev), _integral(eall)
    H, W = gray.shape
    found: list[tuple[int, int, int, int, float]] = []
    for rw, rh in _WINDOW_SIZES:
        if rw >= W or rh >= H:
            continue
        step_x, step_y = max(6, rw // 4), max(6, rh // 3)
        for y in range(0, H - rh, step_y):
            for x in range(0, W - rw, step_x):
                b = _BORDER
                top = _rect_sum(ih_h, x, y, rw, b) / (rw * b)
                bottom = _rect_sum(ih_h, x, y + rh - b, rw, b) / (rw * b)
                left = _rect_sum(ih_v, x, y, b, rh) / (b * rh)
                right = _rect_sum(ih_v, x + rw - b, y, b, rh) / (b * rh)
                if min(top, bottom, left, right) < _EDGE_COVER_MIN:
                    continue
                # 内部（缩进后）应相对平坦，边缘密度越低越像实心控件
                ix, iy = x + _INSET, y + _INSET
                iw, ih_ = rw - 2 * _INSET, rh - 2 * _INSET
                interior = (_rect_sum(ih_a, ix, iy, iw, ih_) / (iw * ih_)
                            if iw > 0 and ih_ > 0 else 0.0)
                score = (0.5 * min(top, bottom)
                         + 0.5 * min(left, right) - 0.8 * interior)
                if score >= _SCORE_MIN:
                    found.append((x, y, rw, rh, round(score, 3)))
    return _nms(found)


def _iou(a: tuple, b: tuple) -> float:
    ax, ay, aw, ah = a[:4]
    bx, by, bw, bh = b[:4]
    ix1, iy1 = max(ax, bx), max(ay, by)
    ix2, iy2 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    iw, ih_ = max(0, ix2 - ix1), max(0, iy2 - iy1)
    inter = iw * ih_
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0 else 0.0


def _nms(found: list[tuple[int, int, int, int, float]]) \
        -> list[tuple[int, int, int, int, float]]:
    """非极大值抑制：按分数从高到低，丢弃与已选 IoU 过高的候选。"""
    found.sort(key=lambda f: f[4], reverse=True)
    kept: list[tuple[int, int, int, int, float]] = []
    for cand in found:
        if all(_iou(cand, k) < _NMS_IOU for k in kept):
            kept.append(cand)
            if len(kept) >= _MAX_SHAPES:
                break
    return kept


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------
def detect_shapes(bgra: bytes, img_w: int, img_h: int,
                  native_w: int | None = None, native_h: int | None = None,
                  origin_x: int = 0, origin_y: int = 0) -> list[ShapeRegion]:
    """对一帧 BGRA 截图做形状检测，返回物理像素坐标的候选区域。"""
    gray = _to_gray(bgra, img_w, img_h)
    # 超宽屏缩小后检测（坐标最后统一换算回物理像素）
    if img_w > MAX_DETECT_WIDTH:
        scale = MAX_DETECT_WIDTH / img_w
        new_h = max(1, int(img_h * scale))
        idx = (np.linspace(0, img_h - 1, new_h).astype(np.int64)[:, None] * img_w
               + np.linspace(0, img_w - 1, MAX_DETECT_WIDTH).astype(np.int64)[None, :])
        gray = gray.ravel()[idx]
        sx = img_w / MAX_DETECT_WIDTH
        sy = img_h / new_h
    else:
        sx = sy = 1.0
    native_w = native_w or img_w
    native_h = native_h or img_h
    # 图像坐标 -> 原生缩放 -> 虚拟桌面原点
    px = native_w / img_w
    py = native_h / img_h
    regions: list[ShapeRegion] = []
    for x, y, w, h, score in _detect_native(gray):
        regions.append(ShapeRegion(
            x=int(round(origin_x + x * sx * px)),
            y=int(round(origin_y + y * sy * py)),
            w=int(round(w * sx * px)), h=int(round(h * sy * py)),
            score=score))
    return regions


def capture_and_detect(force: bool = False) -> ShapeInfo:
    """截屏并检测（便捷入口）；非 Windows 抛 RuntimeError。"""
    if sys.platform != "win32":
        raise RuntimeError("形状检测仅支持 Windows")
    nw, nh, iw, ih, bgra = input_ops.capture_bgra(MAX_DETECT_WIDTH)
    ox, oy = input_ops._metrics()[0:2]  # noqa: SLF001
    regions = detect_shapes(bgra, iw, ih, nw, nh, ox, oy)
    return ShapeInfo(width=nw, height=nh, regions=regions, ts=time.time())
