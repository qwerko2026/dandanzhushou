# -*- coding: utf-8 -*-
"""内置浏览器内核：Microsoft Edge WebView2（与系统 Edge 同源的 Chromium）。

为什么换内核：PySide6 自带的 Qt WebEngine 是**不含 H.264/AAC 的编译版本**
（授权原因，运行期无法补上），视频页一律放不出来。WebView2 的编解码器与
系统 Edge 完全一致，mp4/MSE 播放器都能正常播；运行时（WebView2 Runtime）
在 Win10/11 上普遍已随 Edge 预装。

实现方式：在**本进程内**起一个独立 STA 线程，用 WinForms 窗口承载
WebView2 控件。没有另起浏览器进程、没有本地端口通信，离线可用。工作
线程通过命令队列提交操作并阻塞等待结果；窗口自身的事件（用户点链接、
地址栏输入）由该线程的消息泵处理。

注意：所有 WinForms / WebView2 调用都只能发生在 STA 线程内——本模块
对外只暴露阻塞式方法，调用方可以在任意线程使用。
"""
from __future__ import annotations

import base64
import json
import os
import platform
import queue
import re
import struct
import sys
import threading
import time
from pathlib import Path
from urllib.parse import unquote

_LOAD_TIMEOUT_S = 30.0
_UA_SUFFIX = "DandanZhushou/0.1 (Local Automation Agent)"

# 期望窗口尺寸；实际会按屏幕可用工作区收敛（150% 缩放的 1080p 屏逻辑
# 工作区只有约 1280×672，写死 1280×800 会让窗口底部压到任务栏后面）
_PREFERRED_W, _PREFERRED_H = 1280, 800
_MARGIN = 80

_BAD_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class _Command:
    """投递到 STA 线程执行的一件工作。"""

    __slots__ = ("fn", "done", "result", "error")

    def __init__(self, fn) -> None:
        self.fn = fn
        self.done = threading.Event()
        self.result = None
        self.error: BaseException | None = None


def _lib_dir() -> Path:
    """WebView2 托管程序集目录（开发态与 PyInstaller 打包态都能找到）。"""
    here = Path(__file__).resolve()
    candidates = []
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass:
        candidates.append(Path(meipass) / "dandanzhushou" / "libs" / "webview2")
        candidates.append(Path(meipass) / "libs" / "webview2")
    candidates.append(here.parents[2] / "libs" / "webview2")
    for p in candidates:
        if (p / "Microsoft.Web.WebView2.Core.dll").is_file():
            return p
    return candidates[-1]


def _bundled_runtime_dir() -> str | None:
    """绿色版随包的 WebView2 固定版运行时目录（不存在则用系统运行时）。"""
    bases: list[Path] = []
    if getattr(sys, "frozen", False):
        bases.append(Path(sys.executable).resolve().parent)
    bases.append(Path(__file__).resolve().parents[3])
    for base in bases:
        candidate = base / "网页运行库"
        if (candidate / "msedgewebview2.exe").is_file():
            return str(candidate)
    return None


def _arch() -> str:
    machine = platform.machine().lower()
    if machine in ("arm64", "aarch64"):
        return "win-arm64"
    return "win-x64" if struct.calcsize("P") == 8 else "win-x86"


_load_lock = threading.Lock()
_namespace: dict | None = None
_dll_handles: list = []


def _load_dotnet() -> dict:
    """加载 pythonnet 与 WebView2 程序集，返回常用类型的命名空间字典。"""
    global _namespace
    with _load_lock:
        if _namespace is not None:
            return _namespace
        lib = _lib_dir()
        core_dll = lib / "Microsoft.Web.WebView2.Core.dll"
        winforms_dll = lib / "Microsoft.Web.WebView2.WinForms.dll"
        if not core_dll.is_file():
            raise RuntimeError(
                "缺少 WebView2 组件（Microsoft.Web.WebView2.Core.dll），"
                f"请重新安装软件（期望目录：{lib}）")
        native = lib / "runtimes" / _arch() / "native"
        if native.is_dir():
            # WebView2Loader.dll 是原生依赖，必须能被 DLL 搜索到
            try:
                _dll_handles.append(os.add_dll_directory(str(native)))
            except (AttributeError, OSError):
                pass
            os.environ["PATH"] = str(native) + os.pathsep + os.environ.get("PATH", "")
        try:
            import clr  # noqa: F401 - pythonnet 的入口模块
        except ImportError as exc:  # pragma: no cover - 环境缺失时给可读提示
            raise RuntimeError(
                "缺少 .NET 运行时桥接（pythonnet），无法启动内置浏览器") from exc
        clr.AddReference(str(core_dll))
        clr.AddReference(str(winforms_dll))

        import System.Windows.Forms as _wf
        from System.Diagnostics import Process, ProcessStartInfo
        from System.Drawing import ContentAlignment, Font, Point, Size
        from System.IO import FileAccess, FileMode, FileStream
        from System.Threading import ApartmentState, Thread as _NetThread, ThreadStart
        from Microsoft.Web.WebView2.Core import (
            CoreWebView2CapturePreviewImageFormat, CoreWebView2DownloadState,
            CoreWebView2Environment, CoreWebView2EnvironmentOptions,
        )
        from Microsoft.Web.WebView2.WinForms import WebView2

        _namespace = {
            "Application": _wf.Application,
            "Button": _wf.Button,
            "DockStyle": _wf.DockStyle,
            "Form": _wf.Form,
            "FormBorderStyle": _wf.FormBorderStyle,
            "FormStartPosition": _wf.FormStartPosition,
            "Keys": _wf.Keys,
            "Label": _wf.Label,
            "ProgressBarStyle": _wf.ProgressBarStyle,
            "Screen": _wf.Screen,
            "ToolStrip": _wf.ToolStrip,
            "ToolStripButton": _wf.ToolStripButton,
            "ToolStripGripStyle": _wf.ToolStripGripStyle,
            "ToolStripItemDisplayStyle": _wf.ToolStripItemDisplayStyle,
            "ToolStripProgressBar": _wf.ToolStripProgressBar,
            "ToolStripTextBox": _wf.ToolStripTextBox,
            "ContentAlignment": ContentAlignment,
            "Font": Font,
            "Point": Point,
            "Size": Size,
            "FileAccess": FileAccess,
            "FileMode": FileMode,
            "FileStream": FileStream,
            "Process": Process,
            "ProcessStartInfo": ProcessStartInfo,
            "CaptureFormat": CoreWebView2CapturePreviewImageFormat,
            "DownloadState": CoreWebView2DownloadState,
            "Environment": CoreWebView2Environment,
            "EnvironmentOptions": CoreWebView2EnvironmentOptions,
            "WebView2": WebView2,
            "ApartmentState": ApartmentState,
            "NetThread": _NetThread,
            "ThreadStart": ThreadStart,
        }
        return _namespace


def _pump(until, timeout_s: float, app) -> bool:
    """在处理 WinForms 消息的同时等待条件成立（WebView2 全靠消息泵推进）。"""
    end = time.monotonic() + max(0.0, float(timeout_s))
    while True:
        if until():
            return True
        if time.monotonic() >= end:
            return False
        app.DoEvents()
        time.sleep(0.01)


def _decode_data_url(url: str) -> str:
    """data:text/html URL → 页面源码（WebView2 顶层导航不允许 data: URL）。"""
    header, _, body = url.partition(",")
    if ";base64" in header.lower():
        try:
            return base64.b64decode(body).decode("utf-8", "replace")
        except (ValueError, TypeError):
            return ""
    return unquote(body)


def interpret_address(text: str) -> str:
    """地址栏输入 → URL。含空格或不像域名的一律按搜索处理。"""
    t = (text or "").strip()
    if not t:
        return ""
    has_scheme = "://" in t
    if not has_scheme and (" " in t or "." not in t.split("/")[0]):
        from dandanzhushou.ai.site_knowledge import build_search_url
        return build_search_url(t, "")
    return t if has_scheme else "https://" + t


def default_download_dir() -> str:
    """下载保存目录：系统「下载」文件夹，取不到时退回 ~/Downloads。"""
    profile = os.environ.get("USERPROFILE") or str(Path.home())
    d = Path(profile) / "Downloads"
    return str(d)


class WebView2Browser:
    """单窗口 WebView2 浏览器；所有方法都是阻塞式的，可在任意线程调用。"""

    def __init__(self, user_data_dir: str | Path, proxy: str = "") -> None:
        self._user_data = str(user_data_dir)
        self._proxy = (proxy or "").strip()
        self._cmds: queue.Queue = queue.Queue()
        self._submit_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._boot_error = ""
        self._closing = False
        self._visible = False
        self._ns: dict | None = None
        self._app = None
        self._form = None
        self._view = None
        self._core = None
        self._address = None
        self._progress = None
        self._download_taken = False
        self._download_lock = threading.Lock()
        self._download_states: dict = {}
        self._notices: list = []
        self._current_url = ""
        self._loading = False
        self._nav_done = False
        self._nav_ok = False

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self, timeout: float = _LOAD_TIMEOUT_S + 15.0) -> None:
        if self._thread is not None and self._thread.IsAlive:
            return
        self._boot_error = ""
        self._ready.clear()
        # 必须用 .NET 的 STA 线程：WebView2 的 COM 组件只能在单线程套间里
        # 创建。Python 的 threading.Thread 默认是 MTA，会报 RPC_E_CHANGED_MODE
        ns = _load_dotnet()
        thread = ns["NetThread"](ns["ThreadStart"](self._thread_main))
        thread.SetApartmentState(ns["ApartmentState"].STA)
        thread.IsBackground = True
        self._thread = thread
        thread.Start()
        if not self._ready.wait(timeout):
            raise RuntimeError("内置浏览器启动超时（WebView2 运行时无响应）")
        if self._boot_error:
            raise RuntimeError(self._boot_error)

    def close(self, timeout: float = 10.0) -> None:
        if self._closing:
            return
        self._closing = True
        self._cmds.put(None)
        th = self._thread
        if th is not None and th.IsAlive:
            th.Join(int(timeout * 1000))
        self._thread = None
        self._core = None
        self._view = None

    def _thread_main(self) -> None:
        try:
            ns = self._ns = _load_dotnet()
            self._app = ns["Application"]
            self._app.EnableVisualStyles()
            self._build_window(ns)
        except BaseException as exc:  # noqa: BLE001 - 初始化失败要如实回报
            self._boot_error = f"内置浏览器初始化失败：{exc}"
            self._ready.set()
            return
        self._ready.set()
        app = self._app
        while not self._closing:
            try:
                cmd = self._cmds.get_nowait()
            except queue.Empty:
                app.DoEvents()
                time.sleep(0.008)
                continue
            if cmd is None:
                break
            try:
                cmd.result = cmd.fn()
            except BaseException as exc:  # noqa: BLE001 - 异常跨线程带回调用方
                cmd.error = exc
            cmd.done.set()
        try:
            self._form.Close()
        except Exception:  # noqa: BLE001
            pass
        try:
            app.Exit()
        except Exception:  # noqa: BLE001
            pass

    def _submit(self, fn, timeout_s: float = 60.0):
        """把 fn 投到 STA 线程执行并等待结果。"""
        self.start()
        cmd = _Command(fn)
        with self._submit_lock:
            self._cmds.put(cmd)
            if not cmd.done.wait(timeout_s):
                raise TimeoutError("内置浏览器操作超时")
            if cmd.error is not None:
                raise cmd.error
            return cmd.result

    # ------------------------------------------------------------------
    # 窗口与控件搭建（只在 STA 线程内执行）
    # ------------------------------------------------------------------
    def _build_window(self, ns: dict) -> None:
        form = ns["Form"]()
        form.Text = "蛋蛋助手 · 网页操作窗口"
        form.Font = ns["Font"]("Microsoft YaHei UI", 9.0)
        area = ns["Screen"].PrimaryScreen.WorkingArea
        w = min(_PREFERRED_W, max(640, int(area.Width) - _MARGIN))
        h = min(_PREFERRED_H, max(480, int(area.Height) - _MARGIN))
        form.StartPosition = ns["FormStartPosition"].Manual
        form.Size = ns["Size"](w, h)
        form.MinimumSize = ns["Size"](
            min(900, max(320, int(area.Width) - 40)),
            min(560, max(240, int(area.Height) - 40)))
        form.Location = ns["Point"](
            int(area.X) + (int(area.Width) - w) // 2,
            int(area.Y) + (int(area.Height) - h) // 2)
        form.FormClosing += self._on_form_closing

        bar = ns["ToolStrip"]()
        bar.GripStyle = ns["ToolStripGripStyle"].Hidden
        bar.Font = form.Font
        text_style = ns["ToolStripItemDisplayStyle"].Text

        def _btn(text: str):
            b = ns["ToolStripButton"](text)
            b.DisplayStyle = text_style
            b.Font = form.Font
            return b

        back = _btn("← 后退")
        fwd = _btn("→ 前进")
        reload_btn = _btn("⟳ 刷新")
        stop_btn = _btn("✕ 停止")
        external = _btn("↗ 系统浏览器")
        external.ToolTipText = "用系统默认浏览器打开当前页面"

        address = ns["ToolStripTextBox"]()
        address.Font = form.Font
        address.AutoSize = False
        address.Size = ns["Size"](520, 25)
        address.ToolTipText = "输入网址或搜索内容，回车打开"
        address.KeyDown += self._on_address_keydown

        progress = ns["ToolStripProgressBar"]()
        progress.Size = ns["Size"](100, 16)
        progress.Style = ns["ProgressBarStyle"].Marquee
        progress.Visible = False

        for item in (back, fwd, reload_btn, stop_btn, external):
            bar.Items.Add(item)
        bar.Items.Add(address)
        bar.Items.Add(progress)

        view = ns["WebView2"]()
        view.Dock = ns["DockStyle"].Fill

        # 先加 view 再加工具栏：WinForms 的停靠按集合逆序结算，最后添加的
        # 工具栏占住顶部，剩下的空间归 view
        form.Controls.Add(view)
        form.Controls.Add(bar)
        self._form = form
        self._view = view
        self._address = address
        self._progress = progress

        # 需要窗口句柄才能初始化 WebView2；只创建句柄、先不显示，避免每次
        # 启动都闪一下空白窗口
        _ = form.Handle
        _ = view.Handle

        opts = ns["EnvironmentOptions"]()
        if self._proxy:
            opts.AdditionalBrowserArguments = f"--proxy-server={self._proxy}"
        Path(self._user_data).mkdir(parents=True, exist_ok=True)
        env_task = ns["Environment"].CreateAsync(
            _bundled_runtime_dir(), self._user_data, opts)
        if not _pump(lambda: env_task.IsCompleted, 30.0, self._app):
            raise RuntimeError("WebView2 运行时加载超时")
        env = env_task.Result
        ready = view.EnsureCoreWebView2Async(env)
        if not _pump(lambda: ready.IsCompleted, 30.0, self._app):
            raise RuntimeError("WebView2 控件初始化超时")

        core = self._core = view.CoreWebView2
        try:
            core.Settings.AreDefaultContextMenusEnabled = True
            core.Settings.AreDevToolsEnabled = False
            core.Settings.IsStatusBarEnabled = False
            core.Settings.UserAgent = core.Settings.UserAgent + " " + _UA_SUFFIX
        except Exception:  # noqa: BLE001 - 设置项随版本略有差异，不影响使用
            pass

        back.Click += lambda s, e: self._guarded(core.GoBack)
        fwd.Click += lambda s, e: self._guarded(core.GoForward)
        reload_btn.Click += lambda s, e: self._guarded(core.Reload)
        stop_btn.Click += lambda s, e: self._guarded(core.Stop)
        external.Click += lambda s, e: self._open_in_system_browser()

        core.NavigationStarting += self._on_nav_starting
        core.NavigationCompleted += self._on_nav_completed
        core.SourceChanged += self._on_source_changed
        core.DocumentTitleChanged += self._on_title_changed
        core.NewWindowRequested += self._on_new_window
        core.DownloadStarting += self._on_download

    def _guarded(self, fn) -> None:
        try:
            fn()
        except Exception:  # noqa: BLE001 - 导航按钮在空页面上点了不该报错
            pass

    def _on_form_closing(self, _sender, args) -> None:
        """用户点窗口的关闭按钮：只是收起来，浏览器会话保留。"""
        if self._closing:
            return
        args.Cancel = True
        self._visible = False
        self._form.Hide()

    # ------------------------------------------------------------------
    # WebView2 事件（STA 线程内触发）
    # ------------------------------------------------------------------
    def _on_nav_starting(self, _sender, args) -> None:
        uri = str(args.Uri or "")
        self._loading = True
        if uri and not uri.startswith("about:"):
            self._current_url = uri
        elif uri.startswith("about:") and "#" in uri \
                and self._current_url.startswith("data:"):
            base = self._current_url.split("#", 1)[0]
            self._current_url = base + uri[uri.index("#"):]
        self._nav_done = False
        self._nav_ok = False
        if self._progress is not None:
            self._progress.Visible = True
        self._sync_address()

    def _on_nav_completed(self, _sender, args) -> None:
        self._loading = False
        self._nav_done = True
        self._nav_ok = bool(args.IsSuccess)
        if self._progress is not None:
            self._progress.Visible = False
        self._sync_title()
        self._sync_address()

    def _on_source_changed(self, _sender, _args) -> None:
        self._sync_address()

    def _on_title_changed(self, _sender, _args) -> None:
        self._sync_title()

    def _on_new_window(self, _sender, args) -> None:
        """target=_blank / window.open 的链接回到本窗口打开。"""
        try:
            args.Handled = True
            uri = str(args.Uri or "")
            if uri and self._core is not None:
                self._current_url = uri
                self._core.Navigate(uri)
        except Exception:  # noqa: BLE001
            pass

    def _sync_title(self) -> None:
        if self._form is None or self._core is None:
            return
        try:
            title = str(self._core.DocumentTitle or "")
        except Exception:  # noqa: BLE001
            title = ""
        self._form.Text = (f"{title} — 蛋蛋助手" if title
                           else "蛋蛋助手 · 网页操作窗口")

    def _sync_address(self) -> None:
        if self._address is None:
            return
        try:
            self._address.Text = self.current_url()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------
    # 下载：同一页面会话只接受第一个下载
    # ------------------------------------------------------------------
    def reset_download_guard(self) -> None:
        with self._download_lock:
            self._download_taken = False

    def _on_download(self, _sender, args) -> None:
        op = args.DownloadOperation
        name = _safe_filename(str(op.Uri or ""))
        with self._download_lock:
            taken = self._download_taken
            if not taken:
                self._download_taken = True
        if taken:
            args.Cancel = True
            self._notice(f"已下载一个文件，本次不再下载：\n{name}")
            self._audit("skip_second", name)
            return
        directory = Path(default_download_dir())
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            directory = Path.home()
        path = str(directory / name)
        try:
            args.ResultFilePath = path
        except Exception:  # noqa: BLE001 - 个别运行时版本不支持改路径
            path = str(Path.home() / "Downloads" / name)
        self._notice(f"开始下载：{name}\n保存位置：{directory}")
        self._audit("accept", path)

        def _on_state(sender, _a) -> None:
            try:
                state = op.State
            except Exception:  # noqa: BLE001
                return
            completed = state == self._ns["DownloadState"].Completed
            interrupted = state == self._ns["DownloadState"].Interrupted
            if not (completed or interrupted):
                return
            if completed:
                self._notice(f"下载完成：{path}\n本次不再接受更多下载")
            else:
                self.reset_download_guard()
                self._notice(f"下载未完成：{path}\n已放开限制，可以再试一次")
            try:
                op.StateChanged -= _on_state
            except Exception:  # noqa: BLE001
                pass
            self._download_states.pop(id(op), None)

        self._download_states[id(op)] = _on_state  # 保住引用，防被 GC 提前回收
        try:
            op.StateChanged += _on_state
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _audit(kind: str, detail: str) -> None:
        try:
            from dandanzhushou.security import audit
            audit.record("WEB_DOWNLOAD", category=kind,
                         extra={"file": detail[:200]})
        except Exception:  # noqa: BLE001
            pass

    def _notice(self, text: str) -> None:
        """非模态小提示窗（不能阻塞消息泵，否则后续命令全卡住）。"""
        ns = self._ns
        if ns is None:
            return
        try:
            f = ns["Form"]()
            f.Text = "蛋蛋助手 · 下载"
            f.Font = self._form.Font
            f.FormBorderStyle = ns["FormBorderStyle"].FixedDialog
            f.StartPosition = ns["FormStartPosition"].CenterScreen
            f.MinimizeBox = False
            f.MaximizeBox = False
            f.ShowInTaskbar = False
            f.TopMost = True
            f.ClientSize = ns["Size"](460, 132)
            label = ns["Label"]()
            label.Text = text
            label.Font = f.Font
            label.Dock = ns["DockStyle"].Fill
            label.TextAlign = ns["ContentAlignment"].MiddleLeft
            button = ns["Button"]()
            button.Text = "知道了"
            button.Dock = ns["DockStyle"].Bottom
            button.Height = 34
            button.Click += lambda s, e: f.Close()
            f.Controls.Add(label)
            f.Controls.Add(button)
            f.FormClosed += lambda s, e: self._forget_notice(f)
            self._notices.append(f)
            f.Show()
        except Exception:  # noqa: BLE001 - 提示失败不影响下载本身
            pass

    def _forget_notice(self, form) -> None:
        try:
            self._notices.remove(form)
        except ValueError:
            pass

    # ------------------------------------------------------------------
    # 对外操作（阻塞式）
    # ------------------------------------------------------------------
    def open(self, url: str, timeout_ms: int) -> tuple[bool, bool]:
        """导航并等待加载结束；返回 (是否成功, 是否超时)。"""
        timeout_s = max(0.5, int(timeout_ms) / 1000.0)

        def _do():
            self._nav_done = False
            self._nav_ok = False
            self._current_url = url
            if url.lower().startswith("data:"):
                self._core.NavigateToString(_decode_data_url(url))
            else:
                self._core.Navigate(url)
            if not _pump(lambda: self._nav_done, timeout_s, self._app):
                self._guarded(self._core.Stop)
                self._loading = False
                return (False, True)
            return (bool(self._nav_ok), False)

        return self._submit(_do, timeout_s + 20.0)

    def run_js(self, script: str, timeout_ms: int) -> object:
        """执行脚本并返回解码后的 JSON 值（WebView2 统一回 JSON 字符串）。"""
        timeout_s = max(0.2, int(timeout_ms) / 1000.0)

        def _do():
            task = self._core.ExecuteScriptAsync(script)
            if not _pump(lambda: task.IsCompleted, timeout_s, self._app):
                raise TimeoutError("JavaScript 执行超时")
            try:
                if task.IsFaulted:
                    raise RuntimeError(str(task.Exception))
            except AttributeError:
                pass
            raw = task.Result
            if raw is None:
                return None
            try:
                return json.loads(raw)
            except (TypeError, ValueError):
                return raw

        return self._submit(_do, timeout_s + 20.0)

    def title(self) -> str:
        def _do():
            try:
                return str(self._core.DocumentTitle or "")
            except Exception:  # noqa: BLE001
                return ""
        return self._submit(_do, 10.0)

    def current_url(self) -> str:
        """最近一次导航的地址（由事件维护，任意线程可读）。"""
        return self._current_url or ""

    def is_loading(self) -> bool:
        return bool(self._loading)

    def wait_idle(self, timeout_ms: int = 8000) -> None:
        """点击触发导航后，等页面加载完（有界等待）。"""
        timeout_s = max(0.1, int(timeout_ms) / 1000.0)

        def _do():
            # 给导航一点启动时间：点击到真正开始导航之间通常有几十毫秒
            grace_end = time.monotonic() + min(0.8, timeout_s)
            while time.monotonic() < grace_end:
                if self._loading:
                    break
                self._app.DoEvents()
                time.sleep(0.01)
            _pump(lambda: not self._loading, timeout_s, self._app)

        try:
            self._submit(_do, timeout_s + 15.0)
        except TimeoutError:
            pass

    def settle_url(self, before: str, timeout_ms: int = 1500) -> str:
        """点击后等网址变化（最多 timeout_ms），返回最终地址。

        同页锚点跳转不会触发 NavigationStarting，只能读 ``core.Source``；
        该属性必须在 STA 线程上读取，所以在命令里轮询。
        """
        timeout_s = max(0.2, int(timeout_ms) / 1000.0)

        def _do():
            deadline = time.monotonic() + timeout_s
            changed = False
            while time.monotonic() < deadline:
                src = self._source()
                if src and src != before:
                    changed = True
                    break
                self._app.DoEvents()
                time.sleep(0.02)
            if changed:
                settle_end = time.monotonic() + 0.25
                while time.monotonic() < settle_end:
                    self._app.DoEvents()
                    time.sleep(0.02)
            return self._source() or self._current_url or before

        try:
            return str(self._submit(_do, timeout_s + 15.0))
        except (TimeoutError, RuntimeError):
            return self._current_url or before

    def _source(self) -> str:
        try:
            src = str(self._core.Source or "")
        except Exception:  # noqa: BLE001
            return self._current_url or ""
        # NavigateToString 的文档地址是 about:blank，锚点只改它的 fragment；
        # 用户看到的还是那条 data: 地址，所以把 fragment 拼回去
        if src.startswith("about:") and self._current_url.startswith("data:"):
            frag = src[src.index("#"):] if "#" in src else ""
            base = self._current_url.split("#", 1)[0]
            return base + frag
        return src

    def stop(self) -> None:
        def _do():
            if self._core is not None:
                self._guarded(self._core.Stop)
        try:
            self._submit(_do, 10.0)
        except (TimeoutError, RuntimeError):
            pass

    def show(self) -> None:
        def _do():
            f = self._form
            if not f.Visible:
                f.Show()
            f.Activate()
            self._visible = True
        try:
            self._submit(_do, 15.0)
        except (TimeoutError, RuntimeError):
            pass

    def hide(self) -> None:
        def _do():
            self._form.Hide()
            self._visible = False
        try:
            self._submit(_do, 15.0)
        except (TimeoutError, RuntimeError):
            pass

    def is_visible(self) -> bool:
        return bool(self._visible)

    def navigate_from_address(self, text: str) -> None:
        """地址栏输入 → 打开（浏览器自带地址栏的回车处理）。"""
        url = interpret_address(text)
        if not url:
            return
        self.open(url, _LOAD_TIMEOUT_S * 1000)

    def _on_address_keydown(self, _sender, args) -> None:
        try:
            if args.KeyCode == self._ns["Keys"].Enter:
                args.SuppressKeyPress = True
                self.navigate_from_address(self._address.Text)
        except Exception:  # noqa: BLE001
            pass

    def _open_in_system_browser(self) -> None:
        url = self.current_url()
        if not url.startswith(("http://", "https://")):
            return
        try:
            info = self._ns["ProcessStartInfo"](url)
            info.UseShellExecute = True
            self._ns["Process"].Start(info)
        except Exception:  # noqa: BLE001
            pass

    def screenshot(self, path: str) -> bool:
        def _do():
            stream = None
            try:
                stream = self._ns["FileStream"](
                    str(path), self._ns["FileMode"].Create,
                    self._ns["FileAccess"].Write)
                task = self._core.CapturePreviewAsync(
                    self._ns["CaptureFormat"].Png, stream)
                if not _pump(lambda: task.IsCompleted, 20.0, self._app):
                    return False
                try:
                    if task.IsFaulted:
                        return False
                except AttributeError:
                    pass
                return True
            finally:
                try:
                    if stream is not None:
                        stream.Dispose()
                except Exception:  # noqa: BLE001
                    pass

        try:
            return bool(self._submit(_do, 40.0))
        except (TimeoutError, RuntimeError, OSError):
            return False


def _safe_filename(uri: str) -> str:
    """从下载地址推断文件名（去掉查询串与非法字符）。"""
    try:
        path = (uri or "").split("?", 1)[0].split("#", 1)[0]
        name = unquote(path.rsplit("/", 1)[-1])
    except (ValueError, TypeError):
        name = ""
    name = _BAD_FILENAME_RE.sub("_", name).strip().strip(".")
    if not name or len(name) > 120:
        name = "download"
    return name
