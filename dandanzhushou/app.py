# -*- coding: utf-8 -*-
"""应用装配：QApplication 初始化、协议门禁、引导向导、主窗口。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from PySide6.QtCore import QLockFile, Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from dandanzhushou import APP_NAME, ORG_NAME
from dandanzhushou.config import DATA_DIR, Settings
from dandanzhushou.ui import theme
from dandanzhushou.ui.first_run import AgreementDialog, OnboardingWizard
from dandanzhushou.ui.main_window import MainWindow

_ASSETS = Path(__file__).resolve().parent.parent / "assets"


def _start_net_boost(settings: Settings):
    """在创建内置浏览器之前挂上内置加速代理。

    WebView2（Chromium）的代理参数只在浏览器进程启动时读取，所以必须赶在
    第一次打开网页之前写入环境变量。返回代理实例（供退出时停止）；未启用
    或启动失败时返回 None，应用照常运行。
    """
    user_proxy = (settings.proxy_url or "").strip()
    if not user_proxy and not settings.net_boost:
        return None

    proxy_url = user_proxy
    proxy = None
    if not proxy_url:
        from dandanzhushou.core.automation import net_boost
        proxy = net_boost.start()
        if proxy is None:
            return None
        proxy_url = proxy.url

    # 网页模块在第一次打开网页时读取这个变量（见 web_ops._web_proxy）
    os.environ["DDZS_WEB_PROXY"] = proxy_url
    return proxy



def _find_icon() -> str:
    for name in ("logo.svg", "logo.png", "dandanzhushou.ico"):
        p = _ASSETS / name
        if p.exists():
            return str(p)
    return ""


def run() -> int:
    # 配置先于 QApplication 读取：代理地址必须在 WebView2 首次创建前就绪
    settings = Settings.load()

    # 高 DPI（Qt6 默认开启，显式设置取整策略即可）
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setOrganizationName(ORG_NAME)
    icon_path = _find_icon()
    if icon_path:
        app.setWindowIcon(QIcon(icon_path))

    # ---- 单实例互斥：同一用户数据目录只允许一个 GUI 进程 ----
    # 两个实例并发启动时，Qt 对话框与系统 COM 组件会在 UI 同步调用期间
    # 互相触发 RPC_E_CANTCALLOUT_ININPUTSYNCCALL(0x8001010d)，表现为其中一个
    # 实例静默退出。互斥必须先于协议弹窗、代理线程与主窗口生效。
    instance_lock = QLockFile(str(DATA_DIR / "instance.lock"))
    instance_lock.setStaleLockTime(30_000)
    if not instance_lock.tryLock(200):
        QMessageBox.information(
            None, APP_NAME,
            "蛋蛋助手已在运行。\n\n"
            "为避免多个实例同时操作配置与系统组件，本次启动已取消；"
            "请切换到已打开的窗口。")
        return 0

    net_boost = _start_net_boost(settings)

    theme.apply_theme(app, settings.theme)

    # ---- 门禁 1：用户协议 + 隐私政策（强制同意）----
    if not settings.agreement_current():
        dlg = AgreementDialog(settings)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            QMessageBox.information(None, "已退出",
                                    "您未同意协议，蛋蛋助手 将退出。")
            return 0

    # ---- 门禁 2：首次启动交互式引导 ----
    if not settings.onboarding_done:
        wizard = OnboardingWizard(settings)
        if wizard.exec() != QDialog.DialogCode.Accepted:
            return 0
        theme.apply_theme(app, settings.theme)

    window = MainWindow(app, settings)
    if icon_path:
        window.setWindowIcon(QIcon(icon_path))
    window.show()
    try:
        return app.exec()
    finally:
        if net_boost is not None:
            net_boost.stop()
