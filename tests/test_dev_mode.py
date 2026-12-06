# -*- coding: utf-8 -*-
"""开放访问回归测试：开发者模式已彻底移除。

AI 引擎、开放 API、监控/凭据库/审计日志等原「开发者模式」专属模块，
现在对全部用户默认开放，不再有启动密钥、白名单或角色前置校验。
"""
import importlib.util
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from dandanzhushou.config import Settings  # noqa: E402
from dandanzhushou.security.vault import Vault  # noqa: E402
from dandanzhushou.ui.settings_page import SettingsPage  # noqa: E402

app = QApplication.instance() or QApplication([])


def test_devkey_module_removed():
    assert importlib.util.find_spec("dandanzhushou.security.devkey") is None


def test_settings_page_shows_ai_and_api_for_everyone():
    page = SettingsPage(Settings(), Vault("standard"))
    app.processEvents()
    assert page.box_ai.isVisibleTo(page) is True
    assert page.box_api.isVisibleTo(page) is True
    # 不再存在启动密钥输入框与解锁按钮
    assert not hasattr(page, "edt_dev_key")
    assert not hasattr(page, "btn_dev_unlock")


def test_standard_user_can_enable_api_without_permission_check():
    settings = Settings()
    settings.role = "standard"
    page = SettingsPage(settings, Vault("standard"))
    page.chk_api.setChecked(True)
    app.processEvents()
    assert page.chk_api.isChecked() is True
    assert page.box_api.isVisibleTo(page) is True


def test_main_window_shows_all_nav_pages():
    from dandanzhushou.ui.main_window import MainWindow

    settings = Settings()
    settings.agreement_accepted = True
    settings.onboarding_done = True
    win = MainWindow(app, settings)
    app.processEvents()
    try:
        for index in range(len(win.nav_buttons)):
            assert win.nav_buttons[index].isVisibleTo(win) is True
    finally:
        win.close()
        win.web.close()
        app.processEvents()
