# -*- coding: utf-8 -*-
"""操作系统级鼠标键盘控制（Windows 优先，ctypes 直调 Win32，零第三方依赖）。

与网页模块（DOM JS 注入）不同，本模块通过 ``SendInput`` 向整个操作系统
发送**真实的**硬件级输入事件，因此可以操作任意桌面程序、游戏、模拟器以及
网页里 canvas/插件绘制的非 DOM 元素。

安全设计：
- 任务引擎仅在用户于设置中显式开启「键鼠控制」后才会调用本模块；
- 故障保险（failsafe）：任何输入动作执行前，若鼠标指针停在屏幕左上角
  (0,0) 附近（6px 内），立即抛出异常中止整个任务——用户只要把鼠标甩到
  左上角即可随时夺回控制权；
- 全部动作之间有短停顿，便于观察与介入；
- macOS/Linux 不支持，调用时给出明确错误而非静默失败。

坐标系：以屏幕**虚拟桌面**（含多显示器、负坐标）像素为准，SendInput
要求归一化到 0~65535，本模块自动换算。
"""
from __future__ import annotations

import ctypes
import sys
import time
import zlib
from ctypes import wintypes
from pathlib import Path

# ---------------------------------------------------------------------------
# Win32 常量
# ---------------------------------------------------------------------------
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

WHEEL_DELTA = 120
_COORD_MAX = 65535
_ACTION_SETTLE = 0.05          # 每个输入动作后的基础停顿
_FAILSAFE_MARGIN = 6          # 左上角安全区半径（像素）

# SM_* 系统度量索引
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79


# ---------------------------------------------------------------------------
# 结构体定义
# ---------------------------------------------------------------------------
class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD),
                ("wParamH", wintypes.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


# 常用虚拟键码（名称 -> VK）
_VK: dict[str, int] = {
    "backspace": 0x08, "back": 0x08, "tab": 0x09, "enter": 0x0D, "return": 0x0D,
    "shift": 0x10, "ctrl": 0x11, "control": 0x11, "alt": 0x12, "menu": 0x12,
    "pause": 0x13, "capslock": 0x14, "esc": 0x1B, "escape": 0x1B, "space": 0x20,
    "pageup": 0x21, "pgup": 0x21, "pagedown": 0x22, "pgdn": 0x22,
    "end": 0x23, "home": 0x24,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "insert": 0x2D, "ins": 0x2D, "delete": 0x2E, "del": 0x2E,
    "win": 0x5B, "lwin": 0x5B, "rwin": 0x5C, "sleep": 0x5F,
    "numlock": 0x90, "scrolllock": 0x91,
    "multiply": 0x6A, "add": 0x6B, "subtract": 0x6D, "decimal": 0x6E, "divide": 0x6F,
}
for _i in range(1, 25):  # F1..F24
    _VK[f"f{_i}"] = 0x70 + _i - 1

_MODIFIERS = {"ctrl": 0x11, "control": 0x11, "alt": 0x12, "shift": 0x10, "win": 0x5B}
_BUTTON_DOWN = {"left": MOUSEEVENTF_LEFTDOWN, "right": MOUSEEVENTF_RIGHTDOWN,
                "middle": MOUSEEVENTF_MIDDLEDOWN}
_BUTTON_UP = {"left": MOUSEEVENTF_LEFTUP, "right": MOUSEEVENTF_RIGHTUP,
              "middle": MOUSEEVENTF_MIDDLEUP}

# 可被测试替身替换的薄封装（生产环境即真实 API）
fail_safe = True


def _require_windows() -> None:
    if sys.platform != "win32":
        raise RuntimeError("系统级键鼠控制仅支持 Windows；当前系统为 "
                           f"{sys.platform}，请在 Windows 上使用该步骤")


def _metrics() -> tuple[int, int, int, int]:
    """返回虚拟桌面 (origin_x, origin_y, width, height)。"""
    user32 = ctypes.windll.user32
    return (user32.GetSystemMetrics(SM_XVIRTUALSCREEN),
            user32.GetSystemMetrics(SM_YVIRTUALSCREEN),
            user32.GetSystemMetrics(SM_CXVIRTUALSCREEN),
            user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))


def _get_cursor() -> tuple[int, int]:
    point = wintypes.POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(point))
    return point.x, point.y


def _send_inputs(inputs: list[_INPUT]) -> int:
    arr = (_INPUT * len(inputs))(*inputs)
    sent = ctypes.windll.user32.SendInput(len(inputs), arr, ctypes.sizeof(_INPUT))
    if sent != len(inputs):
        # 注意：windll 未开 use_last_error，get_last_error() 是陈旧值会误报；
        # WinError() 无参形式当场读真实 GetLastError
        raise ctypes.WinError()
    return sent


def _sleep(seconds: float = _ACTION_SETTLE) -> None:
    time.sleep(max(0.0, seconds))


def _failsafe_check() -> None:
    if not fail_safe:
        return
    x, y = _get_cursor()
    if abs(x) <= _FAILSAFE_MARGIN and abs(y) <= _FAILSAFE_MARGIN:
        raise RuntimeError(
            "🛑 故障保险触发：鼠标位于屏幕左上角，键鼠自动化已紧急中止。"
            "把鼠标移开左上角后重新运行任务即可继续。")


def _normalize(x: int, y: int) -> tuple[int, int]:
    """屏幕像素坐标 -> SendInput 归一化坐标（0~65535，虚拟桌面）。"""
    ox, oy, w, h = _metrics()
    if w <= 0 or h <= 0:
        raise RuntimeError("无法获取屏幕尺寸")
    nx = int((x - ox) * _COORD_MAX / (w - 1))
    ny = int((y - oy) * _COORD_MAX / (h - 1))
    return max(0, min(_COORD_MAX, nx)), max(0, min(_COORD_MAX, ny))


def _mouse_input(flags: int, data: int = 0, nx: int = 0, ny: int = 0) -> _INPUT:
    return _INPUT(INPUT_MOUSE, _INPUTUNION(mi=_MOUSEINPUT(
        dx=nx, dy=ny, mouseData=data, dwFlags=flags, time=0,
        dwExtraInfo=ctypes.pointer(ctypes.c_ulong(0)))))


# ---------------------------------------------------------------------------
# 鼠标
# ---------------------------------------------------------------------------
def move_to(x: int, y: int) -> str:
    _require_windows()
    _failsafe_check()
    nx, ny = _normalize(int(x), int(y))
    _send_inputs([_mouse_input(
        MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
        nx=nx, ny=ny)])
    _sleep()
    return f"鼠标已移动到 ({x}, {y})"


def mouse_click(x: int | None = None, y: int | None = None,
                button: str = "left", clicks: int = 1) -> str:
    _require_windows()
    button = (button or "left").strip().lower()
    if button not in _BUTTON_DOWN:
        raise ValueError(f"不支持的鼠标按键：{button}（可选 left/right/middle）")
    clicks = max(1, min(10, int(clicks)))
    if x is not None and y is not None and str(x) != "" and str(y) != "":
        move_to(int(x), int(y))
    inputs: list[_INPUT] = []
    for _ in range(clicks):
        inputs.append(_mouse_input(_BUTTON_DOWN[button]))
        inputs.append(_mouse_input(_BUTTON_UP[button]))
    _failsafe_check()
    # 双击需要在两次按下之间保留短暂间隔，逐个发送
    for i in range(0, len(inputs), 2):
        _send_inputs(inputs[i:i + 2])
        _sleep(0.08 if clicks > 1 else 0.02)
    _sleep()
    pos = _get_cursor()
    return f"已在 {pos} {button}键点击 {clicks} 次"


def mouse_drag(x1: int, y1: int, x2: int, y2: int,
               duration_ms: int = 400, button: str = "left") -> str:
    _require_windows()
    button = (button or "left").strip().lower()
    if button not in _BUTTON_DOWN:
        raise ValueError(f"不支持的鼠标按键：{button}")
    move_to(int(x1), int(y1))
    _sleep(0.1)
    _failsafe_check()
    _send_inputs([_mouse_input(_BUTTON_DOWN[button])])
    # 按下后任何一步失败（含故障保险触发）都必须在 finally 里松开按键，
    # 否则系统级左键会一直处于按下状态，用户的桌面变成「拖选地狱」
    try:
        duration = max(0.05, min(30.0, int(duration_ms) / 1000.0))
        steps = max(5, int(duration / 0.02))
        for i in range(1, steps + 1):
            ratio = i / steps
            nx, ny = _normalize(int(x1 + (x2 - x1) * ratio),
                                int(y1 + (y2 - y1) * ratio))
            _send_inputs([_mouse_input(
                MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
                nx=nx, ny=ny)])
            _sleep(duration / steps)
            _failsafe_check()
    finally:
        _send_inputs([_mouse_input(_BUTTON_UP[button])])
    _sleep()
    return f"已从 ({x1},{y1}) 拖拽到 ({x2},{y2})"


def mouse_scroll(amount: int, x: int | None = None, y: int | None = None) -> str:
    """滚动鼠标滚轮；amount 正数向上、负数向下，单位为「格」。"""
    _require_windows()
    if x is not None and y is not None and str(x) != "" and str(y) != "":
        move_to(int(x), int(y))
    amount = max(-100, min(100, int(amount)))
    if amount == 0:
        return "滚动量为 0，未执行"
    _failsafe_check()
    _send_inputs([_mouse_input(MOUSEEVENTF_WHEEL, data=amount * WHEEL_DELTA)])
    _sleep()
    return f"已滚轮{'上' if amount > 0 else '下'}滚 {abs(amount)} 格"


# ---------------------------------------------------------------------------
# 键盘
# ---------------------------------------------------------------------------
def _keyboard_input(vk: int = 0, scan: int = 0, flags: int = 0) -> _INPUT:
    return _INPUT(INPUT_KEYBOARD, _INPUTUNION(ki=_KEYBDINPUT(
        wVk=vk, wScan=scan, dwFlags=flags, time=0,
        dwExtraInfo=ctypes.pointer(ctypes.c_ulong(0)))))


def _vk_for_char(ch: str) -> tuple[int, bool]:
    """字符 -> (虚拟键码, 是否需要 Shift)。"""
    code = ctypes.windll.user32.VkKeyScanW(ord(ch))
    if code == -1:
        raise ValueError(f"无法映射字符：{ch!r}")
    return code & 0xFF, bool((code >> 8) & 1)


def _vk_for_name(name: str) -> int:
    key = name.strip().lower()
    if key in _VK:
        return _VK[key]
    if len(key) == 1:
        return _vk_for_char(key)[0]
    raise ValueError(f"未知按键：{name}（如 enter / esc / f5 / a）")


def _tap_vk(vk: int) -> None:
    _send_inputs([_keyboard_input(vk=vk, flags=KEYEVENTF_EXTENDEDKEY
                                  if vk in (0x21, 0x22, 0x23, 0x24, 0x25,
                                            0x26, 0x27, 0x28, 0x2D, 0x2E) else 0)])
    _send_inputs([_keyboard_input(vk=vk, flags=KEYEVENTF_KEYUP)])
    _sleep(0.02)


def type_text(text: str) -> str:
    """逐字符输入 Unicode 文本（与键盘布局无关，支持中文/emoji）。

    KEYEVENTF_UNICODE 的 wScan 是一个 UTF-16 码元（16 位）：超出 BMP 的
    字符（emoji 等 ord>0xFFFF）必须拆成高低代理对逐一发送，直接塞 ord
    会因 WORD 溢出抛 TypeError。
    """
    _require_windows()
    if not text:
        raise ValueError("要输入的文本不能为空")
    _failsafe_check()
    for ch in text:
        if ch == "\n":
            _tap_vk(0x0D)
            continue
        if ch == "\t":
            _tap_vk(0x09)
            continue
        code = ord(ch)
        if code > 0xFFFF:
            code -= 0x10000
            units = (0xD800 + (code >> 10), 0xDC00 + (code & 0x3FF))
        else:
            units = (code,)
        for unit in units:
            _send_inputs([_keyboard_input(scan=unit, flags=KEYEVENTF_UNICODE)])
            _send_inputs([_keyboard_input(scan=unit,
                                          flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)])
            _sleep(0.005)
    _sleep()
    n = len(text)
    return f"已输入 {n} 个字符"


def press_key(key: str) -> str:
    """按一次单个键，如 enter / esc / tab / f5 / a。"""
    _require_windows()
    _failsafe_check()
    _tap_vk(_vk_for_name(key))
    _sleep()
    return f"已按键：{key.strip()}"


def parse_hotkey(text: str) -> tuple[list[int], int]:
    """解析 'ctrl+c' / 'alt+shift+s' -> ([修饰键 VK...], 主键 VK)。"""
    parts = [p.strip().lower() for p in (text or "").split("+") if p.strip()]
    if not parts:
        raise ValueError("快捷键不能为空，例如 ctrl+c")
    modifiers: list[int] = []
    for p in parts[:-1]:
        if p not in _MODIFIERS:
            raise ValueError(f"快捷键修饰键仅支持 ctrl/alt/shift/win：{p}")
        modifiers.append(_MODIFIERS[p])
    main = parts[-1]
    main_vk = _VK.get(main)
    need_shift = False
    if main_vk is None:
        if len(main) != 1:
            raise ValueError(f"未知主键：{main}")
        main_vk, need_shift = _vk_for_char(main)
    if need_shift and 0x10 not in modifiers:
        modifiers.append(0x10)
    return modifiers, main_vk


def hotkey(text: str) -> str:
    """组合键，如 ctrl+c、alt+tab、win+d、ctrl+shift+esc。"""
    _require_windows()
    modifiers, main_vk = parse_hotkey(text)
    _failsafe_check()
    flags = KEYEVENTF_EXTENDEDKEY if main_vk in (
        0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E) else 0
    for vk in modifiers:
        _send_inputs([_keyboard_input(vk=vk)])
        _sleep(0.02)
    # 主键发送失败时也必须松开已按下的修饰键，否则 ctrl/alt/win 会卡在
    # 系统层按下状态，用户所有后续操作都被劫持
    try:
        _send_inputs([_keyboard_input(vk=main_vk, flags=flags)])
        _send_inputs([_keyboard_input(vk=main_vk, flags=flags | KEYEVENTF_KEYUP)])
        _sleep(0.02)
    finally:
        for vk in reversed(modifiers):
            _send_inputs([_keyboard_input(vk=vk, flags=KEYEVENTF_KEYUP)])
            _sleep(0.02)
    _sleep()
    return f"已发送组合键：{text.strip()}"


# ---------------------------------------------------------------------------
# 整屏截图（GDI BitBlt + 纯标准库 PNG 编码，用于键鼠操作前后留证）
# ---------------------------------------------------------------------------
def capture_bgra(max_width: int = 0) -> tuple[int, int, int, int, bytes]:
    """截取虚拟桌面，返回 ``(原生宽, 原生高, 图像宽, 图像高, BGRA)``。

    ``max_width>0`` 且屏幕物理宽度更大时，用 GDI StretchBlt(HALFTONE)
    等比缩小后再读像素——屏幕识别（OCR）时把 2K/4K 屏的输入限制在约
    1600px，内存占用约为原来的 1/4~1/6，识别速度也更快（8GB 内存优化）。
    坐标映射由调用方按原生/图像尺寸比例换算。
    """
    gdi32 = ctypes.windll.gdi32
    user32 = ctypes.windll.user32
    ox, oy, w, h = _metrics()
    iw, ih = w, h
    if max_width and w > max_width > 0:
        iw = max_width
        ih = max(1, round(h * (max_width / w)))
    screen_dc = user32.GetDC(0)
    if not screen_dc:
        # WinError 首参是错误码(int)，传中文消息会抛 TypeError
        raise OSError("无法获取屏幕 DC")
    mem_dc = gdi32.CreateCompatibleDC(screen_dc)
    bitmap = gdi32.CreateCompatibleBitmap(screen_dc, iw, ih)
    gdi32.SelectObject(mem_dc, bitmap)
    try:
        if iw == w:
            gdi32.BitBlt(mem_dc, 0, 0, w, h, screen_dc, ox, oy, 0x00CC0020)  # SRCCOPY
        else:
            # HALFTONE=4：缩小时保留文字可读性（OCR 命中率关键）
            gdi32.SetStretchBltMode(mem_dc, 4)
            gdi32.StretchBlt(mem_dc, 0, 0, iw, ih, screen_dc,
                             ox, oy, w, h, 0x00CC0020)  # SRCCOPY

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                        ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                        ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                        ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                        ("biYPelsPerMeter", wintypes.LONG),
                        ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]

        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = iw
        bmi.biHeight = -ih         # 自上而下，避免图像颠倒
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0      # BI_RGB
        buf = ctypes.create_string_buffer(iw * 4 * ih)
        rows = gdi32.GetDIBits(mem_dc, bitmap, 0, ih, buf, ctypes.byref(bmi), 0)
        if rows != ih:
            raise RuntimeError("屏幕像素读取失败")
        return w, h, iw, ih, buf.raw
    finally:
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(0, screen_dc)


def _capture_bgra() -> tuple[int, int, bytes]:
    """兼容旧调用：返回原生尺寸的 ``(宽, 高, BGRA)``。"""
    w, h, _iw, _ih, data = capture_bgra(0)
    return w, h, data


def _write_png(path: Path, width: int, height: int, bgra: bytes) -> None:
    """把 BGRA 裸数据编码为 PNG（仅用 zlib/struct，无第三方依赖）。"""
    import struct

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    # BGRA -> RGBA，并按 PNG 要求每字节行前置 filter byte
    raw = bytearray()
    stride = width * 4
    for row in range(height):
        raw.append(0)
        base = row * stride
        for col in range(width):
            i = base + col * 4
            raw.extend((bgra[i + 2], bgra[i + 1], bgra[i + 0], bgra[i + 3]))
    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
           + chunk(b"IEND", b""))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png)


def capture_screen(save_path: str = "") -> str:
    """截取整个虚拟桌面（所有显示器）并保存为 PNG。"""
    _require_windows()
    from dandanzhushou.config import EXPORT_DIR

    if not save_path:
        save_path = str(EXPORT_DIR / f"screen_{time.strftime('%Y%m%d_%H%M%S')}.png")
    w, h, bgra = _capture_bgra()
    out = Path(save_path)
    _write_png(out, w, h, bgra)
    return f"整屏截图已保存（{w}×{h}）：{out}"
