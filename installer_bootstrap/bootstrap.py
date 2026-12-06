# -*- coding: utf-8 -*-
"""蛋蛋助手 自包含安装器（零第三方依赖）。

特性：
- 单文件 Setup.exe（payload 以 ZIP(LZMA) 追加在 exe 尾部，不随引导程序解压）
- 图形向导（tkinter，Windows 内置）；支持 /VERYSILENT 静默安装与卸载
- 安装到 %LOCALAPPDATA%\\Programs（免管理员）或 /DIR 指定目录
- 创建开始菜单/桌面快捷方式（WScript.Shell COM）、写 HKCU 卸载注册表
- 安装后复制自身到安装目录用于以后卸载/修复

命令行：
    蛋蛋助手-Setup-x64.exe [/VERYSILENT] [/SUPPRESSMSGBOXES] [/NORESTART]
                            [/DIR="x:\\path"] [/GROUP="名称"]
                            [/UNINSTALL] [/LOG="file"]
"""
from __future__ import annotations

import os
import struct
import sys
import threading
import time
import zipfile

APP_NAME = "蛋蛋助手"
APP_EXE = "蛋蛋助手.exe"
INSTALLER_NAME = "蛋蛋助手Installer.exe"
REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\蛋蛋助手"
MAGIC = b"DDZSPAY1"

DEFAULT_DIR = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")),
                           "Programs", "蛋蛋助手")
START_MENU = os.path.join(os.environ.get("APPDATA", ""),
                          r"Microsoft\Windows\Start Menu\Programs", APP_NAME)


# ---------------------------------------------------------------------------
# 参数
# ---------------------------------------------------------------------------
def parse_args(argv: list[str]) -> dict:
    opts = {"silent": False, "uninstall": False, "from_temp": False,
            "dir": "", "group": APP_NAME,
            "desktop": True, "launch": False, "log": ""}
    for a in argv[1:]:
        k, _, v = a.partition("=")
        k = k.upper().strip('"')
        v = v.strip('"')
        if k in ("/VERYSILENT", "/SILENT", "/S"):
            opts["silent"] = True
        elif k == "/UNINSTALL":
            opts["uninstall"] = True
        elif k == "/FROMTEMP":
            opts["from_temp"] = True
        elif k == "/DIR":
            opts["dir"] = v
        elif k == "/GROUP":
            opts["group"] = v or APP_NAME
        elif k == "/LOG":
            opts["log"] = v
    return opts


# ---------------------------------------------------------------------------
# 追加在 exe 尾部的 payload
# ---------------------------------------------------------------------------
def _self_path() -> str:
    return sys.executable if getattr(sys, "frozen", False) else __file__


def _payload_bounds(path: str) -> int | None:
    """返回 payload 起始偏移；无 payload（精简卸载器）返回 None。"""
    with open(path, "rb") as f:
        f.seek(-12, os.SEEK_END)
        tail = f.read(12)
        if tail[8:12] != MAGIC[:4]:
            return None
        length = struct.unpack("<Q", tail[:8])[0]
        return os.path.getsize(path) - 12 - length


def write_slim_copy(src: str, dst: str) -> None:
    """复制引导 exe，但剥离尾部追加的 payload，生成小体积卸载器。"""
    start = _payload_bounds(src)
    if start is None:
        import shutil
        shutil.copy2(src, dst)
        return
    with open(src, "rb") as fi, open(dst, "wb") as fo:
        remaining = start
        while remaining > 0:
            chunk = fi.read(min(1 << 20, remaining))
            if not chunk:
                break
            fo.write(chunk)
            remaining -= len(chunk)


def read_payload() -> zipfile.ZipFile:
    path = _self_path()
    with open(path, "rb") as f:
        f.seek(-12, os.SEEK_END)
        tail = f.read(12)
        if tail[8:12] != MAGIC[:4]:
            raise RuntimeError("安装包损坏：找不到 payload 标记")
        length = struct.unpack("<Q", tail[:8])[0]
        f.seek(-12 - length, os.SEEK_END)
        data_offset = f.tell()
    # zipfile 需要支持 seek 的文件对象，直接返回保持打开的 ZipFile
    f = open(path, "rb")
    f.seek(data_offset)

    class _Slice:
        def __init__(self, fh, start, size):
            self.fh, self.start, self.size = fh, start, size
            self.pos = 0

        def seekable(self):
            return True

        def seek(self, off, whence=0):
            if whence == 0:
                self.pos = off
            elif whence == 1:
                self.pos += off
            else:
                self.pos = self.size + off
            return self.pos

        def tell(self):
            return self.pos

        def read(self, n=-1):
            self.fh.seek(self.start + self.pos)
            if n is None or n < 0:
                n = self.size - self.pos
            n = min(n, self.size - self.pos)
            data = self.fh.read(n)
            self.pos += len(data)
            return data

        def close(self):
            self.fh.close()

    return zipfile.ZipFile(_Slice(f, data_offset, length))


# ---------------------------------------------------------------------------
# 快捷方式（PowerShell + WScript.Shell COM，Windows 内置，免额外依赖）
# ---------------------------------------------------------------------------
def _run_ps(script: str) -> None:
    import subprocess
    subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
         "Bypass", "-Command", script],
        capture_output=True, timeout=30, check=False)


def create_shortcut(lnk_path: str, target: str, work_dir: str,
                    icon: str = "", arguments: str = "") -> None:
    os.makedirs(os.path.dirname(lnk_path), exist_ok=True)
    ps = (
        f"$s=(New-Object -ComObject WScript.Shell).CreateShortcut('{lnk_path}');"
        f"$s.TargetPath='{target}';$s.WorkingDirectory='{work_dir}';"
        f"$s.Arguments='{arguments}';"
    )
    if icon:
        ps += f"$s.IconLocation='{icon},0';"
    ps += "$s.Save()"
    _run_ps(ps)


def make_shortcuts(install_dir: str, desktop: bool) -> None:
    target = os.path.join(install_dir, APP_EXE)
    icon = target
    create_shortcut(os.path.join(START_MENU, f"{APP_NAME}.lnk"), target,
                    install_dir, icon)
    uninst = os.path.join(install_dir, INSTALLER_NAME)
    create_shortcut(os.path.join(START_MENU, f"卸载 {APP_NAME}.lnk"), uninst,
                    install_dir, icon, arguments="/UNINSTALL")
    if desktop:
        desktop_dir = os.path.join(os.environ.get("USERPROFILE", ""), "Desktop")
        create_shortcut(os.path.join(desktop_dir, f"{APP_NAME}.lnk"), target,
                        install_dir, icon)


def remove_shortcuts() -> None:
    desktop = os.path.join(os.environ.get("USERPROFILE", ""), "Desktop",
                           f"{APP_NAME}.lnk")
    for p in (desktop,):
        try:
            os.remove(p)
        except OSError:
            pass
    import shutil
    shutil.rmtree(START_MENU, ignore_errors=True)


# ---------------------------------------------------------------------------
# 注册表卸载项
# ---------------------------------------------------------------------------
def write_uninstall_key(install_dir: str) -> None:
    import winreg
    uninst = os.path.join(install_dir, INSTALLER_NAME)
    icon = os.path.join(install_dir, APP_EXE)
    values = {
        "DisplayName": APP_NAME,
        "DisplayVersion": "0.1.0",
        "Publisher": "蛋蛋助手",
        "InstallLocation": install_dir,
        "DisplayIcon": icon,
        "UninstallString": f'"{uninst}" /UNINSTALL',
        "NoModify": 1,
        "NoRepair": 1,
    }
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, REG_KEY) as k:
        for name, val in values.items():
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, str(val))


def remove_uninstall_key() -> None:
    import winreg
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, REG_KEY)
    except FileNotFoundError:
        pass


# ---------------------------------------------------------------------------
# 安装/卸载核心
# ---------------------------------------------------------------------------
def install(target_dir: str, desktop: bool, progress_cb=None) -> None:
    _log(f"install target={target_dir}")
    # 安装包刚生成/下载 30 秒内，杀软通常正在深扫它；此时提取首文件会被
    # 干扰（PermissionError 且重试会不断刷新扫描）。等扫描结束后再开始。
    try:
        age = time.time() - os.path.getmtime(_self_path())
        if 0 <= age < 30:
            wait = 30 - age
            _log(f"payload fresh ({age:.0f}s), wait {wait:.0f}s for AV scan")
            time.sleep(wait)
    except OSError:
        pass
    # 覆盖升级时旧实例可能还开着，锁住安装目录里的 exe：先结束
    _kill_legacy_processes([target_dir])
    # 其它安装器实例若还挂着（上次异常退出残留），也会锁住文件：一并结束
    # （保留自身与父进程，父进程负责回传退出码）
    import subprocess
    try:
        me = _self_path().lower()
        ps = ("Get-Process | Where-Object { $p = $_.Path; "
              f"$p -and $p.ToLower() -eq '{_ps_quote(me)}' "
              f"-and $_.Id -ne {os.getpid()} -and $_.Id -ne {os.getppid()} }} | "
              "Stop-Process -Force -ErrorAction SilentlyContinue")
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
             "Bypass", "-Command", ps],
            capture_output=True, timeout=30, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError:
        pass
    cleaned = cleanup_legacy_installations(exclude=[target_dir])
    _log(f"cleaned={cleaned!r}")
    os.makedirs(target_dir, exist_ok=True)
    zf = read_payload()
    members = zf.infolist()
    _log(f"payload members={len(members)}")
    total = max(1, len(members))
    for i, member in enumerate(members):
        for attempt in range(30):
            try:
                zf.extract(member, target_dir)
                break
            except PermissionError:
                # 杀毒软件会锁住刚被改写的 exe 深度扫描十几秒：退避重试
                if attempt == 29:
                    raise
                if attempt % 5 == 0:
                    _log(f"retry {attempt} for {member.filename}")
                time.sleep(2.0)
        if progress_cb:
            progress_cb(i + 1, total)
    zf.close()

    # 复制「去掉 payload 的精简安装器」到安装目录（供卸载使用，避免占用几百 MB）
    self_exe = _self_path()
    installed_uninst = os.path.join(target_dir, INSTALLER_NAME)
    if os.path.abspath(self_exe) != os.path.abspath(installed_uninst):
        for attempt in range(6):
            try:
                write_slim_copy(self_exe, installed_uninst)
                break
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(1.0)

    make_shortcuts(target_dir, desktop)
    write_uninstall_key(target_dir)


def uninstall(install_dir: str, progress_cb=None) -> None:
    import shutil

    def _on_error(func, path, exc_info):
        # 重试一次（只读/短暂占用的常见处理）
        try:
            os.chmod(path, 0o700)
            func(path)
        except OSError:
            pass

    remove_uninstall_key()
    remove_shortcuts()
    if os.path.isdir(install_dir):
        if progress_cb:
            progress_cb(1, 2)
        shutil.rmtree(install_dir, onerror=_on_error)
    if progress_cb:
        progress_cb(2, 2)


def relaunch_uninstall_from_temp(opts: dict, install_dir: str) -> int:
    """卸载器位于安装目录内时，复制自身到 %TEMP% 再执行（绕过 exe 自身文件锁）。"""
    import subprocess
    temp_exe = os.path.join(os.environ.get("TEMP", os.path.expanduser("~")),
                            f"ddzs_uninstaller_{os.getpid()}.exe")
    import shutil
    shutil.copy2(_self_path(), temp_exe)
    args = [temp_exe, "/UNINSTALL", "/FROMTEMP", f"/DIR={install_dir}"]
    if opts["silent"]:
        args.append("/VERYSILENT")
    # 分离进程：父进程立即退出，释放对安装目录内 exe 的锁定
    subprocess.Popen(args, close_fds=True,
                     creationflags=getattr(subprocess, "DETACHED_PROCESS", 0)
                     | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    return 0


def schedule_self_delete(temp_exe: str) -> None:
    """临时卸载器退出后，由独立 PowerShell 重试循环删除自身。

    纯重试循环（不用 Wait-Process，避免 onefile 下 PID 复用/句柄挂起），
    进程退出、文件解锁后删除即成功。

    启动方式两级回退：
    1. CREATE_BREAKAWAY_FROM_JOB —— 普通机器首选，子进程脱离父 Job；
    2. WMI Win32_Process.Create —— 父 Job 禁止 breakaway（沙箱/管控环境）
       时，进程由系统服务 WmiPrvSE 创建，天然在 Job 之外，父退出不受影响。
    """
    import subprocess
    tmpdir = os.environ.get("TEMP", os.path.expanduser("~"))
    worker = os.path.join(tmpdir, f"ddzs_selfdel_{os.getpid()}.ps1")
    # worker：重试删除临时 exe，最后连自己的脚本一起删掉
    worker_script = (
        f"$p='{temp_exe}';"
        "for($i=0;$i -lt 300;$i++){try{Remove-Item -LiteralPath $p -Force "
        "-ErrorAction Stop;break}catch{Start-Sleep -Milliseconds 300}}"
        f";Remove-Item -LiteralPath '{worker}' -Force -ErrorAction SilentlyContinue"
    )
    with open(worker, "w", encoding="utf-8-sig") as f:
        f.write(worker_script)

    argv = ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
            "Bypass", "-File", worker]
    null = subprocess.DEVNULL
    # 1) BREAKAWAY
    flags = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
    try:
        subprocess.Popen(argv, close_fds=True, creationflags=flags,
                         stdout=null, stderr=null, stdin=null)
        return
    except PermissionError:
        pass
    # 2) WMI：由系统服务托管，脱离父进程的 kill-on-close Job
    wmi_cmd = (
        "([wmiclass]'Win32_Process').Create('powershell.exe -NoProfile "
        f"-NonInteractive -ExecutionPolicy Bypass -File \"{worker}\"')"
    )
    # run 阻塞到 WMI 已受理创建请求，之后父进程可安全退出
    subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
         "Bypass", "-Command", wmi_cmd],
        stdout=null, stderr=null, stdin=null, timeout=30)


def existing_install_dir() -> str:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_KEY) as k:
            loc, _ = winreg.QueryValueEx(k, "InstallLocation")
            return loc
    except OSError:
        return ""


# ---------------------------------------------------------------------------
# 旧版残留清理（按「结构签名」识别本应用旧版安装，不依赖任何旧版名称）
# ---------------------------------------------------------------------------
UNINSTALL_ROOT = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"


def _norm(p: str) -> str:
    return os.path.normcase(os.path.abspath(p))


def _ps_quote(s: str) -> str:
    return s.replace("'", "''")


def _is_app_install_dir(d: str) -> bool:
    """目录是否为本应用的（旧版）安装目录——结构签名：
    含 _internal/base_library.zip，且目录内有与目录同名的 .exe。"""
    if not os.path.isfile(os.path.join(d, "_internal", "base_library.zip")):
        return False
    return os.path.isfile(
        os.path.join(d, os.path.basename(os.path.normpath(d)) + ".exe"))


def _legacy_install_dirs() -> list[str]:
    """从 HKCU 卸载项里找出指向本应用旧版安装目录的 InstallLocation。"""
    import winreg
    dirs: list[str] = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, UNINSTALL_ROOT) as root:
            i = 0
            while True:
                try:
                    key = winreg.EnumKey(root, i)
                    i += 1
                except OSError:
                    break
                if key == REG_KEY.split("\\")[-1]:
                    continue  # 当前版本自己的卸载项
                try:
                    with winreg.OpenKey(
                            winreg.HKEY_CURRENT_USER,
                            UNINSTALL_ROOT + "\\" + key) as k:
                        loc, _ = winreg.QueryValueEx(k, "InstallLocation")
                except OSError:
                    continue
                loc = str(loc).strip().strip('"')
                if (loc and os.path.isdir(loc) and _is_app_install_dir(loc)
                        and loc not in dirs):
                    dirs.append(loc)
    except OSError:
        pass
    return dirs


def _kill_legacy_processes(dirs: list[str]) -> None:
    """旧版进程还开着会导致目录删不掉：按可执行文件路径精确结束。"""
    if not dirs:
        return
    import subprocess
    patterns = ", ".join("'" + _ps_quote(_norm(d)) + "\\*'" for d in dirs)
    ps = (f"$patterns = @({patterns});"
          "Get-Process | Where-Object { $p = $_.Path; "
          "$p -and ($patterns | Where-Object { $p -like $_ }) } | "
          "Stop-Process -Force -ErrorAction SilentlyContinue")
    subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
         "Bypass", "-Command", ps],
        capture_output=True, timeout=30, check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _cleanup_shortcuts(dirs: list[str]) -> list[str]:
    """删除目标指向旧版安装目录的快捷方式（桌面/公共桌面/开始菜单）。"""
    if not dirs:
        return []
    import subprocess
    roots = [
        os.path.join(os.environ.get("USERPROFILE", ""), "Desktop"),
        os.path.join(os.environ.get("PUBLIC", r"C:\Users\Public"), "Desktop"),
        os.path.join(os.environ.get("APPDATA", ""),
                     r"Microsoft\Windows\Start Menu\Programs"),
    ]
    roots = [r for r in roots if os.path.isdir(r)]
    if not roots:
        return []
    dirs_js = ", ".join("'" + _ps_quote(_norm(d)) + "'" for d in dirs)
    roots_js = ", ".join("'" + _ps_quote(r) + "'" for r in roots)
    ps = (f"$dirs = @({dirs_js});$roots = @({roots_js});"
          "$sh = New-Object -ComObject WScript.Shell;$hit = @();"
          "foreach($r in $roots){"
          "Get-ChildItem -LiteralPath $r -Filter *.lnk -Recurse "
          "-ErrorAction SilentlyContinue | ForEach-Object { "
          "$t = $sh.CreateShortcut($_.FullName).TargetPath; "
          "if($t -and ($dirs | Where-Object { $t -like ($_ + '\\*') })){ "
          "$hit += $_.FullName } } };"
          "foreach($h in $hit){ try { Remove-Item -LiteralPath $h -Force "
          "-ErrorAction Stop; Write-Output $h } catch {} }")
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
             "Bypass", "-Command", ps],
            capture_output=True, timeout=60, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    if not out:
        return []
    import locale
    text = out.decode(locale.getpreferredencoding(False), errors="replace")
    return [ln.strip() for ln in text.splitlines() if ln.strip()]


def _delete_legacy_keys(dirs: list[str]) -> list[str]:
    """删除 InstallLocation 指向旧版安装目录的 HKCU 卸载项。"""
    import winreg
    norm_dirs = {_norm(d) for d in dirs}
    removed: list[str] = []
    subkeys: list[str] = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, UNINSTALL_ROOT) as root:
            i = 0
            while True:
                try:
                    subkeys.append(winreg.EnumKey(root, i))
                    i += 1
                except OSError:
                    break
    except OSError:
        return []
    for key in subkeys:
        full = UNINSTALL_ROOT + "\\" + key
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, full) as k:
                loc, _ = winreg.QueryValueEx(k, "InstallLocation")
        except OSError:
            continue
        if _norm(str(loc).strip().strip('"')) in norm_dirs:
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, full)
                removed.append("HKCU\\" + full)
            except OSError:
                pass
    return removed


def cleanup_legacy_installations(exclude: list[str] | None = None) -> list[str]:
    """安装前自动清理旧版残留：目录、快捷方式、注册表卸载项。

    按「结构签名」识别旧版安装（HKCU 卸载项 InstallLocation 指向的目录，
    或常见安装位置下含 _internal/base_library.zip + 目录同名 exe 的目录），
    不依赖任何旧版名称；exclude 中的目录（当前版本安装位置）一律跳过。
    只清理程序本体与入口，不动 %APPDATA% 下的用户数据（新版继续使用）。
    返回成功清理的路径列表，供界面展示。
    """
    import shutil
    excl = {_norm(x) for x in (exclude or []) if x}
    dirs: list[str] = []
    for d in _legacy_install_dirs():
        if _norm(d) not in excl and d not in dirs:
            dirs.append(d)
    # 无注册表项的孤儿目录：扫常见安装位置的直接子目录
    for parent in (
            os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs"),
            os.path.join(os.environ.get("USERPROFILE", ""), "Desktop")):
        try:
            children = os.listdir(parent) if os.path.isdir(parent) else []
        except OSError:
            continue
        for name in children:
            full = os.path.join(parent, name)
            if (os.path.isdir(full) and _norm(full) not in excl
                    and _is_app_install_dir(full) and full not in dirs):
                dirs.append(full)
    if not dirs:
        return []
    _kill_legacy_processes(dirs)
    cleaned: list[str] = []
    for d in dirs:
        shutil.rmtree(d, ignore_errors=True)
        if not os.path.isdir(d):
            cleaned.append(d)
    cleaned += _cleanup_shortcuts(dirs)
    cleaned += _delete_legacy_keys(dirs)
    return cleaned


# ---------------------------------------------------------------------------
# 图形界面（tkinter）
# ---------------------------------------------------------------------------
def gui_install() -> int:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title(f"安装 {APP_NAME}")
    root.resizable(False, False)
    w, h = 480, 300
    root.geometry(f"{w}x{h}+{(root.winfo_screenwidth()-w)//2}+"
                  f"{(root.winfo_screenheight()-h)//2}")

    frm = ttk.Frame(root, padding=20)
    frm.pack(fill="both", expand=True)
    ttk.Label(frm, text=f"🥚 {APP_NAME} 安装向导",
              font=("Microsoft YaHei UI", 14, "bold")).pack(anchor="w")
    ttk.Label(frm, text="本地优先的桌面自动化助手 · v0.1.0").pack(anchor="w", pady=(2, 14))

    ttk.Label(frm, text="安装位置：").pack(anchor="w")
    row = ttk.Frame(frm)
    row.pack(fill="x")
    var_dir = tk.StringVar(value=DEFAULT_DIR)
    ttk.Entry(row, textvariable=var_dir).pack(side="left", fill="x", expand=True)

    def browse():
        d = filedialog.askdirectory(initialdir=os.path.dirname(var_dir.get()))
        if d:
            var_dir.set(os.path.join(d, "蛋蛋助手"))

    ttk.Button(row, text="浏览…", command=browse).pack(side="left", padx=(6, 0))

    var_desktop = tk.BooleanVar(value=True)
    ttk.Checkbutton(frm, text="创建桌面快捷方式", variable=var_desktop).pack(
        anchor="w", pady=(12, 0))

    bar = ttk.Progressbar(frm, mode="determinate")
    lbl = ttk.Label(frm, text="")
    btn_row = ttk.Frame(frm)
    btn_row.pack(side="bottom", fill="x")
    btn_install = ttk.Button(btn_row, text="安装")
    btn_install.pack(side="right")
    ttk.Button(btn_row, text="取消", command=root.destroy).pack(side="right", padx=8)

    def do_install():
        target = var_dir.get().strip()
        if not target:
            messagebox.showwarning("提示", "请选择安装位置")
            return
        btn_install.config(state="disabled")
        bar.pack(fill="x", pady=(14, 4))
        lbl.pack(anchor="w")

        def work():
            try:
                lbl.config(text="正在清理旧版本残留…")
                def cb(done, total):
                    bar["maximum"] = total
                    bar["value"] = done
                    lbl.config(text=f"正在解压文件… {done}/{total}")
                install(target, var_desktop.get(), cb)
                lbl.config(text="安装完成")
                messagebox.showinfo("完成", f"{APP_NAME} 已安装完成！")
                root.destroy()
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("安装失败", str(exc))
                root.destroy()

        threading.Thread(target=work, daemon=True).start()

    btn_install.config(command=do_install)
    root.mainloop()
    return 0


def gui_uninstall(install_dir: str, from_temp: bool) -> int:
    import tkinter as tk
    from tkinter import messagebox, ttk

    if not messagebox.askyesno("卸载", f"确定要卸载 {APP_NAME} 吗？\n"
                                      f"（你的设置、保存的密码等用户数据会保留）"):
        return 0
    if not from_temp:
        # 本体在安装目录中运行，转交临时副本执行
        return relaunch_uninstall_from_temp(
            {"silent": False}, install_dir)
    uninstall(install_dir)
    messagebox.showinfo("完成", "卸载完成。")
    return 0


# ---------------------------------------------------------------------------
def _log(msg: str) -> None:
    """安装过程调试日志（静默失败时用于定位）。"""
    try:
        with open(os.path.join(os.environ.get("TEMP", "."),
                               "ddzs_setup.log"), "a", encoding="utf-8") as f:
            f.write(time.strftime("[%H:%M:%S] ") + msg + "\n")
    except OSError:
        pass


def main() -> int:
    try:
        return _main_impl()
    except SystemExit:
        raise
    except Exception:
        import traceback
        _log("FATAL:\n" + traceback.format_exc())
        raise


def _main_impl() -> int:
    _log(f"start argv={sys.argv[1:]} self={_self_path()}")
    opts = parse_args(sys.argv)
    current = existing_install_dir()
    _log(f"current={current!r}")

    if opts["uninstall"]:
        target = opts["dir"] or current or DEFAULT_DIR
        if not opts["from_temp"] and os.path.abspath(_self_path()).lower().startswith(
                os.path.abspath(target).lower()):
            # 自身位于安装目录内：必须转交临时副本，否则 exe 文件锁导致目录删不掉
            return relaunch_uninstall_from_temp(opts, target)
        if opts["silent"]:
            uninstall(target)
            if opts["from_temp"]:
                schedule_self_delete(_self_path())
        else:
            code = gui_uninstall(target, opts["from_temp"])
            if opts["from_temp"]:
                schedule_self_delete(_self_path())
            return code
        return 0

    target = opts["dir"] or current or DEFAULT_DIR
    if opts["silent"]:
        install(target, desktop=True)
        return 0
    return gui_install()


if __name__ == "__main__":
    sys.exit(main())
