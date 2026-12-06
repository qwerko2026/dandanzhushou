# -*- coding: utf-8 -*-
"""应用程序控制与窗口管理（Windows 优先，macOS/Linux 提供基础回退）。

- 启动：PATH 查找 / 绝对路径 / 系统已注册命令；
- 关闭：优先按进程名精确匹配终止；同时支持窗口标题模糊匹配；
- 窗口：激活、移动、调整大小（Windows 用 pygetwindow）。
"""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import time

import psutil

_Popen = subprocess.Popen


def start_app(target: str, args: str = "") -> str:
    target = (target or "").strip()
    if not target:
        raise ValueError("程序路径或命令不能为空")

    argv: list[str] = []
    expanded = os.path.expandvars(os.path.expanduser(target))
    if os.path.isabs(expanded) or os.path.sep in expanded or (
        sys.platform == "win32" and ("/" in expanded or expanded.lower().endswith((".exe", ".bat", ".lnk", ".msc")))
    ):
        if not os.path.exists(expanded):
            raise FileNotFoundError(f"程序不存在：{expanded}")
        argv = [expanded]
    else:
        found = shutil.which(target)
        if found:
            argv = [found]
        elif sys.platform == "win32":
            argv = [target]  # notepad / calc 等系统命令
        else:
            argv = [target]
    if args:
        argv.extend(shlex.split(args, posix=sys.platform != "win32"))

    # 分离进程组：被启动的应用独立于本软件存活
    kwargs: dict = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        kwargs["close_fds"] = True
    else:
        kwargs["start_new_session"] = True
    proc = _Popen(argv, **kwargs)
    time.sleep(0.4)
    if proc.poll() is not None and proc.returncode != 0:
        raise RuntimeError(f"程序启动失败，退出码 {proc.returncode}")
    return f"已启动：{target}"


def _find_processes(name: str) -> list[psutil.Process]:
    name = name.strip()
    if not name:
        return []
    needle = name.lower()
    bare = os.path.splitext(needle)[0]
    hits: list[psutil.Process] = []
    for proc in psutil.process_iter(["pid", "name", "exe"]):
        try:
            pname = (proc.info["name"] or "").lower()
            if pname == needle or os.path.splitext(pname)[0] == bare:
                hits.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return hits


def close_app(name: str) -> str:
    name = (name or "").strip()
    if not name:
        raise ValueError("请提供进程名或窗口标题")

    closed: list[str] = []

    # 1) Windows：先尝试按窗口标题关闭（更优雅，提示保存）
    if sys.platform == "win32":
        try:
            import pygetwindow as gw  # type: ignore

            for win in gw.getWindowsWithTitle(name):
                try:
                    win.close()
                    closed.append(f"窗口:{win.title}")
                except Exception:  # noqa: BLE001
                    pass
        except ImportError:
            pass
    elif sys.platform == "darwin":
        subprocess.run(["osascript", "-e", f'tell application "{name}" to quit'],
                       capture_output=True, timeout=5, check=False)

    # 2) 进程名兜底：先给优雅关闭留缓冲——目标可能正弹着「是否保存」对话框
    #    （WM_CLOSE 未退出进程），此刻无条件 terminate 是 TerminateProcess，
    #    未保存的数据会直接丢失；已自行退出的进程跳过强杀
    procs = _find_processes(name)
    if procs:
        gone, alive = psutil.wait_procs(procs, timeout=4)
        for proc in alive:
            try:
                proc.terminate()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        still, _ = psutil.wait_procs(alive, timeout=3)
        for proc in still:
            try:
                proc.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        closed.extend(f"pid:{p.pid}" for p in procs)

    if not closed:
        raise RuntimeError(f"未找到正在运行的目标：{name}")
    return f"已关闭 {name}（{', '.join(closed)}）"


# ---------------------------------------------------------------------------
# 窗口管理
# ---------------------------------------------------------------------------
def _match_window(title: str, timeout_s: float = 0.0):  # noqa: ANN202
    """按标题模糊匹配窗口；timeout_s>0 时在超时内轮询。

    刚「启动程序」就「激活窗口」时，慢启动应用的窗口尚未创建，
    单次查找会直接失败；因此在激活场景带一个短暂的等待窗口。
    """
    if not (title or "").strip():
        # 空标题的子串匹配会命中任意窗口（含系统隐藏窗口），
        # 激活/移动/最小化会作用在完全无关的窗口上，必须 fail fast
        raise RuntimeError("窗口标题不能为空（空标题会匹配到任意窗口）")
    if sys.platform == "win32":
        import pygetwindow as gw  # type: ignore

        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            wins = [w for w in gw.getAllWindows()
                    if title.lower() in (w.title or "").lower() and w.width > 0]
            if wins:
                return ("win32", wins[0])
            if time.monotonic() >= deadline:
                raise RuntimeError(f"未找到标题包含「{title}」的窗口")
            time.sleep(0.2)
    if sys.platform == "darwin":
        return ("darwin", title)
    if shutil.which("wmctrl"):
        return ("wmctrl", title)
    raise RuntimeError("当前平台不支持窗口管理（需要 pygetwindow / wmctrl）")


def focus_window(title: str, timeout_s: float = 5.0) -> str:
    kind, target = _match_window(title, timeout_s)
    if kind == "win32":
        if target.isMinimized:
            target.restore()
        target.activate()
        return f"已激活窗口：{target.title}"
    if kind == "darwin":
        subprocess.run(["osascript", "-e",
                        f'tell application "{target}" to activate'],
                       capture_output=True, timeout=5, check=False)
        return f"已尝试激活：{target}"
    subprocess.run(["wmctrl", "-a", target], check=False, timeout=5)
    return f"已尝试激活窗口：{target}"


def move_resize_window(title: str, x: int, y: int, width: int, height: int) -> str:
    if width <= 0 or height <= 0:
        raise ValueError("窗口宽高必须为正数")
    kind, target = _match_window(title)
    if kind == "win32":
        target.moveTo(int(x), int(y))
        target.resize(int(width), int(height))
        return f"已设置窗口 {target.title}：位置({x},{y}) 尺寸 {width}×{height}"
    if kind == "wmctrl":
        subprocess.run(
            ["wmctrl", "-r", target, "-e", f"0,{int(x)},{int(y)},{int(width)},{int(height)}"],
            check=False, timeout=5)
        return f"已通过 wmctrl 设置窗口：{target}"
    if kind == "darwin":
        script = (
            f'tell application "{target}" to set bounds of front window to '
            f"{{{int(x)}, {int(y)}, {int(x) + int(width)}, {int(y) + int(height)}}}"
        )
        subprocess.run(["osascript", "-e", script], capture_output=True, timeout=5, check=False)
        return f"已尝试设置窗口：{target}"
    raise RuntimeError("当前平台不支持窗口移动/缩放")


# ---------------------------------------------------------------------------
# 窗口枚举与状态切换（窗口切换/管理能力）
# ---------------------------------------------------------------------------
def list_windows(include_minimized: bool = True, limit: int = 40) -> list[dict]:
    """枚举当前可见的顶层窗口，返回标题与几何信息列表。

    过滤无标题与尺寸为 0 的隐藏/工具窗口；按 z 序（pygetwindow 返回顺序）
    排列，最靠前的在前。供「窗口列表」步骤、智能体观察与用户选择使用。
    """
    if sys.platform != "win32":
        raise RuntimeError("窗口枚举目前仅支持 Windows")
    import pygetwindow as gw  # type: ignore

    out: list[dict] = []
    for w in gw.getAllWindows():
        try:
            title = (w.title or "").strip()
            if not title:
                continue
            minimized = bool(getattr(w, "isMinimized", False))
            if minimized and not include_minimized:
                continue
            if not minimized and (w.width <= 0 or w.height <= 0):
                continue
            out.append({
                "title": title,
                "x": int(w.left), "y": int(w.top),
                "width": int(w.width), "height": int(w.height),
                "minimized": minimized,
                "maximized": bool(getattr(w, "isMaximized", False)),
            })
        except Exception:  # noqa: BLE001 - 单个窗口读取失败不应影响整体枚举
            continue
        if len(out) >= max(1, int(limit)):
            break
    return out


def format_windows(windows: list[dict]) -> str:
    """把窗口列表渲染成执行日志/大脑可消费的紧凑文本。"""
    if not windows:
        return "当前没有可枚举的顶层窗口"
    lines = [f"共 {len(windows)} 个窗口（从前到后）："]
    for i, w in enumerate(windows[:30], 1):
        state = "最小化" if w.get("minimized") else (
            "最大化" if w.get("maximized") else f"{w['width']}×{w['height']}")
        lines.append(f"{i}) {w['title']} [{state}] @({w['x']},{w['y']})")
    if len(windows) > 30:
        lines.append(f"（其余 {len(windows) - 30} 个已省略）")
    return "\n".join(lines)


def set_window_state(title: str, state: str) -> str:
    """最小化/最大化/恢复标题匹配的窗口。"""
    state = (state or "").strip().lower()
    actions = {
        "minimize": "minimize", "min": "minimize", "最小化": "minimize",
        "maximize": "maximize", "max": "maximize", "最大化": "maximize",
        "restore": "restore", "normal": "restore", "恢复": "restore", "还原": "restore",
    }
    action = actions.get(state)
    if action is None:
        raise ValueError("窗口状态仅支持 minimize/maximize/restore")
    kind, target = _match_window(title)
    if kind != "win32":
        raise RuntimeError("窗口状态切换目前仅支持 Windows")
    getattr(target, action)()
    cn = {"minimize": "最小化", "maximize": "最大化", "restore": "恢复"}[action]
    return f"已{cn}窗口：{target.title}"
