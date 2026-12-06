# -*- coding: utf-8 -*-
"""一键生成蛋蛋助手 Windows 安装程序（无需 Inno Setup/NSIS，零外部下载）。

前置：先完成 PyInstaller 打包（python build_windows.py 或直接 pyinstaller 命令）。
产物：installer_output/蛋蛋助手-Setup-x64.exe
     支持图形向导与 /VERYSILENT 静默安装。
"""
from __future__ import annotations

import lzma
import os
import struct
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIST_APP = ROOT / "dist" / "蛋蛋助手"
PAYLOAD = ROOT / "build" / "payload.zip"
BOOTSTRAP = ROOT / "installer_bootstrap" / "bootstrap.py"
OUT_DIR = ROOT / "installer_output"
OUT_EXE = OUT_DIR / "蛋蛋助手-Setup-x64.exe"
ICO = ROOT / "assets" / "dandanzhushou.ico"
MAGIC = b"DDZSPAY1"


def assert_dist_complete() -> None:
    """确认 dist/蛋蛋助手 是「已构建完成」的，而不是正在被 PyInstaller 拷贝的半成品。

    踩过的坑：build_windows.py 还在往 dist 里拷文件时另一条命令就跑了本脚本，
    打包出的 payload 里只剩半份 PySide6，其它包（base_library.zip / python3xx.dll /
    llama_cpp / numpy / cryptography）全丢，装完程序报「找不到模块」。这里用
    PyInstaller 必然产出的两个标志物做闸门。
    """
    if not DIST_APP.exists():
        raise SystemExit("未找到 dist/蛋蛋助手，请先运行：python build_windows.py")
    internal = DIST_APP / "_internal"
    missing = [name for name in ("base_library.zip",) if not (internal / name).exists()]
    if not missing and not list(internal.glob("python3*.dll")):
        missing.append("python3*.dll")
    if missing:
        raise SystemExit(
            "dist/蛋蛋助手 不完整（缺 " + "、".join(missing) + "），"
            "可能 PyInstaller 仍在写入。请等它结束（或重跑 python build_windows.py）后重试。")


def make_payload() -> None:
    """把 dist/蛋蛋助手 压成 ZIP(LZMA)——对 Qt DLL 压缩率高，依赖标准库。"""
    assert_dist_complete()
    PAYLOAD.parent.mkdir(parents=True, exist_ok=True)
    files = [p for p in DIST_APP.rglob("*") if p.is_file()]
    total = len(files)
    print(f"[payload] LZMA 压缩 {total} 个文件中（约需 1-3 分钟）…", flush=True)
    with zipfile.ZipFile(PAYLOAD, "w", compression=zipfile.ZIP_LZMA,
                         compresslevel=lzma.PRESET_DEFAULT | lzma.PRESET_EXTREME) as zf:
        for i, p in enumerate(files, 1):
            zf.write(p, p.relative_to(DIST_APP))
            if i % 200 == 0:
                print(f"  {i}/{total}", flush=True)
    mb = PAYLOAD.stat().st_size / 1024 / 1024
    src_mb = sum(p.stat().st_size for p in files) / 1024 / 1024
    print(f"[payload] {src_mb:.0f}MB -> {mb:.0f}MB")


def build_bootstrap_exe() -> Path:
    """PyInstaller onefile 构建安装器引导程序。"""
    out = ROOT / "dist" / "蛋蛋助手SetupBootstrap.exe"
    args = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--windowed",
        "--name", "蛋蛋助手SetupBootstrap",
        "--icon", str(ICO),
        "--distpath", str(ROOT / "dist"),
        "--workpath", str(ROOT / "build" / "bootstrap"),
        "--specpath", str(ROOT / "build"),
        str(BOOTSTRAP),
    ]
    print("[bootstrap] PyInstaller 构建中…", flush=True)
    subprocess.run(args, cwd=ROOT, check=True)
    return out


def append_payload(bootstrap_exe: Path) -> None:
    """把 payload.zip 追加到引导 exe 尾部：<zip> + uint64长度 + 'DDZS'。"""
    OUT_DIR.mkdir(exist_ok=True)
    payload = PAYLOAD.read_bytes()
    data = bootstrap_exe.read_bytes() + payload + struct.pack("<Q", len(payload)) + MAGIC[:4]
    OUT_EXE.write_bytes(data)
    print(f"[done] 安装程序：{OUT_EXE}（{OUT_EXE.stat().st_size / 1024 / 1024:.0f}MB）")


def main() -> None:
    make_payload()
    exe = build_bootstrap_exe()
    append_payload(exe)
    print("\n静默安装测试命令：")
    print(f'  "{OUT_EXE}" /VERYSILENT')
    print('静默卸载：')
    print(r'  "%LOCALAPPDATA%\Programs\蛋蛋助手\蛋蛋助手Installer.exe" /UNINSTALL /VERYSILENT')


if __name__ == "__main__":
    main()
