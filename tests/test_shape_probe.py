# -*- coding: utf-8 -*-
"""形状检测测试：合成 BGRA 图像验证矩形召回、空图抑制、坐标缩放、NMS。"""
from __future__ import annotations

import numpy as np

from dandanzhushou.core.automation import shape_probe as sp


def _solid(width: int, height: int,
           color: tuple[int, int, int] = (255, 255, 255)) -> bytes:
    """生成纯色 BGRA 图像裸数据。"""
    img = np.zeros((height, width, 4), dtype=np.uint8)
    img[:, :] = (color[0], color[1], color[2], 255)
    return img.tobytes()


def _hollow_rect(width: int, height: int, box: tuple[int, int, int, int],
                 border: int = 4,
                 bg=(255, 255, 255), fg=(50, 50, 50)) -> bytes:
    """白底 + 深色空心矩形（x, y, w, h）。"""
    img = np.zeros((height, width, 4), dtype=np.uint8)
    img[:, :] = (bg[0], bg[1], bg[2], 255)
    x, y, w, h = box
    img[y:y + border, x:x + w] = (*fg, 255)              # 上边
    img[y + h - border:y + h, x:x + w] = (*fg, 255)      # 下边
    img[y:y + h, x:x + border] = (*fg, 255)              # 左边
    img[y:y + h, x + w - border:x + w] = (*fg, 255)      # 右边
    return img.tobytes()


def test_iou_basic():
    assert sp._iou((0, 0, 10, 10), (0, 0, 10, 10)) == 1.0
    assert sp._iou((0, 0, 10, 10), (10, 10, 10, 10)) == 0.0
    assert 0.3 < sp._iou((0, 0, 10, 10), (5, 0, 10, 10)) < 0.35


def test_nms_keeps_best_and_drops_overlap():
    found = [(0, 0, 100, 40, 0.8), (2, 1, 100, 40, 0.6),
             (300, 200, 80, 40, 0.5)]
    kept = sp._nms(found)
    assert kept[0][4] == 0.8
    assert (300, 200, 80, 40, 0.5) in kept
    assert len(kept) == 2


def test_detect_hollow_rect():
    # 与 (120,48) 滑网对齐的空心按钮
    data = _hollow_rect(240, 160, (60, 48, 120, 48), border=4)
    regions = sp.detect_shapes(data, 240, 160)
    assert regions, "应至少检出一个矩形候选"
    best = max(regions, key=lambda r: sp._iou(
        (r.x, r.y, r.w, r.h), (60, 48, 120, 48)))
    iou = sp._iou((best.x, best.y, best.w, best.h), (60, 48, 120, 48))
    assert iou >= 0.5
    assert best.score > 0


def test_blank_screen_no_shapes():
    data = _solid(240, 160)
    assert sp.detect_shapes(data, 240, 160) == []


def test_coordinate_scale_to_native():
    data = _hollow_rect(240, 160, (60, 48, 120, 48), border=4)
    regions = sp.detect_shapes(data, 240, 160,
                               native_w=480, native_h=320)
    assert regions
    best = max(regions, key=lambda r: sp._iou(
        (r.x, r.y, r.w, r.h), (120, 96, 240, 96)))
    assert best.x >= 100 and best.y >= 80        # 2x 缩放到物理像素


def test_origin_offset():
    data = _hollow_rect(240, 160, (60, 48, 120, 48), border=4)
    regions = sp.detect_shapes(data, 240, 160,
                               origin_x=-1920, origin_y=0)
    assert regions
    assert regions[0].x < 0                       # 副屏负坐标保留
