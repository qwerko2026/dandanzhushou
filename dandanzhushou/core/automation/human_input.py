# -*- coding: utf-8 -*-
"""拟人化输入层：在硬件级原语（input_ops）之上模拟真人操作特征。

为什么需要这一层
------------------
普通自动化脚本的鼠标是「瞬间瞬移」到目标点、按键间隔恒定 5ms，这类轨迹
在任何行为分析面前都与人类相去甚远。本层在**不改变 SendInput 硬件级
事件本质**的前提下，为动作叠加人类的运动学与节奏特征：

- 鼠标移动：三次贝塞尔曲线（手部运动天然是弧形而非直线）+ smoothstep
  缓动（起步/收尾慢、中段快）+ 轨迹高斯微抖 + 长距离过冲后小幅回拉；
- 鼠标点击：先移动、悬停片刻、按下后保持数十毫秒再抬起，双击间隔随机；
- 键盘输入：逐字符发送，拉丁字符与中文使用不同的节奏区间，逗号/句号后
  有「读完再继续」的停顿。

设计约束
--------
- **不模拟错字与退格纠错**：拟人以「像人」为目标，但不能牺牲操作成功率；
- 故障保险（鼠标甩到左上角急停）、多屏负坐标归一化全部复用 input_ops；
- 所有副作用（SendInput / sleep / 取光标位置）都经由 input_ops 模块函数，
  测试时替换这些薄封装即可在**不真实移动鼠标**的前提下验证轨迹数学性质。
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass

from dandanzhushou.core.automation import input_ops

# CJK 统一表意文字与常见全角标点区间（输入节奏明显慢于拉丁字符）
_CJK_RANGES = ((0x2E80, 0x9FFF), (0xFF00, 0xFFEF), (0x3000, 0x303F))
# 落在这些字符之后时，模拟人类读完半句话的额外停顿
_PAUSE_AFTER = set("，。,.！!？?；;：:、\n")
# 超过该像素距离的移动才启用「过冲—回拉」（短距离人类也能一次到位）
_OVERSHOOT_MIN_DIST = 250.0


@dataclass
class HumanBehaviorConfig:
    """拟人行为参数（区间单位均为毫秒）。

    所有随机量都从这里取值，便于在设置页调节节奏快慢，也便于测试时
    传入固定随机种子得到可复现的轨迹。
    """

    enabled: bool = True                  # False 时调用方退化为瞬移原语
    move_min_ms: int = 120                # 移动总时长下限
    move_max_ms: int = 340                # 移动总时长上限
    step_ms: int = 16                     # 轨迹事件步进（约 60Hz 回报率）
    jitter_px: float = 1.6                # 轨迹横向高斯抖动标准差（像素）
    overshoot: bool = True                # 长距离移动末端过冲后回拉
    overshoot_px: tuple[float, float] = (8.0, 22.0)
    hover_ms: tuple[int, int] = (60, 160)     # 到位后到按下前的悬停
    hold_ms: tuple[int, int] = (40, 120)      # 按下保持时长
    click_gap_ms: tuple[int, int] = (90, 190)  # 两次点击之间的间隔
    key_down_ms: tuple[int, int] = (15, 45)    # 单次按键按下到抬起
    latin_delay_ms: tuple[int, int] = (55, 160)
    cjk_delay_ms: tuple[int, int] = (120, 260)
    punct_pause_ms: tuple[int, int] = (180, 420)
    seed: int | None = None               # 固定后轨迹可复现（测试用）


# 模块级当前配置（由设置页在应用启动/保存设置时更新）
_config = HumanBehaviorConfig()


def configure(cfg: HumanBehaviorConfig | None = None, **kwargs) -> None:
    """更新全局拟人配置；传入 None 时仅用关键字参数覆盖当前配置。"""
    global _config
    base = _config if cfg is None else cfg
    if kwargs:
        _config = HumanBehaviorConfig(**{**base.__dict__, **kwargs})
    else:
        _config = base


def get_config() -> HumanBehaviorConfig:
    return _config


def _rng(cfg: HumanBehaviorConfig) -> random.Random:
    return random.Random(cfg.seed)


# ---------------------------------------------------------------------------
# 轨迹数学（纯函数，便于单测）
# ---------------------------------------------------------------------------
def _bezier(t: float, p0: complex, p1: complex,
            p2: complex, p3: complex) -> complex:
    """三次贝塞尔曲线在参数 t 处的点（用复数表示二维向量）。"""
    mt = 1.0 - t
    return (mt ** 3 * p0 + 3.0 * mt ** 2 * t * p1
            + 3.0 * mt * t ** 2 * p2 + t ** 3 * p3)


def _smoothstep(t: float) -> float:
    """smoothstep 缓动：起停速度为零，中段最快，模拟人手加减速。"""
    return t * t * (3.0 - 2.0 * t)


def _segment(p0: complex, p3: complex, duration_ms: int,
             cfg: HumanBehaviorConfig, rng: random.Random,
             *, jitter_scale: float = 1.0) -> list[tuple[float, float]]:
    """生成单段贝塞尔轨迹点（含起点，不含终点修正）。

    控制点在起终点连线的垂直方向偏移，偏移量约为距离的 12%~32%，
    使轨迹呈自然弧形；轨迹中部叠加 sin 包络的高斯横向抖动。
    """
    direction = p3 - p0
    dist = abs(direction)
    # 垂直单位向量（距离为 0 时不需要控制点偏移）
    perp = complex(-direction.imag, direction.real) / dist if dist else 0j
    bend = dist * rng.uniform(0.12, 0.32)
    side = 1.0 if rng.random() < 0.5 else -1.0
    p1 = p0 + direction * rng.uniform(0.22, 0.40) \
        + perp * bend * side * rng.uniform(0.6, 1.0)
    p2 = p0 + direction * rng.uniform(0.60, 0.78) \
        + perp * bend * side * rng.uniform(0.6, 1.0)

    steps = max(2, int(duration_ms / max(1, cfg.step_ms)))
    pts: list[tuple[float, float]] = []
    for i in range(steps):
        t = i / steps
        u = _smoothstep(t)
        point = _bezier(u, p0, p1, p2, p3)
        # 抖动在轨迹中段最大、起终点趋零（sin 包络），避免偏离端点
        if cfg.jitter_px and dist:
            amp = cfg.jitter_px * math.sin(math.pi * u) * jitter_scale
            point += perp * rng.gauss(0.0, amp)
        pts.append((point.real, point.imag))
    # 终点必须精确：最后一帧去掉全部抖动，直接落在目标点
    pts.append((p3.real, p3.imag))
    return pts


def plan_path(start: tuple[float, float], goal: tuple[float, float],
              cfg: HumanBehaviorConfig | None = None) -> list[tuple[float, float]]:
    """规划从 start 到 goal 的完整拟人轨迹（像素浮点坐标）。

    长距离时拆为「过冲点 → 回拉到目标」两段；返回逐帧坐标列表，
    首点为起点、末点保证与目标完全一致。
    """
    cfg = cfg or _config
    rng = _rng(cfg)
    p0 = complex(*start)
    p3 = complex(*goal)
    dist = abs(p3 - p0)
    duration = int(min(cfg.move_max_ms,
                       max(cfg.move_min_ms, dist * 0.55)))
    if not cfg.overshoot or dist < _OVERSHOOT_MIN_DIST:
        return _segment(p0, p3, duration, cfg, rng)

    # 过冲点：沿运动方向越过目标 8~22px
    over = rng.uniform(*cfg.overshoot_px)
    over_pt = p3 + (p3 - p0) / dist * over
    first = _segment(p0, over_pt, duration, cfg, rng)
    # 回拉段更短更慢（人类发现过头后小心修正）
    back = _segment(over_pt, p3, rng.randint(90, 150), cfg, rng,
                    jitter_scale=0.5)
    return first + back[1:]


# ---------------------------------------------------------------------------
# 动作执行
# ---------------------------------------------------------------------------
def _emit_move(x: float, y: float) -> None:
    """发送一个绝对移动事件（浮点像素 -> 归一化坐标）。"""
    nx, ny = input_ops._normalize(int(round(x)), int(round(y)))  # noqa: SLF001
    input_ops._send_inputs([input_ops._mouse_input(  # noqa: SLF001
        input_ops.MOUSEEVENTF_MOVE | input_ops.MOUSEEVENTF_ABSOLUTE
        | input_ops.MOUSEEVENTF_VIRTUALDESK, nx=nx, ny=ny)])


def human_move_to(x: int, y: int,
                  cfg: HumanBehaviorConfig | None = None) -> str:
    """沿拟人轨迹移动鼠标到 (x, y)。"""
    input_ops._require_windows()      # noqa: SLF001
    input_ops._failsafe_check()       # noqa: SLF001
    cfg = cfg or _config
    sx, sy = input_ops._get_cursor()  # noqa: SLF001
    path = plan_path((sx, sy), (int(x), int(y)), cfg)
    step_seconds = max(1, cfg.step_ms) / 1000.0
    for px, py in path:
        input_ops._failsafe_check()   # noqa: SLF001
        _emit_move(px, py)
        input_ops._sleep(step_seconds)  # noqa: SLF001
    return f"鼠标已拟人移动到 ({x}, {y})"


def human_click(x: int | None = None, y: int | None = None,
                button: str = "left", clicks: int = 1,
                cfg: HumanBehaviorConfig | None = None) -> str:
    """拟人点击：移动 -> 悬停 -> 按下保持 -> 抬起；双击间隔随机。"""
    input_ops._require_windows()      # noqa: SLF001
    cfg = cfg or _config
    rng = _rng(cfg)
    button = (button or "left").strip().lower()
    if button not in input_ops._BUTTON_DOWN:  # noqa: SLF001
        raise ValueError(f"不支持的鼠标按键：{button}（可选 left/right/middle）")
    clicks = max(1, min(10, int(clicks)))
    if x is not None and y is not None and str(x) != "" and str(y) != "":
        human_move_to(int(x), int(y), cfg)
    input_ops._sleep(rng.uniform(*cfg.hover_ms) / 1000.0)  # noqa: SLF001
    input_ops._failsafe_check()       # noqa: SLF001
    for i in range(clicks):
        input_ops._send_inputs(  # noqa: SLF001
            [input_ops._mouse_input(input_ops._BUTTON_DOWN[button])])
        input_ops._sleep(rng.uniform(*cfg.hold_ms) / 1000.0)  # noqa: SLF001
        input_ops._send_inputs(  # noqa: SLF001
            [input_ops._mouse_input(input_ops._BUTTON_UP[button])])
        if i < clicks - 1:
            input_ops._sleep(  # noqa: SLF001
                rng.uniform(*cfg.click_gap_ms) / 1000.0)
        input_ops._failsafe_check()   # noqa: SLF001
    input_ops._sleep()                # noqa: SLF001
    pos = input_ops._get_cursor()     # noqa: SLF001
    return f"已在 {pos} 拟人{button}键点击 {clicks} 次"


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return any(lo <= code <= hi for lo, hi in _CJK_RANGES)


def human_type_text(text: str,
                    cfg: HumanBehaviorConfig | None = None) -> str:
    """拟人逐字键入：节奏随机、标点后停顿、支持中文（Unicode 注入）。"""
    input_ops._require_windows()      # noqa: SLF001
    if not text:
        raise ValueError("要输入的文本不能为空")
    cfg = cfg or _config
    rng = _rng(cfg)
    input_ops._failsafe_check()       # noqa: SLF001
    typed = 0
    for idx, ch in enumerate(text):
        if idx % 25 == 0:
            input_ops._failsafe_check()  # noqa: SLF001
        if ch == "\n":
            input_ops._tap_vk(0x0D)    # noqa: SLF001
        elif ch == "\t":
            input_ops._tap_vk(0x09)    # noqa: SLF001
        else:
            code = ord(ch)
            input_ops._send_inputs(  # noqa: SLF001
                [input_ops._keyboard_input(  # noqa: SLF001
                    scan=code, flags=input_ops.KEYEVENTF_UNICODE)])
            input_ops._sleep(  # noqa: SLF001
                rng.uniform(*cfg.key_down_ms) / 1000.0)
            input_ops._send_inputs(  # noqa: SLF001
                [input_ops._keyboard_input(  # noqa: SLF001
                    scan=code,
                    flags=input_ops.KEYEVENTF_UNICODE | input_ops.KEYEVENTF_KEYUP)])
            typed += 1
        # 字符节奏：中文慢于拉丁；标点/换行后模拟阅读停顿
        if ch in _PAUSE_AFTER:
            delay = rng.uniform(*cfg.punct_pause_ms)
        elif _is_cjk(ch):
            delay = rng.uniform(*cfg.cjk_delay_ms)
        else:
            delay = rng.uniform(*cfg.latin_delay_ms)
        input_ops._sleep(delay / 1000.0)  # noqa: SLF001
    input_ops._sleep()                # noqa: SLF001
    return f"已拟人输入 {len(text)} 个字符"
