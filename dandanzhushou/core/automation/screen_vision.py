# -*- coding: utf-8 -*-
"""屏幕实时识别与语义定位（Windows 自带 OCR，零第三方依赖）。

为什么用 Windows.Media.Ocr：
- 它是 Windows 10/11 系统自带组件，识别在**独立的 powershell 进程**中
  进行，结束即退、内存立即回收，不向 Python 进程内加载任何模型，
  单次调用工作集几十 MB 且不驻留——在内置离线 AI 模式下，8GB 内存
  机器也能流畅进行屏幕识别；
- 支持中文（zh-Hans）与英文等语言，返回每一行/每个词的文字与包围框；
- 完全离线、无需安装任何软件或语言运行库。

隐私边界（合规设计）：
- 截屏与识别**全程在本机完成**，截图只写临时 BMP，识别后立即删除，
  本模块从不访问网络、从不保存图像；
- 对外只产出「文字 + 坐标」。即便用户启用了外部 AI，发送出去的也仅
  是识别后的文字，屏幕图像永远不会离开本机；
- 是否读取屏幕由用户在设置中显式授权（screen_vision_enabled）。

坐标：返回值一律换算为**虚拟桌面原生物理像素**（含多显示器负坐标，
与 input_ops 的 SendInput 坐标系一致）。

中文按单字切词、行文本带空格（如 "登 录"），匹配时统一走 _key()
归一化（去空白/标点、大小写折叠），并在同行内按连续词扫描，因此
可以定位 "登录"、"Sign in" 这类跨词目标。
"""
from __future__ import annotations

import base64
import difflib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
import uuid
from dataclasses import dataclass, field

from dandanzhushou.core.automation import input_ops

# 2K/4K 屏先缩到该宽度再 OCR：内存与速度的平衡点（1600×900×4≈5.5MB）
MAX_OCR_WIDTH = 1600
# 连续识别节流：规划后立刻执行步骤时可复用同一帧（秒级）
MIN_INTERVAL = 0.5
OCR_TIMEOUT = 30
PROBE_TIMEOUT = 10
_LANG_PREF = ("zh-Hans-CN", "zh-Hans", "zh-CN", "zh", "en-US", "en")


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------
@dataclass
class OcrWord:
    text: str
    x: int
    y: int
    w: int
    h: int
    line: int = 0

    @property
    def cx(self) -> int:
        return self.x + self.w // 2

    @property
    def cy(self) -> int:
        return self.y + self.h // 2


@dataclass
class OcrLine:
    text: str
    x: int
    y: int
    w: int
    h: int
    key: str = ""
    idx: int = 0

    @property
    def cx(self) -> int:
        return self.x + self.w // 2

    @property
    def cy(self) -> int:
        return self.y + self.h // 2


@dataclass
class OcrMatch:
    """在屏幕上定位到的文字区域（原生物理像素）。"""
    text: str
    x: int
    y: int
    w: int
    h: int
    line_text: str = ""

    @property
    def cx(self) -> int:
        return self.x + self.w // 2

    @property
    def cy(self) -> int:
        return self.y + self.h // 2


@dataclass
class ScreenInfo:
    width: int
    height: int
    origin_x: int = 0
    origin_y: int = 0
    lang: str = ""
    lines: list[OcrLine] = field(default_factory=list)
    words: list[OcrWord] = field(default_factory=list)


# ---------------------------------------------------------------------------
# 归一化与匹配
# ---------------------------------------------------------------------------
def _key(text: str) -> str:
    """归一化：NFKC + 小写折叠 + 去空白与标点（保留中英文与数字）。"""
    text = unicodedata.normalize("NFKC", text or "").casefold()
    return "".join(ch for ch in text
                   if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")


# WinRT 中文识别会把每个汉字当独立词，line.Text 里因此夹着空格
# （「蛋 蛋 自 检」）。展示与日志里直接去掉汉字之间的空格更易读。
_CJK_GAP_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")


def find_lines(info: ScreenInfo, target: str, contains: bool = True) -> list[OcrLine]:
    """返回包含（或完全等于）目标文字的行，按从上到下、从左到右排序。"""
    wanted = _key(target)
    if not wanted:
        return []
    out: list[OcrLine] = []
    for line in info.lines:
        if (wanted in line.key) if contains else (wanted == line.key):
            out.append(line)
    return out


# OCR 在小字号/低对比下偶发单字误识（如「测」→「涎」）。精确匹配失败后
# 用高阈值相似度兜底，阈值宁高勿低，避免点错目标
FUZZY_MIN_RATIO = 0.82


def find(info: ScreenInfo, target: str, occurrence: int = 1,
         contains: bool = True) -> OcrMatch | None:
    """在屏幕上定位目标文字，返回第 occurrence 个命中区域（1 起）。

    扫描单位是「同一行内连续的词」：英文 "Sign in"、中文 "登 录" 都能命中。
    精确命中失败时，以 FUZZY_MIN_RATIO 高阈值做单字容错（仅点击路径使用，
    等待/判定类不走模糊匹配，避免误判界面状态）。
    """
    wanted = _key(target)
    if not wanted:
        return None
    candidates: list[OcrMatch] = []
    for line in info.lines:
        words = [w for w in info.words if w.line == line.idx]
        keys = [_key(w.text) for w in words]
        seq = "".join(keys)
        if not seq:
            continue
        spans: list[tuple[int, int]] = []
        start = 0
        while True:
            pos = seq.find(wanted, start)
            if pos < 0:
                break
            spans.append((pos, pos + len(wanted)))
            start = pos + 1
        if not spans and (contains or seq == wanted):
            fuzzy = _fuzzy_span(seq, wanted, contains)
            if fuzzy is not None:
                spans.append(fuzzy)
        if not contains and not any(seq == seq[a:b] for a, b in spans):
            # 完全一致模式：仅当整行与目标高度相似才保留
            spans = [(a, b) for a, b in spans if (a, b) == (0, len(seq))]
        for pos, end in spans:
            touched = [words[i] for i, k in enumerate(keys)
                       if k and _span_overlaps(i, keys, pos, end)]
            if touched:
                x0 = min(w.x for w in touched)
                y0 = min(w.y for w in touched)
                x1 = max(w.x + w.w for w in touched)
                y1 = max(w.y + w.h for w in touched)
                candidates.append(OcrMatch(
                    target, x0, y0, x1 - x0, y1 - y0, line.text))
    candidates.sort(key=lambda m: (m.y, m.x))
    if occurrence < 1:
        occurrence = 1
    return candidates[occurrence - 1] if occurrence <= len(candidates) else None


def _fuzzy_span(seq: str, wanted: str, contains: bool) -> tuple[int, int] | None:
    """在一行字符序列中找与 wanted 最相似的等长子串，达到阈值则返回区间。"""
    n = len(wanted)
    if n < 2 or not seq:
        return None
    if not contains:
        ratio = difflib.SequenceMatcher(None, wanted, seq).ratio()
        return (0, len(seq)) if ratio >= FUZZY_MIN_RATIO else None
    best: tuple[float, int, int] | None = None
    # 长度允许 ±1 的浮动，覆盖 OCR 多/漏一个字的情况
    for size in (n, n - 1, n + 1):
        if size <= 0 or size > len(seq):
            continue
        for i in range(0, len(seq) - size + 1):
            ratio = difflib.SequenceMatcher(
                None, wanted, seq[i:i + size]).ratio()
            if best is None or ratio > best[0]:
                best = (ratio, i, i + size)
    if best is not None and best[0] >= FUZZY_MIN_RATIO:
        return best[1], best[2]
    return None


def _span_overlaps(word_index: int, keys: list[str], start: int, end: int) -> bool:
    cursor = sum(len(k) for k in keys[:word_index])
    return cursor < end and cursor + len(keys[word_index]) > start


# ---------------------------------------------------------------------------
# 触发判断：哪些话需要在规划前先看屏幕
# ---------------------------------------------------------------------------
_UI_VERBS = (r"双击|右键单击|右键点击|右键点|右键|单击|点击|点一下|点下|点按|"
             r"按下|选择|选中|勾选|取消勾选|拖到?拽?|滚动|滚轮|找到|定位到?")
_UI_NOUNS = r"按钮|菜单|图标|复选框|单选框|标签页|页签|输入框|对话框|弹窗|窗口里|工具栏"
_CONTEXT_WORDS = r"屏幕|界面|画面|当前页|这个窗口|该窗口|桌面"


def needs_screen_context(text: str) -> bool:
    """启发式：用户是否在描述「当前屏幕上」的操作（供 AI 规划前决定是否 OCR）。"""
    if re.search(_CONTEXT_WORDS, text):
        return True
    if re.search(_UI_NOUNS, text) and re.search(_UI_VERBS, text):
        return True
    if re.search(r"(看看|识别|读取|查看|检查).{0,6}(屏幕|界面|画面|当前)", text):
        return True
    return False


def describe(info: ScreenInfo, max_lines: int = 60) -> str:
    """把识别结果渲染成给 AI 的紧凑文字地图（只有文字与坐标，无图像）。"""
    lines = [
        "当前屏幕识别结果（由 Windows 自带 OCR 在本机离线完成；"
        "坐标为屏幕物理像素；屏幕图像未离开本机）：",
        f"屏幕 {info.width}×{info.height}，识别语言 {info.lang or '默认'}，"
        f"共 {len(info.lines)} 行文字（从上到下）：",
    ]
    for i, line in enumerate(info.lines[:max_lines], 1):
        text = line.text.strip()
        if len(text) > 40:
            text = text[:40] + "…"
        lines.append(f"{i}) [中心x={line.cx}, 中心y={line.cy}] {text}")
    if len(info.lines) > max_lines:
        lines.append(f"（其余 {len(info.lines) - max_lines} 行已省略）")
    lines.append(
        "定位规则：用户要点击/等待的目标若能在上面文字中找到，必须使用 "
        "screen_click_text / screen_wait_text 步骤，text 填屏幕原文，"
        "运行时会重新识别定位，不要照抄这里的坐标；"
        "仅当目标是无文字的图标/图片/空白区域时才用绝对坐标键鼠步骤。")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 截屏 -> BMP 临时文件
# ---------------------------------------------------------------------------
def _write_bmp(path: str, width: int, height: int, bgra: bytes) -> None:
    """32bpp BI_RGB 自上而下 BMP（BGRA 字节序与 BMP 像素布局一致）。"""
    row_size = width * 4
    pixel = bgra
    info_header_size = 40
    file_header_size = 14
    bitmap_offset = file_header_size + info_header_size
    import struct

    with open(path, "wb") as f:
        f.write(b"BM")
        f.write(struct.pack("<IHHI",
                            bitmap_offset + len(pixel), 0, 0, bitmap_offset))
        f.write(struct.pack("<IiiHHIIiiII", info_header_size,
                            width, -height, 1, 32, 0, len(pixel),
                            2835, 2835, 0, 0))
        f.write(pixel)


# ---------------------------------------------------------------------------
# PowerShell / WinRT OCR
# ---------------------------------------------------------------------------
# 探测可用识别语言（输出逗号分隔的 LanguageTag 列表）
_PS_PROBE = (
    "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
    "[Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime]|Out-Null;"
    "([Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages|"
    "ForEach-Object{$_.LanguageTag}) -join ','"
)

# 识别脚本：参数在生成时以单引号安全嵌入（路径由本模块用 uuid 生成）。
# 输出每行文字与逐词框（中文逐字、英文逐词）的压缩 JSON。
_PS_OCR_TEMPLATE = r"""
[Console]::OutputEncoding=[Text.Encoding]::UTF8
$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric=([System.WindowsRuntimeSystemExtensions].GetMethods()|Where-Object{
 $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
 $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'})[0]
function Await($op,$rt){
 $m=$asTaskGeneric.MakeGenericMethod($rt)
 $t=$m.Invoke($null,@($op));$t.Wait(-1)|Out-Null;$t.Result}
$tFile=[Windows.Storage.StorageFile,Windows.Storage,ContentType=WindowsRuntime]
$tStream=[Windows.Storage.Streams.IRandomAccessStream,Windows.Storage.Streams,ContentType=WindowsRuntime]
$tDecoder=[Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics.Imaging,ContentType=WindowsRuntime]
$tBitmap=[Windows.Graphics.Imaging.SoftwareBitmap,Windows.Graphics.Imaging,ContentType=WindowsRuntime]
$tOcrResult=[Windows.Media.Ocr.OcrResult,Windows.Foundation,ContentType=WindowsRuntime]
$tEngine=[Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime]
# 必须先显式加载 Globalization 程序集，否则 New-Object 找不到 Language 类型
[Windows.Globalization.Language,Windows.Foundation,ContentType=WindowsRuntime]|Out-Null
$path='__IMG__'
$langTag='__LANG__'
$file=Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($path)) $tFile
$stream=Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) $tStream
$decoder=Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) $tDecoder
$bmp=Await ($decoder.GetSoftwareBitmapAsync()) $tBitmap
$lang=New-Object Windows.Globalization.Language($langTag)
$engine=$tEngine::TryCreateFromLanguage($lang)
if($null -eq $engine){$engine=$tEngine::TryCreateFromUserProfileLanguages()}
if($null -eq $engine){Write-Output '{"error":"no-engine"}';exit 2}
$result=Await ($engine.RecognizeAsync($bmp)) $tOcrResult
$out=@()
foreach($line in $result.Lines){
 $words=@()
 foreach($w in $line.Words){
  $r=$w.BoundingRect
  $words+=[pscustomobject]@{t=$w.Text;x=[int]$r.X;y=[int]$r.Y;w=[int]$r.Width;h=[int]$r.Height}}
 $out+=[pscustomobject]@{text=$line.Text;words=$words}}
ConvertTo-Json -InputObject @($out) -Depth 6 -Compress
"""


def _decode_console_text(data: bytes) -> str:
    """stderr 按 UTF-8 → GBK 依次尝试解码（中文 Windows 的 PowerShell
    错误输出用本地代码页 GBK，硬按 UTF-8 会得到乱码），失败再宽松替换。"""
    for enc in ("utf-8", "gbk"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def _run_powershell(command: str, timeout: float) -> str:
    """执行一段 PS 命令（UTF-16LE EncodedCommand，无窗口、不落脚本文件）。"""
    if not _powershell_available():
        raise RuntimeError("未找到 Windows PowerShell（系统组件 powershell.exe）")
    encoded = base64.b64encode(command.encode("utf-16-le")).decode("ascii")
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = 0
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive",
         "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
        capture_output=True, timeout=timeout,
        startupinfo=startup, creationflags=0x08000000)  # CREATE_NO_WINDOW
    if proc.returncode != 0:
        err = _decode_console_text((proc.stderr or b"")).strip()[:200]
        raise RuntimeError(f"屏幕识别组件调用失败（{proc.returncode}）：{err}")
    return proc.stdout.decode("utf-8", "replace")


def _powershell_available() -> bool:
    if sys.platform != "win32":
        return False
    found = os.path.join(os.environ.get("WINDIR", r"C:\Windows"),
                         "System32", "WindowsPowerShell", "v1.0",
                         "powershell.exe")
    return os.path.exists(found)


_languages: list[str] | None = None


def available_languages() -> list[str]:
    """系统已安装的 OCR 语言标签（探测成功一次后缓存）。"""
    global _languages
    if _languages is not None:
        return _languages
    try:
        out = _run_powershell(_PS_PROBE, PROBE_TIMEOUT)
        _languages = [t.strip() for t in out.replace("\r", "").split(",") if t.strip()]
    except Exception:  # noqa: BLE001 - 任何探测失败都视为本次不可用
        # 探测失败不写负缓存：临时故障（进程启动失败/超时）若被永久钉死，
        # 之后所有识别都会报「未检测到 OCR 语言组件」，即使系统一切正常。
        # 返回空列表、下次调用重试。
        return []
    return _languages


def is_available() -> bool:
    return sys.platform == "win32" and bool(available_languages())


def reset_cache() -> None:
    """清除语言探测结果与最近一帧（设置变更/语言包安装后调用）。"""
    global _languages
    _languages = None
    _cache["ts"] = 0.0
    _cache["info"] = None


def _pick_language() -> str:
    langs = available_languages()
    for pref in _LANG_PREF:
        for tag in langs:
            if tag.lower().startswith(pref.lower()):
                return tag
    return langs[0] if langs else ""


def _parse_ocr_json(raw: str, info_w: int, info_h: int,
                    native_w: int, native_h: int,
                    ox: int, oy: int, lang: str) -> ScreenInfo:
    start_obj, end_obj = raw.find("["), raw.rfind("]")
    if start_obj < 0:
        start_obj, end_obj = raw.find("{"), raw.rfind("}")
    if start_obj < 0 or end_obj <= start_obj:
        raise RuntimeError("屏幕识别组件未返回有效结果")
    data = json.loads(raw[start_obj:end_obj + 1])
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        raise RuntimeError("屏幕识别结果格式异常")

    sx = native_w / info_w if info_w else 1.0
    sy = native_h / info_h if info_h else 1.0
    info = ScreenInfo(width=native_w, height=native_h,
                      origin_x=ox, origin_y=oy, lang=lang)
    for item in data:
        if not isinstance(item, dict):
            continue
        words_raw = item.get("words") or []
        words: list[OcrWord] = []
        for wd in words_raw:
            try:
                x = ox + int(round(float(wd["x"]) * sx))
                y = oy + int(round(float(wd["y"]) * sy))
                w = max(1, int(round(float(wd["w"]) * sx)))
                h = max(1, int(round(float(wd["h"]) * sy)))
            except (KeyError, TypeError, ValueError):
                continue
            t = str(wd.get("t", "")).strip()
            if t:
                words.append(OcrWord(t, x, y, w, h))
        if not words:
            continue
        text = str(item.get("text", "") or " ".join(w.text for w in words)).strip()
        text = _CJK_GAP_RE.sub("", text)
        line_idx = len(info.lines)
        for w in words:
            w.line = line_idx
        line = OcrLine(text=text, idx=line_idx,
                       x=min(w.x for w in words), y=min(w.y for w in words),
                       w=max(w.x + w.w for w in words) - min(w.x for w in words),
                       h=max(w.y + w.h for w in words) - min(w.y for w in words),
                       key=_key(text))
        info.lines.append(line)
        info.words.extend(words)
    return info


# ---------------------------------------------------------------------------
# 自窗口遮蔽：蛋蛋自己的界面不参与 OCR
# ---------------------------------------------------------------------------
def _visible_subrects(
        rect: tuple[int, int, int, int],
        occluders: list[tuple[int, int, int, int]]) -> list[tuple[int, int, int, int]]:
    """矩形 rect 减去 occluders（盖在它上面的可见窗口）后的剩余子矩形。

    窗口矩形 ≠ 屏幕上实际可见区域：蛋蛋被记事本盖住的部分，截图像素
    是记事本的内容。若按整窗矩形涂黑，会误伤遮挡者的文字。必须做
    矩形差集，只涂真正属于本进程窗口的可见部分。
    """
    left, top, right, bottom = rect
    pieces = [(left, top, right, bottom)]
    for ol, ot, orr, ob in occluders:
        if orr <= ol or ob <= ot:
            continue
        nxt: list[tuple[int, int, int, int]] = []
        for l, t, r, b in pieces:
            il, it = max(l, ol), max(t, ot)
            ir, ib = min(r, orr), min(b, ob)
            if ir <= il or ib <= it:          # 不相交，整块保留
                nxt.append((l, t, r, b))
                continue
            if t < it:
                nxt.append((l, t, r, it))     # 交叠区上方的条带
            if ib < b:
                nxt.append((l, ib, r, b))     # 交叠区下方的条带
            if l < il:
                nxt.append((l, it, il, ib))   # 交叠区左侧的条带
            if ir < r:
                nxt.append((ir, it, r, ib))   # 交叠区右侧的条带
        pieces = nxt
        if not pieces:
            break
    return pieces


def _occluder_decision(cloaked: int, ex_style: int,
                       layered: tuple[int, int] | None) -> bool:
    """纯逻辑：窗口是否真的在屏幕上渲染像素（可作遮挡者）。

    桌面上常驻若干「占着全屏矩形却不画内容」的窗口——UWP 挂起后的
    cloaked 幽灵壳（CoreWindow/ApplicationFrameWindow，DWM 不渲染），
    自动化/截图工具的点击穿透合成 overlay（WS_EX_LAYERED|WS_EX_TRANSPARENT
    且经 DirectComposition 绘制、GetLayeredWindowAttributes 读不到属性，
    如 TraeComputerUseMaskWindow 全屏遮罩），以及 alpha=0 的隐形分层
    窗口。把它们当遮挡者，会把蛋蛋的可见差集错扣成空、遮蔽全盘失效
    （self-match 复发）。无法判断时保守视为遮挡者（多遮宁亏于漏遮）。
    """
    if cloaked:
        return False
    WS_EX_TRANSPARENT, WS_EX_LAYERED, LWA_ALPHA = 0x20, 0x80000, 0x1
    if ex_style & WS_EX_LAYERED:
        if layered is not None:
            flags, alpha = layered
            return not (flags & LWA_ALPHA and alpha == 0)
        if ex_style & WS_EX_TRANSPARENT:
            return False  # 点击穿透的合成 overlay：像素来自它下面的窗口
    return True


def _occludes(hwnd: int) -> bool:
    """:func:`_occluder_decision` 的 Win32 取数薄封装（失败保守视为遮挡）。"""
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        cloaked = wintypes.DWORD(0)
        ctypes.windll.dwmapi.DwmGetWindowAttribute(
            hwnd, 14, ctypes.byref(cloaked), 4)  # DWMWA_CLOAKED
        ex = user32.GetWindowLongW(hwnd, -20)    # GWL_EXSTYLE
        layered: tuple[int, int] | None = None
        if ex & 0x80000:  # WS_EX_LAYERED
            key, alpha, flags = (wintypes.DWORD(), wintypes.DWORD(),
                                 wintypes.DWORD())
            if user32.GetLayeredWindowAttributes(
                    hwnd, ctypes.byref(key), ctypes.byref(alpha),
                    ctypes.byref(flags)):
                layered = (flags.value, alpha.value)
        return _occluder_decision(cloaked.value, ex, layered)
    except Exception:  # noqa: BLE001 - 判定失败按遮挡处理，维持旧行为
        return True


def _own_window_rects() -> list[tuple[int, int, int, int]]:
    """当前进程所有可见顶层窗口的**实际可见**子矩形（失败返回空表）。

    蛋蛋的步骤列表与日志面板会回显任务文字（如「键盘输入文本：视觉
    自检文本 hello」），若参与 OCR，「识别屏幕文字并点击」就会命中
    自己的界面，把蛋蛋窗口带到前台盖住目标应用（self-match）。视觉
    步骤面向的是**其他**应用，因此把本进程窗口整体从识别结果中排除。

    EnumWindows 按 z 序自顶向下返回；对本进程窗口，取其与所有更高
    层**实际渲染像素**窗口的矩形差集——只有差集部分才是截图中真正
    属于蛋蛋的像素（见 _visible_subrects 与 _occluder_decision）。
    """
    if sys.platform != "win32":
        return []
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        # z 序自顶向下的全部可见顶层窗口矩形，及各自是否真渲染像素
        z_rects: list[tuple[int, int, int, int]] = []
        z_occ: list[bool] = []
        mine: list[tuple[int, int, int, int]] = []
        proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND,
                                   wintypes.LPARAM)

        def _on_window(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            rc = wintypes.RECT()
            if not user32.GetWindowRect(hwnd, ctypes.byref(rc)):
                return True
            if rc.right - rc.left < 1 or rc.bottom - rc.top < 1:
                return True
            rect = (rc.left, rc.top, rc.right, rc.bottom)
            z_rects.append(rect)
            z_occ.append(_occludes(hwnd))
            if pid.value == os.getpid():
                mine.append(rect)
            return True

        cb = proto(_on_window)
        user32.EnumWindows(cb, 0)

        out: list[tuple[int, int, int, int]] = []
        for rect in mine:
            first = z_rects.index(rect)
            occluders = [r for r, oc in zip(z_rects[:first], z_occ[:first])
                         if oc]
            out.extend(_visible_subrects(rect, occluders))
        return out
    except Exception:  # noqa: BLE001 - 枚举失败只影响遮蔽，不阻断识别
        return []


def _mask_own_windows(bgra: bytes, iw: int, ih: int, nw: int, nh: int,
                      ox: int, oy: int,
                      rects: list[tuple[int, int, int, int]]) -> bytes:
    """把本进程窗口区域在截图缓冲中涂黑（不透明黑，OCR 读不出文字）。

    窗口矩形是原生物理像素，按截图缩放比例换算并裁剪到图像边界；
    最小化窗口的 (-32000) 坐标会被裁剪逻辑自然跳过。
    """
    if not rects or iw <= 0 or ih <= 0 or nw <= 0 or nh <= 0:
        return bgra
    sx, sy = iw / nw, ih / nh
    buf = bytearray(bgra)
    for left, top, right, bottom in rects:
        x0 = max(0, round((left - ox) * sx))
        y0 = max(0, round((top - oy) * sy))
        x1 = min(iw, round((right - ox) * sx))
        y1 = min(ih, round((bottom - oy) * sy))
        if x1 <= x0 or y1 <= y0:
            continue
        row = b"\x00\x00\x00\xff" * (x1 - x0)
        for y in range(y0, y1):
            start = (y * iw + x0) * 4
            buf[start:start + len(row)] = row
    return bytes(buf)


# ---------------------------------------------------------------------------
# 对外主入口
# ---------------------------------------------------------------------------
_cache: dict[str, object] = {"ts": 0.0, "info": None}


def _cleanup_stale_bmps(max_age_s: float = 3600.0) -> None:
    """清理历史遗留的 OCR 临时 BMP（进程崩溃/断电时 finally 未能删除，
    每张 5~20MB 会在临时目录里无限堆积）。只动超过 max_age_s 的旧文件，
    不会碰正在识别中的文件。"""
    tmp = tempfile.gettempdir()
    now = time.time()
    try:
        names = os.listdir(tmp)
    except OSError:
        return
    for name in names:
        if not (name.startswith("ddzs_ocr_") and name.endswith(".bmp")):
            continue
        path = os.path.join(tmp, name)
        try:
            if now - os.path.getmtime(path) > max_age_s:
                os.remove(path)
        except OSError:
            continue


def recognize(force: bool = False) -> ScreenInfo:
    """截取当前屏幕并 OCR，返回 ScreenInfo。

    - 默认 0.5s 内的连续调用复用同一帧（节流，避免轮询时频繁拉起进程）；
    - 不可用（非 Windows / 无 OCR 组件）时抛 RuntimeError，由上层提示用户。
    """
    now = time.monotonic()
    if not force and isinstance(_cache["info"], ScreenInfo) \
            and now - float(_cache["ts"]) < MIN_INTERVAL:
        return _cache["info"]  # type: ignore[return-value]
    if sys.platform != "win32":
        raise RuntimeError("屏幕识别仅支持 Windows 10/11")
    lang = _pick_language()
    if not lang:
        raise RuntimeError(
            "未检测到 Windows 自带 OCR 语言组件。请在「Windows 设置 → 时间和语言 → "
            "语言」中添加中文（简体）或英文语言后重试；屏幕图像仍可通过"
            "「整屏截图留证」步骤保存。")

    nw, nh, iw, ih, bgra = input_ops.capture_bgra(MAX_OCR_WIDTH)
    ox, oy = input_ops._metrics()[0:2]
    # 先把蛋蛋自己的窗口涂黑再 OCR：步骤列表/日志面板会回显任务文字，
    # 不遮蔽会让视觉步骤命中自己的界面（self-match，见 _own_window_rects）
    bgra = _mask_own_windows(bgra, iw, ih, nw, nh, ox, oy,
                             _own_window_rects())
    _cleanup_stale_bmps()
    bmp_path = os.path.join(tempfile.gettempdir(), f"ddzs_ocr_{uuid.uuid4().hex}.bmp")
    try:
        _write_bmp(bmp_path, iw, ih, bgra)
        del bgra  # 显式释放大块缓冲（8GB 内存友好）
        script = (_PS_OCR_TEMPLATE
                  .replace("__IMG__", bmp_path.replace("'", "''"))
                  .replace("__LANG__", lang.replace("'", "''")))
        raw = _run_powershell(script, OCR_TIMEOUT)
        info = _parse_ocr_json(raw, iw, ih, nw, nh, ox, oy, lang)
    finally:
        try:
            os.remove(bmp_path)
        except OSError:
            pass
    # 时间戳在识别完成后写入：OCR 本身耗时 1~2s，从调用前计时会让帧秒过期
    _cache["ts"] = time.monotonic()
    _cache["info"] = info
    return info


def build_screen_context(max_lines: int = 60) -> str | None:
    """规划前调用：识别当前屏幕并生成给 AI 的文字上下文；失败返回 None。"""
    try:
        info = recognize()
    except Exception:  # noqa: BLE001 - 识别失败不应阻断对话，降级为无图规划
        return None
    if not info.lines:
        return None
    return describe(info, max_lines=max_lines)
