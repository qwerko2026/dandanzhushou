# -*- coding: utf-8 -*-
"""UI Automation 控件树探测（自研屏幕理解引擎的第一信息源）。

为什么需要控件树
------------------
OCR 只能回答「屏幕上有哪些字、在哪里」，回答不了「这是按钮还是普通文字、
能不能点、能不能输入」。Windows 自带的 UI Automation（UIA）以无障碍树的
形式暴露标准控件语义：ControlType、Name、包围矩形、是否可用/可聚焦。

实现方式（与 screen_vision 的 OCR 同一设计哲学）
-------------------------------------------------
- 在独立的 PowerShell 子进程里加载 .NET Framework 自带的
  UIAutomationClient/UIAutomationTypes，遍历**前台窗口**子树，用完进程即退、
  不向 Python 进程内加载任何组件；
- 启动时把进程设为 Per-Monitor-V2 DPI 感知，保证 150% 缩放等场景下
  返回的 BoundingRectangle 与 SendInput/截图同为物理像素坐标；
- 只探测当前前台窗口（而非整个桌面），元素量级通常几十到几百，毫秒级返回；
- 异常（组件缺失/被杀软拦截/超时）统一抛 RuntimeError，由融合层降级。

边界：Chromium 网页、Electron、自绘 Canvas 应用对 UIA 的暴露不完整，
这类内容由 OCR 与形状检测两源补足。
"""
from __future__ import annotations

import json
import sys
import time
from dataclasses import dataclass, field

from dandanzhushou.core.automation import screen_vision

# 探测超时：首次 Add-Type 编译可能数秒，留足余量
UIA_TIMEOUT = 20
# 单次最多保留的控件数（防止异常应用暴露巨量元素）
MAX_ELEMENTS = 300
# 面积过小/过大的矩形过滤（像素）
MIN_SIDE = 8
MAX_SIDE = 4000


@dataclass
class UiaElement:
    """UIA 控件节点（坐标为虚拟桌面物理像素）。"""

    type: str               # button/edit/checkbox/text/window ...
    name: str
    x: int
    y: int
    w: int
    h: int
    enabled: bool = True
    focusable: bool = False
    offscreen: bool = False

    @property
    def cx(self) -> int:
        return self.x + self.w // 2

    @property
    def cy(self) -> int:
        return self.y + self.h // 2


@dataclass
class UiaInfo:
    window_title: str
    elements: list[UiaElement] = field(default_factory=list)
    ts: float = 0.0


# ---------------------------------------------------------------------------
# PowerShell 脚本（C# 内联仅用于 DPI 感知与取前台窗口句柄）
# ---------------------------------------------------------------------------
_PS_UIA = r"""
[Console]::OutputEncoding=[Text.Encoding]::UTF8
$ErrorActionPreference='Stop'
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public class DdcUia {
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] public static extern bool SetProcessDpiAwarenessContext(IntPtr v);
  [DllImport("shcore.dll")] public static extern int SetProcessDpiAwareness(int v);
}
'@
# 坐标必须是物理像素：优先 Per-Monitor-V2，退回 Per-Monitor
try { [DdcUia]::SetProcessDpiAwarenessContext([IntPtr]::new(-4)) | Out-Null }
catch { try { [DdcUia]::SetProcessDpiAwareness(2) | Out-Null } catch {} }
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$uia=[System.Windows.Automation.AutomationElement]
$hwnd=[DdcUia]::GetForegroundWindow()
$scope=$uia::FromHandle($hwnd)
if($null -eq $scope){ $scope=$uia::RootElement }
$out=@()
$out+=[pscustomobject]@{t='window';n=[string]$scope.Current.Name;
 r=$scope.Current.BoundingRectangle;en=$true;kf=$false}
$items=$scope.FindAll(
 [System.Windows.Automation.TreeScope]::Descendants,
 [System.Windows.Automation.Condition]::TrueCondition)
foreach($e in $items){
 if($out.Count -ge __MAX__){ break }
 $c=$e.Current
 if($c.IsOffscreen){ continue }
 $r=$c.BoundingRectangle
 if($r.Width -lt __MINSIDE__ -or $r.Height -lt __MINSIDE__){ continue }
 if($r.Width -gt __MAXSIDE__ -or $r.Height -gt __MAXSIDE__){ continue }
 $type=$c.ControlType.ProgrammaticName -replace '^ControlType\.',''
 $name=[string]$c.Name
 if($name.Length -gt 80){ $name=$name.Substring(0,80) }
 $out+=[pscustomobject]@{t=$type;n=$name;r=$r;
  en=[bool]$c.IsEnabled;kf=[bool]$c.IsKeyboardFocusable}
}
$proj=@()
foreach($o in $out){
 $proj+=[pscustomobject]@{t=$o.t;n=$o.n;x=[int]$o.r.X;y=[int]$o.r.Y;
  w=[int]$o.r.Width;h=[int]$o.r.Height;en=$o.en;kf=$o.kf}
}
ConvertTo-Json -InputObject @($proj) -Depth 5 -Compress
"""


def _script() -> str:
    return (_PS_UIA
            .replace("__MAX__", str(MAX_ELEMENTS))
            .replace("__MINSIDE__", str(MIN_SIDE))
            .replace("__MAXSIDE__", str(MAX_SIDE)))


def parse_uia_json(raw: str) -> UiaInfo:
    """把 PowerShell 输出解析为 UiaInfo（容错：截取首尾 JSON 数组）。"""
    start, end = raw.find("["), raw.rfind("]")
    if start < 0 or end <= start:
        raise RuntimeError("UI Automation 未返回有效结果")
    data = json.loads(raw[start:end + 1])
    if not isinstance(data, list):
        raise RuntimeError("UI Automation 结果格式异常")
    info = UiaInfo(window_title="")
    for item in data:
        if not isinstance(item, dict):
            continue
        try:
            el = UiaElement(
                type=str(item.get("t", "custom")).lower(),
                name=str(item.get("n", "")).strip(),
                x=int(round(float(item["x"]))), y=int(round(float(item["y"]))),
                w=max(1, int(round(float(item["w"])))),
                h=max(1, int(round(float(item["h"])))),
                enabled=bool(item.get("en", True)),
                focusable=bool(item.get("kf", False)))
        except (KeyError, TypeError, ValueError):
            continue
        if el.type == "window" and not info.window_title:
            info.window_title = el.name
        info.elements.append(el)
    info.ts = time.time()
    return info


_cache: dict[str, object] = {"ts": 0.0, "info": None}
CACHE_TTL = 1.0


def probe_foreground(force: bool = False) -> UiaInfo:
    """探测当前前台窗口控件树；1 秒内重复调用复用缓存。"""
    now = time.monotonic()
    if not force and isinstance(_cache["info"], UiaInfo) \
            and now - float(_cache["ts"]) < CACHE_TTL:
        return _cache["info"]  # type: ignore[return-value]
    if sys.platform != "win32":
        raise RuntimeError("UI Automation 探测仅支持 Windows 10/11")
    raw = screen_vision._run_powershell(_script(), UIA_TIMEOUT)  # noqa: SLF001
    info = parse_uia_json(raw)
    _cache["ts"] = now
    _cache["info"] = info
    return info


def is_available() -> bool:
    """探测一次是否可用（任何异常都视为不可用，融合层将自动降级）。"""
    if sys.platform != "win32":
        return False
    try:
        probe_foreground(force=True)
        return True
    except Exception:  # noqa: BLE001
        return False


def reset_cache() -> None:
    _cache["ts"] = 0.0
    _cache["info"] = None
