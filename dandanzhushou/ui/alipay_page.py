# -*- coding: utf-8 -*-
"""支付宝账单页：一键授权、余额、当月消费统计与个性化建议。

交互设计：
- 普通用户只看到一个「一键接入支付宝」按钮：自动打开浏览器，登录同意后
  本机回调自动收取授权码，随后自动拉余额与账单，全程无需复制粘贴；
- 手动粘贴 auth_code 收进折叠入口，作为浏览器回调失败时的兜底；
- 「接入向导」对所有人开放、无需启动密钥：内含 4 步图文指引与官方入口
  直达链接；若发布方已预置凭据（alipay_preset.json），普通用户连向导都
  不用打开，直接一键接入；
- 整页放在滚动容器内，窗口变小时滚动而不挤压、不互相遮挡。

能力边界（接口所限，页面内明确告知）：支付宝不向第三方应用开放普通个人
用户的账单与余额，本页查询的是**本应用所属商户账户**的数据。
"""
from __future__ import annotations

import secrets
import threading
from datetime import date

from pathlib import Path

from PySide6.QtCore import QObject, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QComboBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QMessageBox, QPushButton, QScrollArea, QTableWidget,
    QTableWidgetItem, QTextEdit, QVBoxLayout, QWidget,
)

from dandanzhushou.alipay import AlipayError, AlipayService
from dandanzhushou.alipay.advisor import build_insight_text
from dandanzhushou.alipay.bills import report_from_records
from dandanzhushou.alipay.importers import (available_months, parse_bill_content,
                                            parse_bill_file)
from dandanzhushou.alipay.oauth_callback import OAuthCallbackServer

_AUTH_TIMEOUT = 120.0

# 接入向导直达的官方入口（均为支付宝官方域名）
_OFFICIAL_LINKS = (
    ("① 注册开放平台", "https://open.alipay.com"),
    ("② 创建应用", "https://open.alipay.com/develop/manage"),
    ("③ 下载密钥工具", "https://opendocs.alipay.com/open/02np9g"),
    ("④ 沙箱与测试账号", "https://open.alipay.com/develop/sandbox/app"),
)


class _Bridge(QObject):
    """后台线程 → 界面线程的信号桥。"""

    finished = Signal(str, object)
    failed = Signal(str, str)


def _last_months(count: int = 6) -> list[tuple[str, str]]:
    today = date.today()
    total = today.year * 12 + today.month - 1
    out: list[tuple[str, str]] = [(today.strftime("%Y-%m"), "本月（截至昨日）")]
    for i in range(1, count):
        t = total - i
        month = f"{t // 12:04d}-{t % 12 + 1:02d}"
        out.append((month, f"{t % 12 + 1} 月"))
    return out


class AlipayPage(QWidget):
    def __init__(self, settings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.settings = settings
        self.service = AlipayService(settings)
        self._bridge = _Bridge()
        self._bridge.finished.connect(self._on_finished)
        self._bridge.failed.connect(self._on_failed)
        self._busy = False
        self._balance = {"available_amount": 0.0, "freeze_amount": 0.0}
        self._cb_server: OAuthCallbackServer | None = None
        self._cb_state = ""
        self._cfg_open = False  # 接入向导默认折叠，点「接入向导」展开

        # 整页滚动：窗口高度不足时不再把控件压缩重叠
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self._scroll = scroll
        outer.addWidget(scroll)

        content = QWidget()
        scroll.setWidget(content)
        root = QVBoxLayout(content)
        root.setContentsMargins(24, 18, 24, 16)
        root.setSpacing(12)

        header = QHBoxLayout()
        title = QLabel("支付宝账单分析")
        title.setObjectName("PageTitle")
        header.addWidget(title)
        header.addStretch(1)
        self.lbl_state = QLabel()
        self.lbl_state.setObjectName("Caption")
        header.addWidget(self.lbl_state)
        root.addLayout(header)

        tip = QLabel("ℹ️ 支付宝不向第三方开放个人用户账单/余额，本页读取的是"
                     "「本应用所属商户账户」的数据；所有密钥与令牌均加密保存在本机。")
        tip.setWordWrap(True)
        tip.setObjectName("Caption")
        root.addWidget(tip)

        # ---- ① 一键接入 ----
        box_auth = QGroupBox("① 账号授权")
        auth = QVBoxLayout(box_auth)
        auth.setSpacing(8)

        row1 = QHBoxLayout()
        self.btn_auth = QPushButton("一键接入支付宝")
        self.btn_auth.setObjectName("primary")
        self.btn_auth.setMinimumHeight(36)
        self.btn_auth.clicked.connect(self._start_one_click)
        self.btn_logout = QPushButton("解除授权")
        self.btn_logout.clicked.connect(self._logout)
        self.btn_manual = QPushButton("手动输入授权码")
        self.btn_manual.setFlat(True)
        self.btn_manual.clicked.connect(self._toggle_manual)
        self.btn_wizard = QPushButton("接入向导")
        self.btn_wizard.setFlat(True)
        self.btn_wizard.setToolTip("按图文步骤完成 APPID 与密钥配置（无需启动密钥）")
        self.btn_wizard.clicked.connect(self._open_wizard)
        row1.addWidget(self.btn_auth)
        row1.addWidget(self.btn_logout)
        row1.addWidget(self.btn_manual)
        row1.addWidget(self.btn_wizard)
        row1.addStretch(1)
        auth.addLayout(row1)

        self.lbl_auth_help = QLabel(
            "点一下就会打开浏览器：登录支付宝 → 同意授权 → 自动回到本窗口，"
            "余额和账单会直接加载，不需要复制任何代码。")
        self.lbl_auth_help.setWordWrap(True)
        self.lbl_auth_help.setObjectName("Caption")
        auth.addWidget(self.lbl_auth_help)

        # 兜底：浏览器没有自动跳回时，才需要手动粘贴
        self.manual_row = QWidget()
        manual = QHBoxLayout(self.manual_row)
        manual.setContentsMargins(0, 0, 0, 0)
        manual.setSpacing(8)
        self.edt_code = QLineEdit()
        self.edt_code.setPlaceholderText("粘贴回调地址里的 auth_code")
        self.btn_code = QPushButton("完成授权")
        self.btn_code.clicked.connect(self._complete_auth)
        manual.addWidget(self.edt_code, 1)
        manual.addWidget(self.btn_code)
        self.manual_row.setVisible(False)
        auth.addWidget(self.manual_row)
        root.addWidget(box_auth)

        # ---- ② 账务 ----
        box_data = QGroupBox("② 账户余额与消费统计")
        data = QVBoxLayout(box_data)
        data.setSpacing(8)

        row_month = QHBoxLayout()
        row_month.addWidget(QLabel("统计月份"))
        self.cmb_month = QComboBox()
        for month, label in _last_months():
            self.cmb_month.addItem(f"{month}（{label}）", month)
        row_month.addWidget(self.cmb_month, 1)
        data.addLayout(row_month)

        row_btn = QHBoxLayout()
        self.btn_balance = QPushButton("查询余额")
        self.btn_balance.clicked.connect(self._query_balance)
        self.btn_report = QPushButton("拉取账单并生成建议")
        self.btn_report.setObjectName("primary")
        self.btn_report.clicked.connect(self._load_report)
        row_btn.addWidget(self.btn_balance)
        row_btn.addWidget(self.btn_report)
        row_btn.addStretch(1)
        data.addLayout(row_btn)

        self.lbl_balance = QLabel("账户余额：尚未查询")
        self.lbl_balance.setObjectName("CardTitle")
        self.lbl_balance.setWordWrap(True)
        data.addWidget(self.lbl_balance)

        self.lbl_totals = QLabel("本月支出：—　收入：—　结余：—")
        self.lbl_totals.setWordWrap(True)
        data.addWidget(self.lbl_totals)

        self.tbl_cat = QTableWidget(0, 2)
        self.tbl_cat.setHorizontalHeaderLabels(["消费分类", "金额（元）"])
        self.tbl_cat.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Stretch)
        self.tbl_cat.verticalHeader().setVisible(False)
        self.tbl_cat.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.tbl_cat.setMinimumHeight(130)
        self.tbl_cat.setMaximumHeight(190)
        data.addWidget(self.tbl_cat)

        self.txt_advice = QTextEdit()
        self.txt_advice.setReadOnly(True)
        self.txt_advice.setPlaceholderText("生成建议后显示在这里")
        self.txt_advice.setMinimumHeight(140)
        data.addWidget(self.txt_advice)
        root.addWidget(box_data)

        # ---- ③ 本地账单导入（所有人可用，任何格式）----
        box_import = QGroupBox("③ 导入本地账单（任何人可用，无需授权）")
        imp = QVBoxLayout(box_import)
        imp.setSpacing(8)
        hint = QLabel(
            "支持 CSV、TSV、TXT、PDF、OFX、QFX、QIF、ZIP，以及各大银行与支付平台"
            "导出的专有账单格式（表头别名自动识别，GBK/UTF-8 自动解码）。"
            "导入后与 API 授权账单共用同一套分类、打标、异常识别、消费建议、"
            "预算优化与财务健康评估。")
        hint.setWordWrap(True)
        hint.setObjectName("Caption")
        imp.addWidget(hint)

        row_imp = QHBoxLayout()
        self.btn_import = QPushButton("选择账单文件")
        self.btn_import.setObjectName("primary")
        self.btn_import.clicked.connect(self._import_local_bill)
        self.btn_paste_bill = QPushButton("粘贴账单文本")
        self.btn_paste_bill.setFlat(True)
        self.btn_paste_bill.clicked.connect(self._toggle_paste_bill)
        row_imp.addWidget(self.btn_import)
        row_imp.addWidget(self.btn_paste_bill)
        row_imp.addStretch(1)
        imp.addLayout(row_imp)

        self.paste_bill_box = QWidget()
        paste_layout = QVBoxLayout(self.paste_bill_box)
        paste_layout.setContentsMargins(0, 0, 0, 0)
        paste_layout.setSpacing(6)
        self.txt_paste_bill = QTextEdit()
        self.txt_paste_bill.setPlaceholderText(
            "粘贴任意银行/支付平台的账单文本（日期、摘要、金额即可），"
            "例如：2026-01-03  美团外卖  -32.50")
        self.txt_paste_bill.setMaximumHeight(90)
        paste_layout.addWidget(self.txt_paste_bill)
        btn_parse_paste = QPushButton("解析并加入分析")
        btn_parse_paste.clicked.connect(self._import_paste_bill)
        paste_layout.addWidget(btn_parse_paste)
        self.paste_bill_box.setVisible(False)
        imp.addWidget(self.paste_bill_box)

        self.lbl_import = QLabel("尚未导入本地账单")
        self.lbl_import.setWordWrap(True)
        self.lbl_import.setObjectName("Caption")
        imp.addWidget(self.lbl_import)
        root.addWidget(box_import)

        # ---- ④ 接入向导（所有人可用，无需启动密钥）----
        box_cfg = QGroupBox("④ 接入向导与配置（任何人可用，无需启动密钥）")
        self.box_cfg = box_cfg
        cfg = QFormLayout(box_cfg)

        guide = QLabel(
            "四步完成接入：① 注册支付宝开放平台并创建应用 → ② 用密钥工具生成"
            "密钥并把应用公钥配到平台 → ③ 沙箱环境创建测试账号（评测/学习用）"
            "→ ④ 把 APPID 和密钥填到下方并保存。全程约 10 分钟，不需要编程。\n"
            "按钮可直接打开对应官方页面；完整图文教程见安装目录《支付宝授权接入教程》。")
        guide.setWordWrap(True)
        guide.setObjectName("Caption")
        cfg.addRow(guide)

        link_row = QWidget()
        links = QHBoxLayout(link_row)
        links.setContentsMargins(0, 0, 0, 0)
        links.setSpacing(6)
        for text, url in _OFFICIAL_LINKS:
            btn = QPushButton(text)
            btn.setFlat(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setStyleSheet("color:#1677ff; text-decoration:underline;")
            btn.clicked.connect(
                lambda _checked=False, target=url:
                QDesktopServices.openUrl(QUrl(target)))
            links.addWidget(btn)
        links.addStretch(1)
        cfg.addRow(link_row)

        self.edt_appid = QLineEdit(settings.alipay_app_id)
        self.cmb_gateway = QComboBox()
        self.cmb_gateway.addItem("沙箱（openapi.alipaydev.com）",
                                 "https://openapi.alipaydev.com/gateway.do")
        self.cmb_gateway.addItem("生产（openapi.alipay.com）",
                                 "https://openapi.alipay.com/gateway.do")
        idx = max(0, self.cmb_gateway.findData(settings.alipay_gateway))
        self.cmb_gateway.setCurrentIndex(idx)
        self.cmb_bill = QComboBox()
        self.cmb_bill.addItem("商户资金变动账单（signcustomer）", "signcustomer")
        self.cmb_bill.addItem("收单交易账单（trade）", "trade")
        self.cmb_bill.setCurrentIndex(
            max(0, self.cmb_bill.findData(settings.alipay_bill_type)))
        self.edt_redirect = QLineEdit(settings.alipay_redirect_uri)
        self.txt_private = QTextEdit()
        self.txt_private.setPlaceholderText("应用私钥（PKCS#8，可粘贴裸 Base64）")
        self.txt_private.setMaximumHeight(90)
        self.txt_public = QTextEdit()
        self.txt_public.setPlaceholderText("支付宝公钥（用于响应验签）")
        self.txt_public.setMaximumHeight(90)
        self.btn_save_cfg = QPushButton("保存接入配置")
        self.btn_save_cfg.clicked.connect(self._save_config)
        cfg.addRow("APPID", self.edt_appid)
        cfg.addRow("网关", self.cmb_gateway)
        cfg.addRow("账单类型", self.cmb_bill)
        cfg.addRow("授权回调地址", self.edt_redirect)
        cfg.addRow("应用私钥", self.txt_private)
        cfg.addRow("支付宝公钥", self.txt_public)
        cfg.addRow("", self.btn_save_cfg)
        root.addWidget(box_cfg)
        root.addStretch(1)

        self.apply_dev_visibility()
        self._refresh_state()

    # ------------------------------------------------------------------
    def apply_dev_visibility(self) -> None:
        """接入向导对所有人开放；仅保留折叠状态（主窗口会调此方法）。"""
        self.box_cfg.setVisible(self._cfg_open)

    def _refresh_state(self) -> None:
        source = self.service.credentials_source()
        if not source:
            self.lbl_state.setText("● 尚未接入（点「接入向导」，按图文步骤完成）")
            self.btn_auth.setText("一键接入支付宝")
        elif self.service.is_authorized():
            user = self.service.authorized_user() or "已授权账号"
            self.lbl_state.setText(f"● 已授权（{user}）")
            self.btn_auth.setText("重新授权支付宝")
        elif source == "preset":
            self.lbl_state.setText("● 已预置应用凭据，可直接一键接入")
            self.btn_auth.setText("一键接入支付宝")
        else:
            self.lbl_state.setText("● 已配置，待授权")
            self.btn_auth.setText("一键接入支付宝")

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        for btn in (self.btn_auth, self.btn_code, self.btn_logout,
                    self.btn_manual, self.btn_wizard, self.btn_balance,
                    self.btn_report, self.btn_save_cfg):
            btn.setEnabled(not busy)
        if busy:
            self.lbl_state.setText("● 请求处理中…")

    def _run(self, tag: str, fn) -> None:
        if self._busy:
            return
        self._set_busy(True)

        def _work() -> None:
            try:
                self._bridge.finished.emit(tag, fn())
            except AlipayError as exc:
                self._bridge.failed.emit(tag, str(exc))
            except Exception as exc:  # noqa: BLE001 - 兜底，避免线程静默死亡
                self._bridge.failed.emit(tag, f"操作失败：{exc}")

        threading.Thread(target=_work, name="alipay-net", daemon=True).start()

    def _on_finished(self, tag: str, result) -> None:
        self._set_busy(False)
        self._refresh_state()
        if tag == "balance":
            self._show_balance(result)
        elif tag == "auth":
            self.edt_code.clear()
            self.manual_row.setVisible(False)
            self.btn_manual.setText("手动输入授权码")
            QMessageBox.information(self, "授权成功",
                                    f"已获得账号授权：{result or '（未返回用户 ID）'}")
        elif tag == "report":
            report, balance, advices, warning = result
            self._show_report(report, balance, advices)
            if warning:
                self.txt_advice.append(f"\n⚠ {warning}")
        elif tag == "oneclick":
            user, report, balance, advices, warning = result
            self._show_report(report, balance, advices)
            if warning:
                self.txt_advice.append(f"\n⚠ {warning}")
            self.lbl_state.setText(f"● 接入完成（{user or '已授权'}），数据已自动加载")

    def _on_failed(self, tag: str, message: str) -> None:
        self._set_busy(False)
        self._refresh_state()
        QMessageBox.warning(self, "支付宝接入", message)

    # ---- 授权 ----
    def _start_one_click(self) -> None:
        if self._busy:
            return
        try:
            cfg = self.service.config()
        except AlipayError as exc:
            QMessageBox.warning(
                self, "尚不能一键接入",
                f"{exc}\n\n打开下方「接入向导」，按 4 步图文指引填写 APPID 与密钥"
                "（约 10 分钟，不需要编程，也无需启动密钥）。")
            self._open_wizard()
            return

        state = secrets.token_urlsafe(12)
        try:
            server = OAuthCallbackServer(cfg.redirect_uri)
            server.start()
        except (OSError, AlipayError) as exc:
            QMessageBox.warning(
                self, "无法建立本地回调",
                f"回调地址：{cfg.redirect_uri}\n{exc}")
            return

        try:
            url = self.service.authorize_url(state)
        except AlipayError as exc:
            server.stop()
            QMessageBox.warning(self, "无法生成授权链接", str(exc))
            return

        self._cb_server = server
        self._cb_state = state
        QDesktopServices.openUrl(QUrl(url))
        self._run("oneclick", self._one_click_work)
        self.lbl_state.setText("● 已打开浏览器，等待授权完成…")

    def _one_click_work(self):
        server = self._cb_server
        try:
            pair = server.wait(timeout=_AUTH_TIMEOUT) if server else None
            if not pair:
                raise AlipayError(
                    "等待授权超时（120 秒）。请重试；若浏览器没有自动跳回，"
                    "可展开「手动输入授权码」。")
            code, state = pair
            if state and state != self._cb_state:
                raise AlipayError("授权回调校验失败（state 不匹配），已中止。")
            user_id = self.service.complete_authorization(code)
            month = self.cmb_month.currentData() or ""
            report = self.service.monthly_report(month, use_cache=False)
            warning = ""
            try:
                balance = self.service.balance()
            except AlipayError as exc:
                balance = {"available_amount": 0.0, "freeze_amount": 0.0}
                warning = f"余额查询失败（{exc}），储蓄建议已按零余额计算。"
            try:
                previous = self.service.previous_report(month)
            except AlipayError:
                previous = None
            advices = self.service.advice(report, balance, previous)
            return user_id, report, balance, advices, warning
        finally:
            if server:
                server.stop()
                self._cb_server = None

    def _open_wizard(self) -> None:
        """接入向导：对所有人开放，无需启动密钥、无需开发者资质。"""
        self._cfg_open = True
        self.box_cfg.setVisible(True)
        self._scroll.ensureWidgetVisible(self.box_cfg)
        self.edt_appid.setFocus()

    def _toggle_manual(self) -> None:
        show = not self.manual_row.isVisible()
        self.manual_row.setVisible(show)
        self.btn_manual.setText("收起手动输入" if show else "手动输入授权码")
        if show:
            self.edt_code.setFocus()

    def _complete_auth(self) -> None:
        code = self.edt_code.text().strip()
        if not code:
            QMessageBox.information(self, "缺少授权码", "请先粘贴浏览器返回的 auth_code。")
            return
        self._run("auth", lambda: self.service.complete_authorization(code))

    def _logout(self) -> None:
        if QMessageBox.question(
                self, "解除授权",
                "将删除本机保存的授权令牌，之后需重新授权。确定继续？") != \
                QMessageBox.StandardButton.Yes:
            return
        self.service.logout()
        self._refresh_state()

    # ---- 查询 ----
    def _query_balance(self) -> None:
        self._run("balance", lambda: self.service.balance())

    def _show_balance(self, data: dict) -> None:
        self._balance = {
            "available_amount": float(data.get("available_amount", 0) or 0),
            "freeze_amount": float(data.get("freeze_amount", 0) or 0),
        }
        total = self._balance["available_amount"] + self._balance["freeze_amount"]
        self.lbl_balance.setText(
            f"账户余额：¥{data.get('available_amount', 0):,.2f}"
            f"　冻结：¥{data.get('freeze_amount', 0):,.2f}"
            f"　合计：¥{total:,.2f}")

    # ---- 本地账单导入（无需授权，与 API 同一分析管线）----
    def _import_local_bill(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择账单文件", "",
            "账单文件 (*.csv *.tsv *.txt *.pdf *.ofx *.qfx *.qif *.zip);;所有文件 (*.*)")
        if not path:
            return
        try:
            records = parse_bill_file(Path(path).read_bytes(), path)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "账单导入失败", str(exc))
            return
        except Exception as exc:  # 第三方解析库异常统一提示，避免界面崩溃
            QMessageBox.warning(self, "账单导入失败", f"无法解析该文件：{exc}")
            return
        self._import_records(records, Path(path).name)

    def _toggle_paste_bill(self) -> None:
        show = not self.paste_bill_box.isVisible()
        self.paste_bill_box.setVisible(show)
        self.btn_paste_bill.setText("收起粘贴" if show else "粘贴账单文本")
        if show:
            self.txt_paste_bill.setFocus()

    def _import_paste_bill(self) -> None:
        text = self.txt_paste_bill.toPlainText().strip()
        if not text:
            QMessageBox.information(self, "没有内容", "请先粘贴账单文本。")
            return
        self._import_records(parse_bill_content(text, "粘贴账单.txt"), "粘贴文本")

    def _import_records(self, records, label: str) -> None:
        if not records:
            self.lbl_import.setText("没有识别到交易记录，请确认文件包含日期与金额列。")
            QMessageBox.information(
                self, "未识别到记录",
                "没有识别到交易记录。请确认文件包含日期与金额列，"
                "或改用银行导出的 CSV / OFX / QIF / PDF。")
            return
        months = available_months(records)
        selected = self.cmb_month.currentData() or ""
        month = selected if selected in months else (months[0] if months else "")
        scoped = [r for r in records if not month or r.time.startswith(month)]
        report = report_from_records(scoped, month or "本地账单")
        advices = self.service.advice(report, self._balance, None)
        self._show_report(report, self._balance, advices)
        self.lbl_import.setText(
            f"已导入 {len(records)} 条（{label}），其中 {month or '全部'} "
            f"{len(scoped)} 条已加入统一分析。")
        self.txt_advice.append(
            "\n\n（本地导入与 API 授权共用同一套分类、打标、异常识别、"
            "建议、预算优化与财务健康评估。）")

    def _load_report(self) -> None:
        month = self.cmb_month.currentData() or ""
        self._run("report", lambda: self._report_work(month))

    def _report_work(self, month: str):
        report = self.service.monthly_report(month, use_cache=False)
        warning = ""
        try:
            balance = self.service.balance()
        except AlipayError as exc:
            balance = {"available_amount": 0.0, "freeze_amount": 0.0}
            warning = f"余额查询失败（{exc}），储蓄建议已按零余额计算。"
        try:
            previous = self.service.previous_report(month)
        except AlipayError:
            previous = None
        advices = self.service.advice(report, balance, previous)
        return report, balance, advices, warning

    def _show_report(self, report, balance: dict, advices) -> None:
        self._show_balance(balance)
        self.lbl_totals.setText(
            f"{report.month} 支出：¥{report.total_expense:,.2f}　"
            f"收入：¥{report.total_income:,.2f}　"
            f"结余：¥{report.net:,.2f}　"
            f"共 {report.count} 笔")
        self.tbl_cat.setRowCount(len(report.by_category))
        total = report.total_expense or 1.0
        for i, (name, amount) in enumerate(report.by_category):
            self.tbl_cat.setItem(i, 0, QTableWidgetItem(
                f"{name}（{amount / total:.0%}）"))
            item = QTableWidgetItem(f"{amount:,.2f}")
            item.setTextAlignment(Qt.AlignmentFlag.AlignRight |
                                  Qt.AlignmentFlag.AlignVCenter)
            self.tbl_cat.setItem(i, 1, item)
        if not report.by_category:
            insight = build_insight_text(report, balance)
            self.txt_advice.setPlainText(
                "该月账单中没有支出记录。" + (f"\n\n{insight}" if insight else ""))
            return
        text = "\n".join(f"【{a.kind}】{a.title}\n　{a.detail}" for a in advices)
        insight = build_insight_text(report, balance)
        if insight:
            text = f"{text}\n\n{insight}"
        self.txt_advice.setPlainText(text)

    # ---- 配置 ----
    def _save_config(self) -> None:
        app_id = self.edt_appid.text().strip()
        if not app_id:
            QMessageBox.warning(self, "配置不完整", "APPID 不能为空。")
            return
        self.settings.alipay_gateway = self.cmb_gateway.currentData()
        self.settings.alipay_bill_type = self.cmb_bill.currentData()
        self.settings.alipay_redirect_uri = self.edt_redirect.text().strip()
        self.service.save_credentials(app_id, self.txt_private.toPlainText(),
                                      self.txt_public.toPlainText())
        self.settings.save()
        self.txt_private.clear()
        self.txt_public.clear()
        self._refresh_state()
        QMessageBox.information(self, "已保存",
                                "接入配置已保存，私钥与公钥已加密落盘。")
