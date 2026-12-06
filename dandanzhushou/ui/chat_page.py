# -*- coding: utf-8 -*-
"""AI 对话页：自然语言 -> 任务计划，可立即执行或保存后再编辑。"""
from __future__ import annotations

import html
from urllib.parse import quote, unquote, urlparse

from PySide6.QtCore import (
    QEasingCurve, QObject, QPropertyAnimation, QThread, QTimer, Qt,
    Signal, Slot,
)
from PySide6.QtWidgets import (
    QCheckBox, QFrame, QHBoxLayout, QLabel, QMessageBox, QPushButton,
    QScrollArea, QSizePolicy, QTextEdit, QVBoxLayout, QWidget,
)

from dandanzhushou.ai.engine import AIEngine, AIResponse
from dandanzhushou.core import Task
from dandanzhushou.ui.theme import colors

# 澄清候选在聊天气泡里的自定义链接协议（QLabel linkActivated 拦截）
_ANSWER_SCHEME = "ddc"

# 思考线程无法被安全打断（ai.ask 最坏要跑一两分钟）。关窗时若仍在思考，
# 把线程解除父子关系并挂到本模块引用上让其自然跑完——绝不能带着运行中的
# QThread 销毁对象（Qt 会 abort 闪退）。线程结束后自动移除引用。
_DETACHED_ASK: list[tuple[QThread, QObject]] = []


def render_option_links(options: list[str], link_color: str = "") -> str:
    """把澄清候选渲染成可点链接 HTML（已做 HTML 转义与百分号编码）。

    link_color 给定时用 <font color> 包住链接文本（QLabel 富文本的 <a>
    不吃 QSS 颜色，只能内联着色）。
    """
    links = []
    for opt in options[:4]:
        opt = opt.strip()
        if not opt:
            continue
        href = f"{_ANSWER_SCHEME}://answer/{quote(opt)}"
        label = html.escape(opt)
        if link_color:
            label = f'<font color="{link_color}">{label}</font>'
        links.append(f'<a href="{href}">{label}</a>')
    return ("　".join(links)) if links else ""


def parse_answer_href(href: str) -> str:
    """解析 ddc://answer/<编码文本> 候选链接；非本协议返回空串。"""
    try:
        u = urlparse(href)
    except ValueError:
        return ""
    if u.scheme != _ANSWER_SCHEME or not u.netloc:
        return ""
    return unquote(u.path.lstrip("/")) if u.netloc == "answer" else ""


class _AskWorker(QObject):
    """在独立线程执行 ai.ask()：远程 AI 网络等待与屏幕 OCR（约 1 秒）
    都不能阻塞 GUI 主线程（界面响应 ≤200ms）。"""

    answered = Signal(object)

    def __init__(self, ai_engine: AIEngine, text: str) -> None:
        super().__init__()
        self._ai = ai_engine
        self._text = text

    @Slot()
    def run(self) -> None:
        try:
            resp = self._ai.ask(self._text)
        except Exception as exc:  # noqa: BLE001 - 任何异常都回到界面提示
            resp = AIResponse(f"处理请求时发生错误：{exc}", need_confirm=True)
        self.answered.emit(resp)


class ChatPage(QWidget):
    run_task_requested = Signal(object)       # Task
    save_task_requested = Signal(object)      # Task
    open_settings_requested = Signal()        # 用户点引导卡片上的「去设置」

    def __init__(self, ai_engine: AIEngine, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ai = ai_engine
        self._last_task: Task | None = None
        self._last_risk: list[str] = []
        self._ask_thread: QThread | None = None
        self._ask_worker: QObject | None = None
        # 消息数据（role/text/options/suggestions）：气泡由 QFrame+QLabel
        # 渲染，主题切换时据此重建（链接颜色内联，必须重取当前主题色）
        self._messages: list[dict] = []
        self._build()
        self._refresh_status()
        # 大脑异步加载成功/失败后同步徽标（loading→loaded/failed），
        # 否则徽标会一直停在页面构造时的「待加载」
        self.ai._brain.loaded.connect(lambda *_: self._refresh_status())
        self._append("assistant",
                     "你好，我是蛋蛋助手 🥚\n告诉我你想在电脑上自动完成什么。",
                     suggestions=[
                         "可以帮助你下载 Steam 正版文件",
                     ])

    # ------------------------------------------------------------------
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 18, 24, 16)
        root.setSpacing(12)

        bar = QHBoxLayout()
        title = QLabel("AI 对话")
        title.setObjectName("PageTitle")
        bar.addWidget(title)
        bar.addStretch(1)
        self.lbl_backend = QLabel()
        bar.addWidget(self.lbl_backend)
        self.chk_ai = QCheckBox("AI 总开关")
        self.chk_ai.setChecked(self.ai.settings.ai_enabled)
        self.chk_ai.toggled.connect(self._toggle_ai)
        bar.addWidget(self.chk_ai)
        root.addLayout(bar)

        # 大脑未就绪引导卡片：规则引擎已移除，没有模型就没有离线规划能力，
        # 必须明确把下载/配置路径告诉用户（而不是发消息后才得到失败回复）
        self.brain_guide = QFrame()
        self.brain_guide.setObjectName("Card")
        guide_row = QHBoxLayout(self.brain_guide)
        guide_row.setContentsMargins(14, 10, 14, 10)
        guide_text = QLabel(
            "🧠 本地 AI 大脑尚未就绪，自然语言规划暂不可用。"
            "到「设置 → AI 引擎」下载离线大脑（约 1.2GB），或配置外部 AI 接口。")
        guide_text.setWordWrap(True)
        self.guide_text = guide_text
        guide_row.addWidget(guide_text, 1)
        self.btn_open_settings = QPushButton("去设置开启")
        self.btn_open_settings.setObjectName("primary")
        self.btn_open_settings.clicked.connect(self.open_settings_requested.emit)
        guide_row.addWidget(self.btn_open_settings)
        root.addWidget(self.brain_guide)

        card = QFrame()
        card.setObjectName("Card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(12, 12, 12, 12)
        card_layout.setSpacing(10)
        # 消息流：滚动区 + 每行一个圆角气泡 QFrame（不再用 QTextBrowser
        # 富文本表格——它不支持圆角、HTML 内颜色在主题切换后也无法刷新）
        self.chat_scroll = QScrollArea()
        self.chat_scroll.setObjectName("ChatScroll")
        self.chat_scroll.setWidgetResizable(True)
        self.chat_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self._init_message_host()
        card_layout.addWidget(self.chat_scroll, 1)

        action_row = QHBoxLayout()
        action_row.setSpacing(8)
        self.btn_run = QPushButton("▶ 立即执行计划")
        self.btn_run.setObjectName("primary")
        self.btn_run.setEnabled(False)
        self.btn_save = QPushButton("保存为任务")
        self.btn_save.setEnabled(False)
        self.btn_run.clicked.connect(self._run_last)
        self.btn_save.clicked.connect(self._save_last)
        action_row.addWidget(self.btn_run)
        action_row.addWidget(self.btn_save)
        action_row.addStretch(1)
        card_layout.addLayout(action_row)
        root.addWidget(card, 1)

        input_row = QHBoxLayout()
        input_row.setSpacing(10)
        self.input = QTextEdit()
        self.input.setPlaceholderText("描述你想自动化的事情，Enter 发送，Shift+Enter 换行")
        self.input.setFixedHeight(60)
        self.input.installEventFilter(self)
        input_row.addWidget(self.input, 1)
        self.btn_send = QPushButton("发送")
        self.btn_send.setObjectName("primary")
        self.btn_send.setFixedHeight(60)
        self.btn_send.setMinimumWidth(96)
        self.btn_send.clicked.connect(self._send)
        input_row.addWidget(self.btn_send)
        root.addLayout(input_row)

        self._scroll_anim: QPropertyAnimation | None = None

    # ------------------------------------------------------------------
    def eventFilter(self, obj, event):  # noqa: N802
        if obj is self.input and event.type() == event.Type.KeyPress:
            from PySide6.QtCore import Qt
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and \
                    not (event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
                self._send()
                return True
        return super().eventFilter(obj, event)

    def _toggle_ai(self, checked: bool) -> None:
        self.ai.settings.ai_enabled = checked
        self.ai.settings.save()
        self._refresh_status()
        if not checked:
            self._append("assistant", "AI 功能已关闭。你仍可在「任务」页手动编排全部自动化能力。")

    @staticmethod
    def _brain_label(state: str, gguf: bool = False) -> str:
        """按大脑加载状态机生成徽标文案（stopped/loading/loaded/failed）。"""
        noun = "本地模型（GGUF 离线）" if gguf else "本地大脑"
        return {
            "loaded": f"{noun}（离线思考中）",
            "loading": f"{noun}加载中（约 1 分钟）…",
            "failed": f"{noun}启动失败（见对话提示）",
        }.get(state, f"{noun}待加载")

    def _refresh_status(self) -> None:
        if self.ai.settings.ai_enabled:
            kind = self.ai.settings.ai_backend
            from dandanzhushou.ai import brain
            brain_ready = brain.is_ready(self.ai.settings.local_brain_model)
            guide_visible = False
            if kind == "remote":
                model = self.ai.settings.remote_model or "未命名模型"
                backend = f"外部接口·{model}"
            elif kind == "local":
                if self.ai.settings.local_model_path:
                    backend = self._brain_label(self.ai.brain_state(), gguf=True)
                else:
                    backend = "本地模型未配置"
                    guide_visible = True
            else:  # brain（默认）
                if brain_ready:
                    backend = self._brain_label(self.ai.brain_state())
                else:
                    backend = "本地大脑未就绪"
                    guide_visible = True
            if getattr(self.ai.settings, "screen_vision_enabled", False):
                backend += "·屏幕识别"
            self.lbl_backend.setText(f"● AI 已开启（{backend}）")
            self.lbl_backend.setObjectName("StatusOk")
            self.brain_guide.setVisible(guide_visible)
            if guide_visible:
                self._refresh_guide()
            if self._ask_thread is None:
                self.input.setEnabled(True)
                self.btn_send.setEnabled(True)
        else:
            self.lbl_backend.setText("○ AI 已关闭")
            self.lbl_backend.setObjectName("StatusWarn")
            self.brain_guide.setVisible(False)
            self.input.setEnabled(False)
            self.btn_send.setEnabled(False)
        self.lbl_backend.style().unpolish(self.lbl_backend)
        self.lbl_backend.style().polish(self.lbl_backend)

    def _refresh_guide(self) -> None:
        """AI 引擎对所有人开放，引导用户直接去设置页完成配置。"""
        self.guide_text.setText(
            "🧠 本地 AI 大脑尚未就绪，自然语言规划暂不可用。"
            "到「设置 → AI 引擎」下载离线大脑（约 1.2GB），或配置外部 AI 接口。")
        self.btn_open_settings.setVisible(True)

    def _send(self) -> None:
        text = self.input.toPlainText().strip()
        if not text:
            return
        self.input.clear()
        self._send_text(text)

    def _send_text(self, text: str) -> None:
        """发送一条用户消息（输入框或澄清候选链接共用此入口）。"""
        text = text.strip()
        if not text or self._ask_thread is not None:
            return
        self._append("user", text)
        # 忙时禁用输入（OCR/远程调用在后台线程，界面不卡死）
        self.btn_send.setEnabled(False)
        self.input.setEnabled(False)
        self.btn_send.setText(
            "大脑思考中（通常 15-45 秒，电脑忙时可能更久）…"
            if self.ai.brain_active() else "思考中…")

        thread = QThread(self)
        worker = _AskWorker(self.ai, text)
        worker.moveToThread(thread)
        # 持有 worker 强引用：局部变量在 _send 返回后可能被回收，
        # 导致线程事件循环空转、永不退出
        self._ask_worker = worker
        thread.started.connect(worker.run)
        worker.answered.connect(self._on_answered)
        worker.answered.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(self._on_thread_finished)
        self._ask_thread = thread
        thread.start()

    @Slot(str)
    def _on_anchor_clicked(self, href: str) -> None:
        answer = parse_answer_href(href)
        if answer:
            self._send_text(answer)

    @Slot(object)
    def _on_answered(self, resp: AIResponse) -> None:
        if resp.decision == "clarify":
            # 澄清气泡：问题 + 可点候选（也可直接在输入框自由回答）
            self._append_clarify(resp.question, resp.options)
            self._last_task = None
            self._last_risk = []
        else:
            self._append("assistant_blocked" if resp.blocked else "assistant",
                         resp.text)
            self._last_task = resp.task
            self._last_risk = list(resp.risk_actions)
        self.btn_run.setEnabled(resp.task is not None)
        self.btn_save.setEnabled(resp.task is not None)

    @Slot()
    def _on_thread_finished(self) -> None:
        if self._ask_thread is not None:
            self._ask_thread.deleteLater()
            self._ask_thread = None
        self._ask_worker = None
        self.btn_send.setText("发送")
        self._refresh_status()

    def detach_ask_thread(self) -> None:
        """关窗时调用：正在思考的线程解除 UI 回调与父子关系，挂到模块级
        引用上自然跑完，避免「QThread 运行中被销毁 → abort 闪退」。"""
        thread, worker = self._ask_thread, self._ask_worker
        if thread is None:
            return
        try:
            worker.answered.disconnect(self._on_answered)
        except (RuntimeError, TypeError):
            pass
        thread.setParent(None)
        pair = (thread, worker)
        _DETACHED_ASK.append(pair)

        def _release() -> None:
            try:
                _DETACHED_ASK.remove(pair)
            except ValueError:
                pass

        thread.finished.connect(_release)
        self._ask_thread = None
        self._ask_worker = None

    def _run_last(self) -> None:
        if not self._last_task:
            return
        # 代码级决策边界：永久删除不进回收站、不可恢复，执行前必须二次确认
        if self._last_risk:
            detail = "\n".join(f"  • {a}" for a in self._last_risk)
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle("确认永久删除")
            box.setText("以下操作将永久删除文件，不进回收站、无法恢复：\n"
                        f"{detail}\n\n确定继续执行吗？")
            box.setStandardButtons(
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            box.setDefaultButton(QMessageBox.StandardButton.No)
            if box.exec() != QMessageBox.StandardButton.Yes:
                self._append("assistant",
                             "已取消执行，任务计划仍保留，可调整后再运行。")
                return
        self.run_task_requested.emit(self._last_task)

    def _save_last(self) -> None:
        if self._last_task:
            self.save_task_requested.emit(self._last_task)
            self._append("assistant", "已保存到任务列表，可在「任务」页继续编辑。")

    def plan_saved_or_run(self) -> None:
        self._last_task = None
        self._last_risk = []
        self.btn_run.setEnabled(False)
        self.btn_save.setEnabled(False)

    # ------------------------------------------------------------------
    _MAX_MESSAGES = 200  # 消息条数上限：8GB 机器长会话内存也要有界

    def _trim_messages(self) -> None:
        """超过上限时裁掉最旧的消息（数据与气泡一并回收，stretch 在末尾）。"""
        while len(self._messages) > self._MAX_MESSAGES:
            self._messages.pop(0)
            item = self._msg_layout.takeAt(0)
            w = item.widget() if item is not None else None
            if w is not None:
                w.deleteLater()

    def _init_message_host(self) -> None:
        host = QWidget()
        host.setObjectName("ChatMsgHost")
        self._msg_layout = QVBoxLayout(host)
        self._msg_layout.setContentsMargins(14, 12, 14, 12)
        self._msg_layout.setSpacing(10)
        self._msg_layout.addStretch(1)
        self.chat_scroll.setWidget(host)

    def on_theme_changed(self) -> None:
        """明暗主题切换后整体重建消息流：QFrame 底色随 QSS 自动换，但链接
        文本颜色内联在富文本里，必须用新主题色重新生成。整体替换 host
        （逐项 takeAt + deleteLater 在全局 repolish 期间有原生崩溃风险）。"""
        old = self.chat_scroll.takeWidget()
        if old is not None:
            old.deleteLater()
        self._init_message_host()
        for m in self._messages:
            self._msg_layout.insertWidget(
                self._msg_layout.count() - 1,
                self._make_row(m["role"], m["text"],
                               m.get("options") or [],
                               m.get("suggestions") or []))

    def _append(self, role: str, text: str,
                suggestions: list[str] | None = None) -> None:
        self._messages.append({"role": role, "text": text,
                               "options": [],
                               "suggestions": list(suggestions or [])})
        self._msg_layout.insertWidget(
            self._msg_layout.count() - 1,
            self._make_row(role, text, [], list(suggestions or [])))
        self._trim_messages()
        self._scroll_to_bottom()

    def _make_row(self, role: str, text: str, options: list[str],
                  suggestions: list[str]) -> QWidget:
        """构造一行气泡：用户靠右（行动蓝），助手/拦截靠左。"""
        obj = {"user": "BubbleUser", "assistant_blocked": "BubbleBlocked"
               }.get(role, "BubbleAI")
        bubble = QFrame()
        bubble.setObjectName(obj)
        # Maximum 水平策略：短文本气泡贴合内容，最长不超过 560
        bubble.setSizePolicy(QSizePolicy.Policy.Maximum,
                             QSizePolicy.Policy.Preferred)
        bubble.setMaximumWidth(560)
        lay = QVBoxLayout(bubble)
        lay.setContentsMargins(12, 9, 12, 9)
        lbl = QLabel()
        lbl.setWordWrap(True)
        lbl.setTextFormat(Qt.TextFormat.RichText)
        lbl.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.LinksAccessibleByMouse)
        # QLabel 默认不外链导航，点击只发 linkActivated，由本页拦截
        lbl.linkActivated.connect(self._on_anchor_clicked)
        lbl.setText(self._bubble_html(role, text, options, suggestions))
        lay.addWidget(lbl)

        row = QWidget()
        row_lay = QHBoxLayout(row)
        row_lay.setContentsMargins(0, 0, 0, 0)
        if role == "user":
            row_lay.addStretch(1)
            row_lay.addWidget(bubble)
        else:
            row_lay.addWidget(bubble)
            row_lay.addStretch(1)
        return row

    def _bubble_html(self, role: str, text: str, options: list[str],
                     suggestions: list[str]) -> str:
        c = colors(self.ai.settings.theme)
        body = html.escape(text).replace("\n", "<br>")
        if role == "assistant_blocked":
            body = f"⛔ 合规拦截<br>{body}"
        # 欢迎/建议链接：每行一个，› 引导
        if role == "assistant" and suggestions:
            rows = []
            for opt in suggestions[:3]:
                opt = opt.strip()
                if not opt:
                    continue
                href = f"{_ANSWER_SCHEME}://answer/{quote(opt)}"
                rows.append(
                    f'<a href="{href}"><font color="{c["primary"]}">'
                    f'› {html.escape(opt)}</font></a>')
            if rows:
                body += "<br><br>" + "<br>".join(rows)
        # 澄清候选：追问句下一行排开
        if role == "clarify":
            links = render_option_links(options, link_color=c["primary"])
            if links:
                body = f"🤔 {body}<br><br>可直接回答，或点选：<br>{links}"
            else:
                body = f"🤔 {body}"
        return body

    def _scroll_to_bottom(self) -> None:
        """新气泡平滑落底（200ms OutCubic），弱 CPU 下也只是整数插值。"""
        bar = self.chat_scroll.verticalScrollBar()

        def _go() -> None:
            # 气泡插入后滚动范围要等滚动区布局激活才刷新：先按 sizeHint
            # 同步一次 host 尺寸（widgetResizable 下宽度仍由滚动区管理），
            # 立刻就能读到正确的 maximum
            host = self.chat_scroll.widget()
            if host is not None:
                host.adjustSize()
            anim = QPropertyAnimation(bar, b"value", self)
            anim.setDuration(200)
            anim.setStartValue(bar.value())
            anim.setEndValue(bar.maximum())
            anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            anim.start()
            anim.finished.connect(anim.deleteLater)  # 用完即销毁，防父对象积累
            self._scroll_anim = anim  # 强引用，防局部变量被回收

        QTimer.singleShot(0, _go)

    def _append_clarify(self, question: str, options: list[str]) -> None:
        """澄清气泡：追问文本 + 候选答案链接（点链接等同发送该消息）。"""
        self._messages.append({"role": "clarify", "text": question or "",
                               "options": list(options), "suggestions": []})
        self._msg_layout.insertWidget(
            self._msg_layout.count() - 1,
            self._make_row("clarify", question or "", list(options), []))
        self._trim_messages()
        self._scroll_to_bottom()
