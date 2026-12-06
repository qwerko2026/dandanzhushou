# -*- coding: utf-8 -*-
"""设置页：外观、角色权限、AI、自动化偏好、开放 API、数据管理、法律文本。

AI 引擎与开放 API 对全部用户开放：不存在开发者模式、启动密钥或白名单，
任何用户都可以直接配置本地大脑、外部接口与 RESTful API。
"""
from __future__ import annotations

import secrets
from pathlib import Path

from PySide6.QtCore import QObject, QThread, Signal, Slot
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QFormLayout, QFrame,
    QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
    QProgressBar, QPushButton, QScrollArea, QSpinBox, QTextBrowser,
    QVBoxLayout, QWidget, QDialog, QDialogButtonBox,
)

from dandanzhushou.ai import brain
from dandanzhushou.config import DATA_DIR, TASKS_DIR, VAULT_FILE
from dandanzhushou.security import access, apikey, audit
from dandanzhushou.security.access import PermissionError_
from dandanzhushou.ui.first_run import OnboardingWizard, _LEGAL_DIR

_AI_BACKENDS = [
    ("本地 AI 大脑（默认，模型下载后完全离线）", "brain"),
    ("自定义本地 GGUF 模型（离线）", "local"),
    ("外部 AI 兼容接口（需联网）", "remote"),
]

# 「退养」区：wait 超时后仍在运行的下载/测试线程挂到这里，自然结束后释放。
# 带着运行中的 QThread 销毁对象（随窗口退出）会让 Qt 直接 abort 崩溃。
_RETIRING: list[tuple[QThread, object]] = []


def _retire_thread(thread: QThread, worker: object) -> None:
    try:
        thread.setParent(None)
    except RuntimeError:
        return
    _RETIRING.append((thread, worker))

    def _release() -> None:
        try:
            _RETIRING.remove((thread, worker))
        except ValueError:
            pass

    thread.finished.connect(_release)


class _RemoteTestWorker(QObject):
    """后台发起外部接口连通性测试（GUI 线程同步等待会冻结界面最长 25s）。"""
    ok = Signal(str)
    err = Signal(str)
    done = Signal()

    def __init__(self, base_url: str, key: str, model: str) -> None:
        super().__init__()
        self._base_url, self._key, self._model = base_url, key, model

    @Slot()
    def run(self) -> None:
        try:
            from dandanzhushou.ai.remote_llm import RemoteLLM
            reply = RemoteLLM(self._base_url, self._key, self._model,
                              timeout=(5, 20)).test_connection()
        except Exception as exc:  # noqa: BLE001 - 任何失败都回给界面提示
            self.err.emit(str(exc))
        else:
            self.ok.emit(str(reply))
        self.done.emit()


class LegalViewer(QDialog):
    def __init__(self, title: str, md_path: Path, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumSize(700, 560)
        layout = QVBoxLayout(self)
        browser = QTextBrowser()
        browser.setMarkdown(md_path.read_text(encoding="utf-8"))
        layout.addWidget(browser)
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        btns.rejected.connect(self.reject)
        btns.button(QDialogButtonBox.StandardButton.Close).clicked.connect(self.accept)
        layout.addWidget(btns)


class SettingsPage(QWidget):
    saved = Signal()

    def __init__(self, settings, vault, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.settings = settings
        self.vault = vault

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll)
        body = QWidget()
        scroll.setWidget(body)
        root = QVBoxLayout(body)
        root.setContentsMargins(24, 18, 24, 16)
        root.setSpacing(12)

        title = QLabel("设置")
        title.setObjectName("PageTitle")
        root.addWidget(title)

        # ---- 外观 ----
        box_ui = QGroupBox("外观")
        f = QFormLayout(box_ui)
        self.cmb_theme = QComboBox()
        self.cmb_theme.addItems(["light", "dark"])
        self.cmb_theme.setCurrentText(settings.theme)
        f.addRow("主题", self.cmb_theme)
        root.addWidget(box_ui)

        # ---- 权限 ----
        box_role = QGroupBox("角色与权限（最小权限原则）")
        f = QFormLayout(box_role)
        self.cmb_role = QComboBox()
        for key, label in access.ROLE_LABELS.items():
            self.cmb_role.addItem(label, key)
        self.cmb_role.setCurrentIndex(0 if settings.role == "standard" else 1)
        f.addRow("当前角色", self.cmb_role)
        f.addRow("", QLabel("标准用户无法永久删除文件、导出凭据、清空数据或管理 API。"))
        root.addWidget(box_role)

        # ---- AI ----
        box_ai = QGroupBox("AI 引擎（本地大脑 / 自定义模型 / 外部兼容接口）")
        self.box_ai = box_ai
        grid = QGridLayout(box_ai)
        self.chk_ai = QCheckBox("启用 AI 自然语言功能")
        self.chk_ai.setChecked(settings.ai_enabled)
        grid.addWidget(self.chk_ai, 0, 0, 1, 3)

        grid.addWidget(QLabel("AI 后端"), 1, 0)
        self.cmb_backend = QComboBox()
        for label, key in _AI_BACKENDS:
            self.cmb_backend.addItem(label, key)
        idx = max(0, self.cmb_backend.findData(settings.ai_backend))
        self.cmb_backend.setCurrentIndex(idx)
        grid.addWidget(self.cmb_backend, 1, 1, 1, 2)

        grid.addWidget(QLabel("本地模型(GGUF)"), 2, 0)
        self.edt_model = QLineEdit(settings.local_model_path)
        self.edt_model.setPlaceholderText("仅「自定义本地 GGUF」后端需要；默认大脑无需填写")
        grid.addWidget(self.edt_model, 2, 1)
        btn_browse = QPushButton("浏览…")
        btn_browse.clicked.connect(self._pick_model)
        grid.addWidget(btn_browse, 2, 2)

        grid.addWidget(QLabel("外部接口地址"), 3, 0)
        self.edt_base_url = QLineEdit(settings.remote_base_url)
        self.edt_base_url.setPlaceholderText("https://api.deepseek.com/v1（OpenAI 兼容地址）")
        grid.addWidget(self.edt_base_url, 3, 1, 1, 2)
        grid.addWidget(QLabel("模型名称"), 4, 0)
        self.edt_remote_model = QLineEdit(settings.remote_model)
        self.edt_remote_model.setPlaceholderText(
            "如 deepseek-chat / deepseek-reasoner / qwen-plus / glm-4-flash")
        grid.addWidget(self.edt_remote_model, 4, 1, 1, 2)
        grid.addWidget(QLabel("API 密钥"), 5, 0)
        key_row = QHBoxLayout()
        self.edt_api_key = QLineEdit()
        self.edt_api_key.setEchoMode(QLineEdit.EchoMode.Password)
        if apikey.has_api_key():
            self.edt_api_key.setPlaceholderText("已保存（留空保存则保持原密钥不变）")
        else:
            self.edt_api_key.setPlaceholderText("sk-...（AES-256 加密保存，不写明文）")
        key_row.addWidget(self.edt_api_key)
        self.btn_test_remote = QPushButton("测试连接")
        self.btn_test_remote.clicked.connect(self._test_remote)
        key_row.addWidget(self.btn_test_remote)
        grid.addLayout(key_row, 5, 1, 1, 2)
        lbl_remote_note = QLabel(
            "外部接口为可选项：仅在你主动选择并保存后才会联网，对话内容将发送至上述地址；"
            "外部 AI 与本地大脑使用同一份步骤白名单（文件/网页/应用/屏幕视觉/键鼠），"
            "输出不在白名单内的步骤会被拒绝。屏幕识别也只发送 OCR 文字、不发送截图；"
            "调用失败时若本机已下载大脑模型则自动离线兜底。")
        lbl_remote_note.setWordWrap(True)
        lbl_remote_note.setObjectName("Caption")
        grid.addWidget(lbl_remote_note, 6, 0, 1, 3)

        # ---- 本地 AI 大脑 ----
        _default_gb = brain.get_model(brain.DEFAULT_BRAIN_MODEL).size / 1_073_741_824
        self.chk_brain = QCheckBox(
            "启用本地 AI 大脑：由语言模型自己理解语义并规划任务"
            f"（不再依赖关键词；首次自动下载约 {_default_gb:.1f}GB 模型，之后完全离线）")
        # 恢复配置时不要触发「是否下载」弹窗，弹窗只响应用户手动勾选
        self.chk_brain.blockSignals(True)
        self.chk_brain.setChecked(settings.local_brain_enabled)
        self.chk_brain.blockSignals(False)
        self.chk_brain.toggled.connect(self._on_brain_toggled)
        grid.addWidget(self.chk_brain, 8, 0, 1, 3)
        self.lbl_brain = QLabel()
        self.lbl_brain.setWordWrap(True)
        self.lbl_brain.setObjectName("Caption")
        grid.addWidget(self.lbl_brain, 9, 0, 1, 3)
        # 模型选择：注册表里的全部候选（含速度优先/准确率优先/低配备选）
        model_row = QHBoxLayout()
        model_row.addWidget(QLabel("大脑模型："))
        self.cmb_brain_model = QComboBox()
        current_mid = settings.local_brain_model or brain.DEFAULT_BRAIN_MODEL
        current_idx = 0
        for i, (mid, spec) in enumerate(brain.MODEL_REGISTRY.items()):
            mark = "（已下载）" if brain.is_ready(mid) else ""
            self.cmb_brain_model.addItem(f"{spec.label}{mark}", mid)
            if mid == current_mid:
                current_idx = i
        self.cmb_brain_model.setCurrentIndex(current_idx)
        self.cmb_brain_model.currentIndexChanged.connect(
            lambda: self._refresh_brain_status())
        model_row.addWidget(self.cmb_brain_model, 1)
        grid.addLayout(model_row, 10, 0, 1, 3)
        self.prg_brain = QProgressBar()
        self.prg_brain.setRange(0, 100)
        self.prg_brain.setVisible(False)
        grid.addWidget(self.prg_brain, 11, 0, 1, 3)
        brain_row = QHBoxLayout()
        self.btn_brain_download = QPushButton("下载 / 继续下载")
        self.btn_brain_cancel = QPushButton("取消下载")
        self.btn_brain_delete = QPushButton("删除本地模型")
        self.btn_brain_download.clicked.connect(self._brain_download_clicked)
        self.btn_brain_cancel.clicked.connect(self._brain_cancel)
        self.btn_brain_delete.clicked.connect(self._brain_delete)
        brain_row.addWidget(self.btn_brain_download)
        brain_row.addWidget(self.btn_brain_cancel)
        brain_row.addWidget(self.btn_brain_delete)
        brain_row.addStretch(1)
        grid.addLayout(brain_row, 12, 0, 1, 3)
        lbl_brain_note = QLabel(
            "模型从魔搭 ModelScope 国内镜像一次性下载到本机，安装包不因此变大；"
            "模型是唯一的离线规划器：未就绪时对话页会明确提示下载，"
            "不会用关键词规则假装理解。对话内容不会因本地大脑离开电脑。"
            "纯 CPU 下每条指令通常思考约 10-25 秒（首次加载含预热约 40 秒）；"
            "切换模型在保存设置并重启软件后生效。")
        lbl_brain_note.setWordWrap(True)
        lbl_brain_note.setObjectName("Caption")
        grid.addWidget(lbl_brain_note, 13, 0, 1, 3)

        root.addWidget(box_ai)

        # 大脑下载线程（设置页与主窗口同生命周期）
        self._brain_thread: QThread | None = None
        self._brain_worker: brain.BrainDownloadWorker | None = None
        # 「测试连接」后台线程
        self._test_thread: QThread | None = None
        self._test_worker: _RemoteTestWorker | None = None
        self._refresh_brain_status()

        # ---- 自动化偏好 ----
        box_auto = QGroupBox("自动化偏好")
        f = QFormLayout(box_auto)
        self.chk_trash = QCheckBox("删除文件时默认移入回收站（取消则需要管理员权限永久删除）")
        self.chk_trash.setChecked(settings.delete_to_trash)
        f.addRow(self.chk_trash)
        self.chk_vision = QCheckBox(
            "启用屏幕实时识别（AI 可读取并理解当前屏幕文字，支持中英文；"
            "使用 Windows 自带 OCR 在本机离线完成，屏幕图像绝不上传；"
            "启用外部 AI 时仅识别出的文字会发送到你配置的接口）")
        self.chk_vision.setChecked(settings.screen_vision_enabled)
        f.addRow(self.chk_vision)
        self.chk_input = QCheckBox(
            "启用系统级键鼠控制（真实鼠标键盘，可操作任意桌面程序；"
            "「识别文字并点击」需要同时开启本项；运行中把鼠标甩到屏幕左上角可紧急中止）")
        self.chk_input.setChecked(settings.input_control_enabled)
        f.addRow(self.chk_input)
        self.chk_boost = QCheckBox(
            "启用内置网络加速（智能纠正解析结果 + 多条线路自动优选 + 失败换线，"
            "用于网站「有时能打开、有时打不开」的情况；不依赖任何外部节点；"
            "修改后需重启软件生效）")
        self.chk_boost.setChecked(settings.net_boost)
        f.addRow(self.chk_boost)
        self.edt_proxy = QLineEdit(settings.proxy_url)
        self.edt_proxy.setPlaceholderText(
            "可选：填写你自己的加速器/代理，如 http://127.0.0.1:7890"
            "（填写后优先使用它，内置智能代理不再启用；需重启生效）")
        f.addRow("自定义代理", self.edt_proxy)
        self.spn_delay = QSpinBox()
        self.spn_delay.setRange(0, 5000)
        self.spn_delay.setSuffix(" ms")
        self.spn_delay.setValue(settings.step_delay_ms)
        f.addRow("步骤间延时", self.spn_delay)
        root.addWidget(box_auto)

        # ---- 开放 API ----
        box_api = QGroupBox("开放 API（RESTful，供第三方 AI/工具接入）")
        self.box_api = box_api
        grid = QGridLayout(box_api)
        self.chk_api = QCheckBox("启用本地 API 服务")
        self.chk_api.setChecked(settings.api_enabled)
        grid.addWidget(self.chk_api, 0, 0, 1, 3)
        grid.addWidget(QLabel("监听地址"), 1, 0)
        self.edt_host = QLineEdit(settings.api_host)
        grid.addWidget(self.edt_host, 1, 1)
        grid.addWidget(QLabel("端口"), 2, 0)
        self.spn_port = QSpinBox()
        self.spn_port.setRange(1, 65535)
        self.spn_port.setValue(settings.api_port)
        grid.addWidget(self.spn_port, 2, 1)
        self.chk_tls = QCheckBox("启用 TLS 1.3（自动生成本机自签证书，强烈建议保持勾选）")
        self.chk_tls.setChecked(settings.api_tls)
        grid.addWidget(self.chk_tls, 3, 0, 1, 3)
        grid.addWidget(QLabel("访问令牌"), 4, 0)
        self.edt_token = QLineEdit(settings.api_token)
        self.edt_token.setReadOnly(True)
        self.edt_token.setEchoMode(QLineEdit.EchoMode.Password)
        grid.addWidget(self.edt_token, 4, 1)
        token_row = QHBoxLayout()
        btn_regen = QPushButton("重新生成")
        btn_show = QPushButton("显示/复制")
        btn_regen.clicked.connect(self._regen_token)
        btn_show.clicked.connect(self._show_token)
        token_row.addWidget(btn_regen)
        token_row.addWidget(btn_show)
        token_row.addStretch(1)
        grid.addLayout(token_row, 5, 1)
        self.lbl_api_url = QLabel()
        self.lbl_api_url.setObjectName("Caption")
        grid.addWidget(self.lbl_api_url, 6, 0, 1, 3)
        root.addWidget(box_api)

        # ---- 数据管理 ----
        box_data = QGroupBox("数据管理")
        grid = QGridLayout(box_data)
        btn_open_dir = QPushButton("打开数据目录")
        btn_open_dir.clicked.connect(lambda: self._open_path(DATA_DIR))
        btn_clear = QPushButton("一键清除全部个人信息与任务")
        btn_clear.setObjectName("danger")
        btn_clear.clicked.connect(self._clear_all)
        grid.addWidget(btn_open_dir, 0, 0)
        grid.addWidget(btn_clear, 0, 1)
        grid.addWidget(QLabel(f"数据目录：{DATA_DIR}"), 1, 0, 1, 2)
        root.addWidget(box_data)

        # ---- 法律文本 ----
        box_legal = QGroupBox("协议与法律文本")
        row = QHBoxLayout(box_legal)
        btn_agreement = QPushButton("查看《用户服务协议》")
        btn_privacy = QPushButton("查看《隐私政策》")
        btn_agreement.clicked.connect(
            lambda: LegalViewer("用户服务协议", _LEGAL_DIR / "agreement.md", self).exec())
        btn_privacy.clicked.connect(
            lambda: LegalViewer("隐私政策", _LEGAL_DIR / "privacy.md", self).exec())
        row.addWidget(btn_agreement)
        row.addWidget(btn_privacy)
        row.addStretch(1)
        root.addWidget(box_legal)

        # ---- 帮助与引导 ----
        box_help = QGroupBox("帮助与引导")
        help_row = QHBoxLayout(box_help)
        self.btn_guide = QPushButton("🧭 重新查看新手引导")
        self.btn_guide.setToolTip("重新打开首次启动时的功能介绍，不会改动当前任何设置")
        self.btn_guide.clicked.connect(self._show_guide)
        help_row.addWidget(self.btn_guide)
        help_row.addStretch(1)
        root.addWidget(box_help)

        root.addStretch(1)
        save_row = QHBoxLayout()
        save_row.addStretch(1)
        self.btn_save = QPushButton("保存设置")
        self.btn_save.setObjectName("primary")
        self.btn_save.setMinimumWidth(140)
        self.btn_save.clicked.connect(self.save)
        save_row.addWidget(self.btn_save)
        root.addLayout(save_row)

        self._refresh_api_url()
        self._apply_dev_visibility()

    # ------------------------------------------------------------------
    def _apply_dev_visibility(self) -> None:
        """AI 引擎与开放 API 已对全部用户开放，无需任何密钥或白名单。"""
        self.box_ai.setVisible(True)
        self.box_api.setVisible(True)

    # ------------------------------------------------------------------
    def _pick_model(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择本地模型", "", "GGUF 模型 (*.gguf);;所有文件 (*.*)")
        if path:
            self.edt_model.setText(path)

    # ------------------------------------------------------------------
    # 本地 AI 大脑：下载管理
    # ------------------------------------------------------------------
    def _brain_id(self) -> str:
        mid = self.cmb_brain_model.currentData()
        return mid or self.settings.local_brain_model or brain.DEFAULT_BRAIN_MODEL

    def _refresh_brain_status(self, msg: str = "") -> None:
        mid = self._brain_id()
        spec = brain.get_model(mid)
        downloading = self._brain_thread is not None
        if brain.is_ready(mid):
            state = f"✅ 大脑模型已就绪：{spec.label}"
        elif downloading:
            state = "⏳ 正在下载模型…（中断后可再次点击继续，不会重头开始）"
        elif brain.is_downloading_part(mid):
            have = brain.downloaded_bytes(mid)
            pct = have * 100 // spec.size
            state = f"⏸ 下载已暂停（{pct}%，{have // 1_048_576}MB/{spec.size // 1_048_576}MB），可继续"
        else:
            state = f"⚪ 尚未下载大脑模型（约 {spec.size / 1_073_741_824:.1f}GB）"
        if msg:
            state = msg + "\n" + state
        self.lbl_brain.setText(state)
        self.btn_brain_download.setEnabled(not downloading and not brain.is_ready(mid))
        self.btn_brain_cancel.setEnabled(downloading)
        self.btn_brain_delete.setEnabled(not downloading)

    def _on_brain_toggled(self, checked: bool) -> None:
        if not checked:
            return  # 关闭只是不再使用，不删除模型；保存后由引擎释放
        mid = self._brain_id()
        if brain.is_ready(mid):
            return
        spec = brain.get_model(mid)
        agree = QMessageBox.question(
            self, "下载本地 AI 大脑",
            "将从魔搭 ModelScope（阿里云国内镜像）一次性下载开源语言模型\n"
            f"「{spec.label}」，约 {spec.size / 1_073_741_824:.1f}GB。\n\n"
            "• 下载完成后对话理解完全离线运行，内容不会因大脑离开电脑；\n"
            "• 支持断点续传：中断、断网、关闭软件后再次开启会接着下载；\n"
            "• 8GB 内存机器可常驻；每句话纯 CPU 思考通常 10-25 秒，复杂任务更久；\n"
            "• 随时可以取消勾选关闭，或点「删除本地模型」释放磁盘。\n\n"
            "是否现在开始下载？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if agree != QMessageBox.StandardButton.Yes:
            self.chk_brain.blockSignals(True)
            self.chk_brain.setChecked(False)
            self.chk_brain.blockSignals(False)
            return
        self._start_brain_download()

    def _brain_download_clicked(self) -> None:
        # 点击下载也视为愿意启用大脑
        if not self.chk_brain.isChecked():
            self.chk_brain.setChecked(True)  # 触发 _on_brain_toggled 说明弹窗
            return
        self._start_brain_download()

    def _start_brain_download(self) -> None:
        if self._brain_thread is not None:
            return
        mid = self._brain_id()
        if brain.is_ready(mid):
            self._refresh_brain_status()
            return
        self.prg_brain.setVisible(True)
        self.prg_brain.setValue(brain.downloaded_bytes(mid) * 100
                                // brain.get_model(mid).size)
        self._brain_thread = QThread(self)
        self._brain_worker = brain.BrainDownloadWorker(mid)
        self._brain_worker.moveToThread(self._brain_thread)
        self._brain_thread.started.connect(self._brain_worker.run)
        self._brain_worker.progress.connect(self._on_brain_progress)
        self._brain_worker.succeeded.connect(self._on_brain_succeeded)
        self._brain_worker.failed.connect(self._on_brain_failed)
        self._refresh_brain_status()
        self._brain_thread.start()

    def _on_brain_progress(self, done: int, total: int) -> None:
        pct = min(100, done * 100 // max(total, 1))
        self.prg_brain.setValue(pct)
        self.lbl_brain.setText(
            f"⏳ 正在下载模型… {pct}%（{done // 1_048_576}MB/"
            f"{total // 1_048_576}MB），中断后可继续")

    def _brain_thread_finished(self) -> None:
        if self._brain_thread is not None:
            self._brain_thread.deleteLater()
        self._brain_thread = None
        self._brain_worker = None

    def _on_brain_succeeded(self, _model_id: str) -> None:
        if self._brain_thread is not None:
            self._brain_thread.quit()
            self._brain_thread.wait(2000)
        self._brain_thread_finished()
        self.prg_brain.setVisible(False)
        idx = self.cmb_brain_model.currentIndex()
        text = self.cmb_brain_model.itemText(idx)
        if "已下载" not in text:
            self.cmb_brain_model.setItemText(idx, text + "（已下载）")
        audit.record("BRAIN_DOWNLOAD", category="ai",
                     extra={"bytes": brain.get_model(self._brain_id()).size})
        self._refresh_brain_status("🎉 大脑下载完成！保存设置并发送一句话即可体验。")

    def _on_brain_failed(self, message: str) -> None:
        if self._brain_thread is not None:
            self._brain_thread.quit()
            self._brain_thread.wait(2000)
        self._brain_thread_finished()
        self.prg_brain.setVisible(False)
        self._refresh_brain_status(f"⚠ {message}")

    def _brain_cancel(self) -> None:
        if self._brain_worker is not None:
            self._brain_worker.stop()
            self.lbl_brain.setText("正在停止下载…（已下载部分会保留）")

    def stop_brain_download(self) -> None:
        """应用退出时调用：通知下载停止并短暂等待线程收尾（.part 保留）。"""
        if self._brain_worker is not None:
            self._brain_worker.stop()
        if self._brain_thread is not None:
            self._brain_thread.quit()
            self._brain_thread.wait(3000)
            if self._brain_thread.isRunning():
                # 下载正卡在网络上（单次 socket 读最长数十秒）时 3s 内停不
                # 下来：退养到模块级引用，避免随页面析构 abort 崩溃
                _retire_thread(self._brain_thread, self._brain_worker)
                self._brain_thread = None
                self._brain_worker = None

    def _brain_delete(self) -> None:
        mid = self._brain_id()
        if brain.is_ready(mid) or brain.is_downloading_part(mid):
            if QMessageBox.question(
                    self, "删除本地模型",
                    "确定删除已下载的大脑模型文件吗？删除后可随时重新下载。"
                    ) != QMessageBox.StandardButton.Yes:
                return
            try:
                brain.model_file(mid).unlink(missing_ok=True)
                brain._part_file(mid).unlink(missing_ok=True)  # noqa: SLF001
            except OSError as exc:
                # 本地大脑正加载该模型时文件被占用：绝不吞异常继续走
                # 「已删除」流程，让用户以为删掉了
                QMessageBox.warning(
                    self, "无法删除",
                    "模型文件正被使用（本地大脑可能已加载它）。\n"
                    "请重启软件后立即删除，或先切换到其他模型并保存设置。\n\n"
                    f"系统原因：{exc}")
                return
        self.chk_brain.blockSignals(True)
        self.chk_brain.setChecked(False)
        self.chk_brain.blockSignals(False)
        self.prg_brain.setVisible(False)
        idx = self.cmb_brain_model.currentIndex()
        self.cmb_brain_model.setItemText(
            idx, self.cmb_brain_model.itemText(idx).replace("（已下载）", ""))
        self._refresh_brain_status("已删除本地大脑模型。")

    def _test_remote(self) -> None:
        """用当前表单值（含尚未保存的密钥）发起一次最小请求验证连通性。

        请求超时上限 25s，必须在后台线程执行——在 GUI 线程同步等待会让
        整个界面冻结四分之一分钟。
        """
        base_url = self.edt_base_url.text().strip()
        model = self.edt_remote_model.text().strip()
        key = self.edt_api_key.text().strip() or apikey.load_api_key()
        if not (base_url and model and key):
            QMessageBox.warning(self, "信息不完整",
                                "请先填写接口地址、模型名称与 API 密钥。")
            return
        if self._test_thread is not None:
            return  # 已有测试在进行，避免叠发请求
        self.btn_test_remote.setEnabled(False)
        self.btn_test_remote.setText("测试中…")
        self._test_thread = QThread(self)
        self._test_worker = _RemoteTestWorker(base_url, key, model)
        self._test_worker.moveToThread(self._test_thread)
        self._test_thread.started.connect(self._test_worker.run)
        self._test_worker.done.connect(self._test_thread.quit)
        self._test_worker.ok.connect(self._on_test_ok)
        self._test_worker.err.connect(self._on_test_err)
        self._test_thread.start()

    def _finish_test_ui(self) -> None:
        self.btn_test_remote.setEnabled(True)
        self.btn_test_remote.setText("测试连接")
        if self._test_thread is not None:
            self._test_thread.wait(2000)
            if self._test_thread.isRunning():
                _retire_thread(self._test_thread, self._test_worker)
            self._test_thread = None
            self._test_worker = None

    def _on_test_ok(self, reply: str) -> None:
        self._finish_test_ui()
        QMessageBox.information(self, "连接成功", f"外部 AI 已连通，返回：{reply}")

    def _on_test_err(self, message: str) -> None:
        self._finish_test_ui()
        QMessageBox.warning(self, "连接失败", message)

    def _regen_token(self) -> None:
        self.edt_token.setText(secrets.token_urlsafe(32))

    def _show_token(self) -> None:
        token = self.edt_token.text()
        if token:
            QGuiApplication.clipboard().setText(token)
            QMessageBox.information(self, "访问令牌",
                                    f"令牌已复制到剪贴板：\n{token}")

    def _refresh_api_url(self) -> None:
        scheme = "https" if self.chk_tls.isChecked() else "http"
        self.lbl_api_url.setText(
            f"基础地址：{scheme}://{self.edt_host.text() or '127.0.0.1'}:"
            f"{self.spn_port.value()}/api/v1（默认仅本机可访问）")

    def _show_guide(self) -> None:
        """再次查看新手引导：只读巡游，不提交任何设置。"""
        OnboardingWizard(self.settings, first_run=False, parent=self).exec()

    def _open_path(self, path: Path) -> None:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _clear_all(self) -> None:
        try:
            access.require(self.settings.role, "data.clear")
        except PermissionError_ as exc:
            QMessageBox.warning(self, "需要管理员权限", str(exc))
            return
        reply = QMessageBox.critical(
            self, "清除全部数据",
            "将删除凭据库、全部任务及审计日志，且无法恢复。确定继续吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if reply != QMessageBox.StandardButton.Yes:
            return
        self.vault.clear()
        for f in TASKS_DIR.glob("*.json"):
            f.unlink()
        audit.clear_all()
        QMessageBox.information(self, "完成", "全部个人信息、任务与审计日志已清除。")

    # ------------------------------------------------------------------
    def save(self) -> None:
        s = self.settings
        s.theme = self.cmb_theme.currentText()
        s.role = self.cmb_role.currentData()
        s.ai_enabled = self.chk_ai.isChecked()
        s.ai_backend = self.cmb_backend.currentData()
        s.local_model_path = self.edt_model.text().strip()
        s.local_brain_enabled = self.chk_brain.isChecked()
        s.local_brain_model = self._brain_id()
        s.remote_base_url = self.edt_base_url.text().strip()
        s.remote_model = self.edt_remote_model.text().strip()
        # 密钥：输入了新值则覆盖加密保存；留空且已有密钥则保持不变
        new_key = self.edt_api_key.text().strip()
        if new_key:
            apikey.save_api_key(new_key)
        if s.ai_backend == "remote" and not apikey.has_api_key():
            # 只警告不中止会让用户以为主密钥已保存，remote 后端运行时才失败：
            # 必须停在这里，密钥落库前绝不写其余设置
            QMessageBox.warning(self, "缺少 API 密钥",
                                "已选择外部接口但尚未保存密钥，请填写后重新保存。")
            return
        s.delete_to_trash = self.chk_trash.isChecked()
        # 屏幕识别：首次开启需用户在弹窗中单独授权（个人信息保护法要求的
        # 单独同意），拒绝则本次不保存该勾选
        want_vision = self.chk_vision.isChecked()
        if want_vision and not s.screen_vision_enabled:
            agree = QMessageBox.question(
                self, "屏幕识别授权（单独同意）",
                "启用后，AI 在规划涉及当前界面的任务、以及执行视觉步骤时，"
                "会读取你的屏幕画面进行文字识别（OCR）。\n\n"
                "• 截屏与识别全程在本机由 Windows 自带组件完成，不保存、不上传图像；\n"
                "• 若启用了外部 AI，发送的仅为识别出的文字与坐标；\n"
                "• 每次读取都会写入本机审计日志，你可随时在此关闭并撤回授权。\n\n"
                "是否确认启用屏幕识别？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if agree != QMessageBox.StandardButton.Yes:
                self.chk_vision.setChecked(False)
                want_vision = False
        s.screen_vision_enabled = want_vision
        if want_vision:
            audit.record("SETTINGS_CHANGE", category="screen_vision_enabled")
            # 轻量探测一次系统 OCR 组件，不可用时明确提示（不阻止保存）
            try:
                from dandanzhushou.core.automation import screen_vision
                screen_vision.reset_cache()
                if not screen_vision.is_available():
                    QMessageBox.warning(
                        self, "未检测到 OCR 组件",
                        "系统中未检测到 Windows 自带 OCR 语言组件。屏幕识别需 "
                        "Windows 10/11，可在「Windows 设置 → 时间和语言 → 语言」"
                        "中添加中文（简体）或英文语言后重启软件。")
            except Exception:  # noqa: BLE001 - 探测失败不影响设置保存
                pass
        s.input_control_enabled = self.chk_input.isChecked()
        if s.input_control_enabled:
            audit.record("SETTINGS_CHANGE", category="input_control_enabled")
        s.step_delay_ms = self.spn_delay.value()
        boost_changed = (
            s.net_boost != self.chk_boost.isChecked()
            or s.proxy_url != self.edt_proxy.text().strip())
        s.net_boost = self.chk_boost.isChecked()
        s.proxy_url = self.edt_proxy.text().strip()
        # 最小权限：标准用户不得开启本地 API 服务。即使勾选框仍为选中
        # （角色由管理员切到标准用户时界面不会自动取消勾选），保存时也强制关闭。
        s.api_enabled = self.chk_api.isChecked()
        if s.role != "admin" and s.api_enabled:
            s.api_enabled = False
            self.chk_api.setChecked(False)
        s.api_host = self.edt_host.text().strip() or "127.0.0.1"
        s.api_port = self.spn_port.value()
        s.api_tls = self.chk_tls.isChecked()
        s.api_token = self.edt_token.text()
        s.save()
        self.vault.role = s.role
        self._refresh_api_url()
        QMessageBox.information(
            self, "已保存",
            "设置已生效。" if not boost_changed
            else "设置已保存。网络加速相关改动将在下次重启软件后生效。")
        self.saved.emit()
