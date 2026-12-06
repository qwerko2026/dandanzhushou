# -*- coding: utf-8 -*-
"""任务执行前的一次性登录信息收集对话框。

最小必要原则：
- 任务缺哪些站点才问哪些，多个站点一次性问齐（执行中不再打断）；
- 默认「仅本次内存使用」，用户显式勾选后才加密写入凭据库；
- 取消即整个任务不启动，不保留任何输入。
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QGroupBox, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)


class _SiteBox(QGroupBox):
    """单个站点的用户名/口令输入区。"""

    def __init__(self, site: str, fields: list[str], purpose: str) -> None:
        super().__init__(site)
        self.site = site
        form = QFormLayout()

        self.username: QLineEdit | None = None
        if "username" in fields:
            self.username = QLineEdit()
            self.username.setPlaceholderText("登录用户名 / 手机号 / 邮箱")
            form.addRow("用户名", self.username)

        self.secret: QLineEdit | None = None
        if "secret" in fields:
            secret_row = QHBoxLayout()
            self.secret = QLineEdit()
            self.secret.setEchoMode(QLineEdit.EchoMode.Password)
            self.secret.setPlaceholderText("登录口令")
            btn_show = QPushButton("显示")
            btn_show.setCheckable(True)
            btn_show.setFixedWidth(52)
            btn_show.toggled.connect(self._toggle_secret)
            secret_row.addWidget(self.secret)
            secret_row.addWidget(btn_show)
            form.addRow("口令", secret_row)

        self.remember = QCheckBox("保存到凭据库（AES-256-GCM 加密落盘）；"
                                  "不勾选则仅本次任务在内存中使用")
        self.remember.setChecked(False)
        form.addRow("", self.remember)

        self.purpose = QLineEdit(purpose)
        self.purpose.setEnabled(False)
        self.remember.toggled.connect(self.purpose.setEnabled)
        form.addRow("用途", self.purpose)

        self.setLayout(form)

    def _toggle_secret(self, shown: bool) -> None:
        if self.secret is not None:
            self.secret.setEchoMode(QLineEdit.EchoMode.Normal
                                    if shown else QLineEdit.EchoMode.Password)

    def collect(self) -> dict | None:
        username = self.username.text().strip() if self.username else ""
        secret = self.secret.text() if self.secret else ""
        if self.username is not None and not username:
            return None
        if self.secret is not None and not secret:
            return None
        return {
            "site": self.site,
            "username": username,
            "secret": secret,
            "remember": self.remember.isChecked(),
            "purpose": self.purpose.text().strip(),
        }


class CredentialDialog(QDialog):
    def __init__(self, task_name: str, requests: list[dict],
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("任务需要登录信息")
        self.setMinimumWidth(520)
        self._boxes: list[_SiteBox] = []

        root = QVBoxLayout(self)
        intro = QLabel(
            f"任务「{task_name}」需要以下网站/系统的登录信息才能继续。\n"
            "信息仅用于本次自动登录填写，全程在本机处理，不会上传。")
        intro.setWordWrap(True)
        root.addWidget(intro)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        host = QWidget()
        host_layout = QVBoxLayout(host)
        for req in requests:
            box = _SiteBox(req.get("site", ""), req.get("fields", []),
                           req.get("purpose", ""))
            host_layout.addWidget(box)
            self._boxes.append(box)
        host_layout.addStretch(1)
        scroll.setWidget(host)
        root.addWidget(scroll, 1)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                                QDialogButtonBox.StandardButton.Cancel)
        btns.button(QDialogButtonBox.StandardButton.Ok).setText("提交并开始执行")
        btns.button(QDialogButtonBox.StandardButton.Cancel).setText("取消，不执行")
        btns.accepted.connect(self._accept_if_complete)
        btns.rejected.connect(self.reject)
        root.addWidget(btns)

    def _accept_if_complete(self) -> None:
        for box in self._boxes:
            if box.collect() is None:
                box.setFocus()
                return
        self.accept()

    def result_items(self) -> list[dict]:
        return [b.collect() for b in self._boxes if b.collect() is not None]

    @classmethod
    def ask(cls, parent: QWidget | None, task_name: str,
            requests: list[dict]) -> list[dict] | None:
        """模态询问；用户取消/关闭返回 None。"""
        dlg = cls(task_name, requests, parent)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        items = dlg.result_items()
        return items or None
