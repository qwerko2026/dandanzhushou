# -*- coding: utf-8 -*-
"""Windows 一键构建脚本。

步骤：
1. 从 assets/logo.svg 生成多尺寸 logo.png 与 dandanzhushou.ico；
2. 使用 PyInstaller 打包（含 PySide6 界面、pythonnet 与内置浏览器
   WebView2 托管程序集）；
3. 输出 dist/蛋蛋助手/，可直接配合 installer/dandanzhushou.iss 制作安装包。

用法：
    pip install pyinstaller
    python build_windows.py
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ASSETS = ROOT / "assets"
ICO = ASSETS / "dandanzhushou.ico"
SVG = ASSETS / "logo.svg"


def _draw_png(size: int) -> bytes:
    """用 QPainter 直接绘制图标（深色圆角底 + 蛋 + 蓝色抓痕），返回 PNG 字节。"""
    import struct
    from PySide6.QtCore import QBuffer, QByteArray, QPointF, QRectF, Qt
    from PySide6.QtGui import (
        QBrush, QColor, QFont, QLinearGradient, QPainter, QPainterPath,
        QPen, QPixmap,
    )

    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    u = size / 256.0  # 设计稿基准 256

    # 圆角深色底
    rect = QRectF(8 * u, 8 * u, 240 * u, 240 * u)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#1e2530"))
    p.drawRoundedRect(rect, 52 * u, 52 * u)

    # 蛋（竖向渐变椭圆）
    grad = QLinearGradient(0, 34 * u, 0, 210 * u)
    grad.setColorAt(0, QColor("#ffffff"))
    grad.setColorAt(1, QColor("#dfe6ff"))
    p.setBrush(QBrush(grad))
    p.drawEllipse(QPointF(128 * u, 122 * u), 74 * u, 88 * u)

    # 抓痕裂纹
    crack = QPainterPath(QPointF(128 * u, 44 * u))
    crack.lineTo(112 * u, 86 * u)
    crack.lineTo(138 * u, 104 * u)
    crack.lineTo(116 * u, 138 * u)
    crack.lineTo(140 * u, 158 * u)
    pen = QPen(QColor("#2f6bff"), max(2.0, 9 * u))
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.drawPath(crack)

    # 小尺寸不画细节，避免糊成一团
    if size >= 48:
        pen2 = QPen(QColor("#9bbbff"), max(1.5, 6 * u))
        pen2.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen2)
        p.drawLine(QPointF(150 * u, 52 * u), QPointF(142 * u, 84 * u))
        p.drawLine(QPointF(106 * u, 54 * u), QPointF(118 * u, 84 * u))

        # 高光
        p.setBrush(QColor(255, 255, 255, 190))
        p.setPen(Qt.PenStyle.NoPen)
        p.save()
        p.translate(100 * u, 80 * u)
        p.rotate(-18)
        p.drawEllipse(QPointF(0, 0), 10 * u, 20 * u)
        p.restore()

    p.end()

    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QBuffer.OpenModeFlag.WriteOnly)
    pm.save(buf, "PNG")
    return bytes(ba)


def _pngs_to_ico(pngs: list[tuple[int, bytes]], out_path) -> None:
    """把多尺寸 PNG 打包成单个 ICO（PNG 压缩条目，Windows Vista+ 支持）。"""
    import struct

    header = struct.pack("<HHH", 0, 1, len(pngs))
    entries = bytearray()
    images = bytearray()
    offset = 6 + 16 * len(pngs)
    for size, data in pngs:
        w = 0 if size >= 256 else size  # 256 用 0 表示
        entries += struct.pack("<BBBBHHII", w, w, 0, 0, 1, 32, len(data), offset)
        images += data
        offset += len(data)
    Path(out_path).write_bytes(header + bytes(entries) + bytes(images))


def make_icon() -> None:
    """生成多尺寸 dandanzhushou.ico 与 256px logo.png。"""
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    sizes = [16, 24, 32, 48, 64, 128, 256]
    pngs = [(s, _draw_png(s)) for s in sizes]
    _pngs_to_ico(pngs, ICO)
    (ASSETS / "logo.png").write_bytes(pngs[-1][1])
    print(f"[icon] 已生成：{ICO}（{len(sizes)} 个尺寸）")


def run_pyinstaller() -> None:
    args = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        "--name", "蛋蛋助手",
        "--windowed",
        "--icon", str(ICO),
        # PySide6 体积大但必须完整收集（界面框架）
        "--collect-all", "PySide6",
        # 内置浏览器内核：pythonnet 桥接 + WebView2 托管/原生程序集
        "--collect-all", "pythonnet",
        "--collect-all", "clr_loader",
        "--hidden-import", "clr",
        "--add-data",
        f"{ROOT / 'dandanzhushou' / 'libs'}{os.pathsep}dandanzhushou/libs",
        "--collect-data", "dandanzhushou",
        "main.py",
    ]
    # 本地 AI 大脑：llama-cpp-python 含原生 DLL 与依赖（gguf/jinja2 模板/
    # diskcache/numpy），缺一会在用户机器上 import 失败；未安装时退化为
    # 不带本地大脑的安装包（应用内引导用户安装/下载）并给出提示
    import importlib.util
    for pkg in ("llama_cpp", "gguf", "diskcache", "jinja2", "markupsafe",
                "numpy"):
        if importlib.util.find_spec(pkg) is not None:
            args[args.index("main.py"):args.index("main.py")] = [
                "--collect-all", pkg]
        else:
            print(f"[warn] 未检测到 {pkg}，打包将不包含本地大脑相关组件")
    print("[2/3] PyInstaller 打包中（首次较慢）…")
    subprocess.run(args, cwd=ROOT, check=True)
    # 发布方预置接入凭据：存在时随包分发到 exe 同目录，普通用户开箱即可一键接入
    preset = ROOT / "alipay_preset.json"
    if preset.exists():
        import shutil
        shutil.copy2(preset, ROOT / "dist" / "蛋蛋助手" / "alipay_preset.json")
        print("[preset] 已将 alipay_preset.json 随包分发（普通用户开箱即可一键接入）")
    print("[3/3] 完成。输出目录：dist/蛋蛋助手")
    print("接下来可用 Inno Setup 编译 installer/dandanzhushou.iss 生成一键安装包。")


if __name__ == "__main__":
    make_icon()
    run_pyinstaller()
