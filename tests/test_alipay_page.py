# -*- coding: utf-8 -*-
"""支付宝页交互回归：滚动容器防遮挡、一键接入入口、接入向导免密钥。"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import (  # noqa: E402
    QApplication, QMessageBox, QScrollArea,
)

from dandanzhushou.config import Settings  # noqa: E402
from dandanzhushou.ui.alipay_page import AlipayPage  # noqa: E402

app = QApplication.instance() or QApplication([])


def test_page_uses_scroll_area_and_single_entry_button():
    page = AlipayPage(Settings())
    assert page.findChild(QScrollArea) is not None
    assert page.btn_auth.text() == "一键接入支付宝"
    assert page.manual_row.isVisibleTo(page) is False
    page.resize(820, 480)


def test_config_group_collapsed_by_default_and_wizard_opens():
    page = AlipayPage(Settings())
    assert page.box_cfg.isVisibleTo(page) is False
    page._open_wizard()
    assert page.box_cfg.isVisibleTo(page) is True


def test_one_click_without_credentials_explains_instead_of_starting(monkeypatch):
    page = AlipayPage(Settings())
    hit = {}
    monkeypatch.setattr(
        QMessageBox, "warning",
        lambda *args, **kwargs: hit.setdefault("text", args[2] if len(args) > 2 else ""))
    page._start_one_click()
    assert "接入向导" in hit.get("text", "")
    assert page._cb_server is None


def test_wizard_opens_without_devkey():
    """接入向导对所有人开放：无需密钥、无需解锁。"""
    page = AlipayPage(Settings())
    assert page.box_cfg.isVisibleTo(page) is False
    page._open_wizard()
    assert page.box_cfg.isVisibleTo(page) is True
    assert page._cfg_open is True


def test_local_import_group_and_paste_toggle():
    """本地账单导入对所有用户开放，支持文件与粘贴两种入口。"""
    page = AlipayPage(Settings())
    assert page.btn_import.isVisibleTo(page) is True
    assert page.paste_bill_box.isVisibleTo(page) is False
    page._toggle_paste_bill()
    assert page.paste_bill_box.isVisibleTo(page) is True
