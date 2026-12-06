# -*- coding: utf-8 -*-
"""主窗口：侧边栏导航 + 各功能页 + 引擎/API/主题联动。"""
from __future__ import annotations

import queue
import threading

from PySide6.QtCore import (
    QEasingCurve, QMetaObject, QPropertyAnimation, QRect, Qt, QThread,
    QTimer, Slot,
)
from PySide6.QtWidgets import (
    QButtonGroup, QFrame, QGraphicsOpacityEffect, QHBoxLayout, QLabel,
    QMainWindow, QPushButton, QScrollArea, QStackedWidget, QVBoxLayout,
    QWidget, QMessageBox,
)

from dandanzhushou import APP_NAME, __version__
from dandanzhushou.ai.engine import AIEngine
from dandanzhushou.ai import trust as trust_eval
from dandanzhushou.api_server import ApiServer
from dandanzhushou.config import DATA_DIR, Settings
from dandanzhushou.core import Task, storage
from dandanzhushou.core.automation.web_ops import WebAutomation
from dandanzhushou.core.engine import TaskEngine, WebBridge, InteractionBridge
from dandanzhushou.core.monitor import Monitor
from dandanzhushou.core.scheduler import SchedulerError, TaskScheduler
from dandanzhushou.security import audit
from dandanzhushou.security.vault import Vault
from dandanzhushou.ui import theme
from dandanzhushou.ui.credential_dialog import CredentialDialog
from dandanzhushou.ui.user_interaction_dialog import UserInteractionDialog
from dandanzhushou.ui.chat_page import ChatPage
from dandanzhushou.ui.logs_page import LogsPage
from dandanzhushou.ui.monitor_page import MonitorPage
from dandanzhushou.ui.settings_page import SettingsPage
from dandanzhushou.ui.alipay_page import AlipayPage
from dandanzhushou.ui.tasks_page import TasksPage
from dandanzhushou.ui.vault_page import VaultPage


class MainWindow(QMainWindow):
    def __init__(self, app, settings: Settings) -> None:
        super().__init__()
        self._app = app
        self.settings = settings
        self.setWindowTitle(APP_NAME)
        # 初始尺寸必须在屏幕「工作区」（扣除任务栏）内：否则在 1280×720 等
        # 小屏上，窗口底部的对话输入框/按钮行会被任务栏与屏幕边缘裁掉，
        # 用户会看到「界面显示不全/什么都没法操作」
        self.setMinimumSize(960, 600)
        self._frame_fitted = False
        self._fit_to_work_area()

        # ---- 核心对象 ----
        self.vault = Vault(role=settings.role)
        self.ai = AIEngine(settings)
        self.web = WebAutomation()
        self.bridge = WebBridge()
        self.interaction = InteractionBridge()
        self.interaction.confirm_requested.connect(
            self._on_confirm_requested)
        self.interaction.credentials_required.connect(
            self._on_credentials_requested)
        self.interaction.user_action_required.connect(
            self._on_user_action_required)
        self.interaction.user_action_closed.connect(
            self._on_user_action_closed)
        self._user_dialog: UserInteractionDialog | None = None
        self._pending_user_action_close: str | None = None
        self.engine = TaskEngine(role=settings.role, vault=self.vault,
                                 web_bridge=self.bridge,
                                 allow_input=settings.input_control_enabled,
                                 allow_vision=settings.screen_vision_enabled,
                                 allow_human=settings.human_like_input,
                                 interaction_bridge=self.interaction,
                                 replanner=self.ai.replan,
                                 candidate_picker=self.ai.pick_candidate,
                                 page_judge=self.ai.judge_page,
                                 page_entry_judge=self.ai.judge_entry_page,
                                 search_planner=self.ai.plan_search,
                                 trust_scorer=trust_eval.evaluate)
        self.engine_thread: QThread | None = None
        self.api = ApiServer(settings, self.ai)

        # ---- 监控核心（后台采样线程，随窗口生命周期启停）----
        self.monitor = Monitor()
        self.monitor.start()

        # ---- 调度中心：界面任务统一经调度队列执行 ----
        # 桌面租约恒 1，与「一屏一鼠标」语义一致；多任务改为有序排队，
        # 不再出现 set_pending_task 被后提交任务覆盖的问题
        self.scheduler = TaskScheduler(max_workers=4, gui_slots=1,
                                       max_queue=256)
        self.monitor.set_scheduler(self.scheduler)

        # ---- 页面 ----
        self.page_chat = ChatPage(self.ai)
        self.page_chat.run_task_requested.connect(self._run_from_chat)
        self.page_chat.save_task_requested.connect(self._on_save_task_from_chat)
        self.page_chat.open_settings_requested.connect(
            lambda: self._switch(self.stack.indexOf(self.page_settings)))
        self.page_tasks = TasksPage(settings, self._run_task)
        self.page_alipay = AlipayPage(settings)
        self.page_monitor = MonitorPage(settings, self.monitor,
                                        scheduler_stats_fn=self.scheduler.stats)
        self.page_vault = VaultPage(settings, self.vault)
        self.page_logs = LogsPage(settings)
        self.page_settings = SettingsPage(settings, self.vault)

        self._nav = [
            ("💬", "AI 对话", self.page_chat),
            ("🧩", "任务", self.page_tasks),
            ("💰", "支付宝账单", self.page_alipay),
            ("📊", "监控", self.page_monitor),
            ("🔐", "凭据库", self.page_vault),
            ("📋", "审计日志", self.page_logs),
            ("⚙️", "设置", self.page_settings),
        ]
        # 所有页面默认对全部用户开放，不再有开发者模式白名单
        self.stack = QStackedWidget()
        for _, _, page in self._nav:
            self.stack.addWidget(page)
        # 切页淡入动画对象（强引用防被 GC）；效果用完即卸，不持久挂载
        self._page_anim: QPropertyAnimation | None = None
        self._nav_anim: QPropertyAnimation | None = None
        self._bar_anim: list[QPropertyAnimation] = []
        self._shell_ready = False
        self._sidebar_collapsed = False

        central = QWidget()
        central.setObjectName("background")
        # 注意：一个 QWidget 只能安装一个布局。早期版本在此先建了 QVBoxLayout
        # 又建 QHBoxLayout，第二个布局被 Qt 静默拒绝，侧边栏与页面堆栈失去
        # 几何管理，窗口表现为白屏。这里只能保留唯一的 QHBoxLayout。
        h = QHBoxLayout(central)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(0)
        h.addWidget(self._build_sidebar())
        h.addWidget(self.stack, 1)
        self.setCentralWidget(central)

        # ---- 信号联动 ----
        self.page_tasks.bind_stop(lambda: self.engine.request_stop())
        self.engine.progress.connect(self.page_tasks.on_progress)
        self.engine.step_state.connect(self.page_tasks.on_step_state)
        self.engine.log_message.connect(self.page_tasks.on_log)
        self.engine.task_finished.connect(self.page_tasks.on_finished)
        self.engine.task_finished.connect(self._on_engine_finished_for_monitor)
        self.page_settings.saved.connect(self._on_settings_saved)
        # 凭据删除权限不足时的一键提权入口：直接切到设置页由用户切换角色
        self.page_vault.admin_requested.connect(
            lambda: self._switch(self.stack.indexOf(self.page_settings)))

        # 默认页
        self._apply_dev_nav()
        self.nav_group.button(0).setChecked(True)
        self._switch(0)

        self.statusBar().showMessage(
            f"{APP_NAME} v{__version__} ｜ 本地运行 · 离线可用 ｜ 数据目录 {DATA_DIR}")
        self.statusBar().setSizeGripEnabled(False)

        if self.settings.api_enabled:
            # 延迟到事件循环启动后再开服务，避免阻塞窗口显示
            QTimer.singleShot(800, self._apply_api_state)

        # 已下载大脑模型（或配置了自定义 GGUF）时，启动后后台异步加载
        # （不阻塞窗口），让用户的第一句话与执行中重规划都能立即用上大脑
        QTimer.singleShot(1500, self.ai.warmup)
        # warmup 后再刷一次对话页徽标：stopped→loading/失败 的跳变发生在
        # 页面首次构造之后；loaded/failed 的终态由 chat_page 监听信号刷新
        QTimer.singleShot(1700, self.page_chat._refresh_status)

        audit.record("APP_START")

    # ------------------------------------------------------------------
    _SIDEBAR_EXPANDED = 200
    _SIDEBAR_COLLAPSED = 76
    _COLLAPSE_AT_WIDTH = 1060

    def _build_sidebar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("Sidebar")
        bar.setFixedWidth(self._SIDEBAR_EXPANDED)
        layout = QVBoxLayout(bar)
        layout.setContentsMargins(0, 16, 0, 14)
        layout.setSpacing(4)

        # 品牌行：圆角蛋形徽标 + 名称（窄屏时只留徽标居中）
        brand_row = QHBoxLayout()
        brand_row.setContentsMargins(16, 0, 16, 16)
        brand_row.setSpacing(10)
        tile = QLabel("🥚")
        tile.setFixedSize(30, 30)
        tile.setAlignment(Qt.AlignmentFlag.AlignCenter)
        tile.setStyleSheet(
            "background: #2f6bff; border-radius: 10px; font-size: 16px;")
        brand_row.addWidget(tile)
        self.logo_title = QLabel("蛋蛋助手")
        self.logo_title.setObjectName("AppTitle")
        brand_row.addWidget(self.logo_title, 1)
        layout.addLayout(brand_row)

        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        self.nav_buttons: list[QPushButton] = []
        for idx, (emoji, name, _page) in enumerate(self._nav):
            btn = QPushButton(f"{emoji}  {name}")
            btn.setObjectName("NavButton")
            btn.setCheckable(True)
            btn.setToolTip(name)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _=False, i=idx: self._switch(i))
            self.nav_group.addButton(btn, idx)
            self.nav_buttons.append(btn)
            layout.addWidget(btn)
        layout.addStretch(1)

        footer = QLabel("● 本地优先 · 合规运行")
        footer.setObjectName("SidebarFooter")
        footer.setContentsMargins(18, 0, 0, 0)
        self.sidebar_footer = footer
        layout.addWidget(footer)

        # 导航态滑动指示器（衬于按钮之下，由 _switch 驱动滑动）
        self.nav_indicator = QFrame(bar)
        self.nav_indicator.setObjectName("NavIndicator")
        self.nav_indicator.hide()
        self.nav_indicator.lower()
        return bar

    def _indicator_rect(self, idx: int) -> QRect:
        """指示器相对侧边栏的目标几何（贴齐按钮，但 x/宽按侧栏内边距收）。"""
        btn = self.nav_buttons[idx]
        geo = btn.geometry()
        return QRect(10, geo.y(), self.sender_sidebar_width() - 20, geo.height())

    def sender_sidebar_width(self) -> int:
        return self.nav_indicator.parent().width()

    def _place_indicator(self, idx: int, animate: bool) -> None:
        if not self.nav_buttons:
            return
        rect = self._indicator_rect(idx)
        if rect.height() <= 0:          # 布局尚未完成，showEvent 后再摆
            return
        self.nav_indicator.show()
        if not animate:
            self.nav_indicator.setGeometry(rect)
            return
        self._nav_anim = QPropertyAnimation(self.nav_indicator, b"geometry", self)
        self._nav_anim.setDuration(200)
        self._nav_anim.setStartValue(self.nav_indicator.geometry())
        self._nav_anim.setEndValue(rect)
        self._nav_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._nav_anim.start()

    def _apply_dev_nav(self) -> None:
        """所有功能对全部用户开放：不再按开发者模式裁剪导航。"""
        for button in self.nav_buttons:
            button.setVisible(True)
        self.page_alipay.apply_dev_visibility()
        self.page_settings._apply_dev_visibility()

    def _switch(self, idx: int) -> None:
        if self.stack.currentIndex() != idx:
            self.stack.setCurrentIndex(idx)
            if self._shell_ready:
                self._fade_in_page(idx)
        self.nav_group.button(idx).setChecked(True)
        self._place_indicator(idx, animate=self._shell_ready)

    def _fade_in_page(self, idx: int) -> None:
        """页面切换：220ms 淡入（OutQuad），克制不抢内容。

        效果在动画结束时立即卸载：QGraphicsEffect 会让 widget 走离屏 pixmap
        渲染，QScrollArea（设置页）在该路径下会残留首次显示时的内容尺寸
        缓存，表现为切页后内容截断、滚动或 resize 后才恢复。稳态（opacity=1）
        下卸载效果零视觉差异，所有页面回到原生渲染路径。
        """
        page = self.stack.widget(idx)
        # 快速连续切页：先停掉旧动画并清掉其他页面残留的效果
        if self._page_anim is not None:
            self._page_anim.stop()
        for i in range(self.stack.count()):
            w = self.stack.widget(i)
            if w is not page and w.graphicsEffect() is not None:
                w.setGraphicsEffect(None)
        page.setGraphicsEffect(None)
        fx = QGraphicsOpacityEffect(page)
        fx.setOpacity(0.0)
        page.setGraphicsEffect(fx)
        anim = QPropertyAnimation(fx, b"opacity", self)
        anim.setDuration(220)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setEasingCurve(QEasingCurve.Type.OutQuad)
        anim.finished.connect(lambda p=page: self._settle_page_effect(p))
        self._page_anim = anim
        anim.start()

    def _settle_page_effect(self, page: QWidget) -> None:
        """淡入落定：卸载透明效果，并让页内滚动区重算内容尺寸/滚动范围。"""
        page.setGraphicsEffect(None)
        for sa in page.findChildren(QScrollArea):
            content = sa.widget()
            if content is not None:
                content.updateGeometry()

    # ------------------------------------------------------------------
    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().resizeEvent(event)
        # 窄屏响应式：侧栏折叠为图标轨（<1060px），宽屏恢复完整导航
        should_collapse = self.width() < self._COLLAPSE_AT_WIDTH
        if should_collapse != self._sidebar_collapsed and self._shell_ready:
            self._set_sidebar_collapsed(should_collapse)
        elif self.nav_indicator.isVisible():
            idx = self.stack.currentIndex()
            self._place_indicator(idx, animate=False)

    def _set_sidebar_collapsed(self, collapsed: bool, animate: bool = True) -> None:
        self._sidebar_collapsed = collapsed
        bar = self.nav_indicator.parent()
        target_w = self._SIDEBAR_COLLAPSED if collapsed else self._SIDEBAR_EXPANDED
        if animate:
            # 宽度用 min/max 双属性动画夹住（180ms），布局同步平滑收缩
            self._bar_anim = []
            for prop in (b"minimumWidth", b"maximumWidth"):
                anim = QPropertyAnimation(bar, prop, self)
                anim.setDuration(180)
                anim.setStartValue(bar.width())
                anim.setEndValue(target_w)
                anim.setEasingCurve(QEasingCurve.Type.OutCubic)
                anim.start()
                self._bar_anim.append(anim)
        else:
            bar.setFixedWidth(target_w)
        self.logo_title.setVisible(not collapsed)
        self.sidebar_footer.setVisible(not collapsed)
        for (emoji, name, _page), btn in zip(self._nav, self.nav_buttons):
            btn.setText(emoji if collapsed else f"{emoji}  {name}")
        # 折叠动画结束后指示器再按新宽度就位（瞬时，避免横向拉扯）
        delay = 190 if animate else 0
        QTimer.singleShot(delay, lambda: self._place_indicator(
            self.stack.currentIndex(), animate=False))

    def showEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().showEvent(event)
        if not self._frame_fitted:
            self._frame_fitted = True
            # show 之后才能拿到真实的窗口外框（标题栏/调整边框）尺寸，
            # 用 0 延迟等布局完成后再按外框精确收进工作区。
            QTimer.singleShot(0, self._fit_frame_to_work_area)
            # 布局完成后：指示器就位于当前页 + 首屏淡入；并同步一次折叠态
            QTimer.singleShot(0, self._bootstrap_shell_motion)

    def _bootstrap_shell_motion(self) -> None:
        self._shell_ready = True
        # 初始窗口可能就小于折叠阈值（小屏）：瞬时进入正确形态，不播动画
        if self.width() < self._COLLAPSE_AT_WIDTH:
            self._sidebar_collapsed = False  # 强制下面的分支执行
            self._set_sidebar_collapsed(True, animate=False)
        self._place_indicator(self.stack.currentIndex(), animate=False)
        self._fade_in_page(0)

    def _fit_to_work_area(self) -> None:
        """把初始尺寸/位置限制在主屏工作区内（排除任务栏）。

        Qt 的 resize 对顶层窗口设置的是客户区尺寸，加上标题栏与调整边框
        后整窗会再高出约 37px，因此垂直方向额外预留窗口边框余量；
        show 之后 _fit_frame_to_work_area 还会按真实外框再校正一次。
        """
        screen = self.screen() or self._app.primaryScreen()
        avail = screen.availableGeometry()
        # 极小屏幕上连「最小尺寸」也不能超过工作区，否则底部控件永远不可见
        self.setMinimumSize(min(960, avail.width()),
                            min(600, max(480, avail.height() - 40)))
        w = min(1280, avail.width() - 16)
        h = min(820, max(self.minimumHeight(), avail.height() - 40))
        self.resize(max(self.minimumWidth(), w),
                    max(self.minimumHeight(), h))
        self.move(avail.x() + (avail.width() - w) // 2,
                  avail.y() + (avail.height() - h) // 2)

    def _fit_frame_to_work_area(self) -> None:
        """show 后按真实外框把整窗（含标题栏/边框）精确收进工作区并居中。"""
        screen = self.screen() or self._app.primaryScreen()
        avail = screen.availableGeometry()
        frame = self.frameGeometry()
        over_w = frame.width() - avail.width()
        over_h = frame.height() - avail.height()
        if over_w > 0 or over_h > 0:
            self.resize(max(self.minimumWidth(), self.width() - max(over_w, 0)),
                        max(self.minimumHeight(), self.height() - max(over_h, 0)))
        frame = self.frameGeometry()
        self.move(avail.x() + (avail.width() - frame.width()) // 2,
                  avail.y() + (avail.height() - frame.height()) // 2)

    # ------------------------------------------------------------------
    # 任务执行
    # ------------------------------------------------------------------
    def _run_from_chat(self, task: Task) -> None:
        self._switch(1)
        self.page_tasks.execute_external(task)
        # execute_external 内部会触发 runner（即 _run_task）

    def _run_task(self, task: Task) -> None:
        if self.engine_thread is None:
            self._start_engine_thread()

        def runner(ctx) -> None:
            # 调度器工作线程：把启动请求投递到 engine 所在 QThread，
            # 再阻塞等 task_finished——桌面租约必须持有到任务真正结束，
            # 否则下一个 GUI 任务会与本任务同时抢同一套键鼠
            done = threading.Event()
            result: dict[str, object] = {"ok": False, "summary": ""}

            def on_finished(ok: bool, summary: str) -> None:
                result["ok"] = ok
                result["summary"] = summary
                done.set()

            self.engine.task_finished.connect(on_finished)
            try:
                self.engine.role = self.settings.role
                self.engine.allow_input = self.settings.input_control_enabled
                self.engine.allow_vision = self.settings.screen_vision_enabled
                self.engine.allow_human = self.settings.human_like_input
                self.engine.set_pending_task(task)
                QMetaObject.invokeMethod(self.engine, "launch",
                                         Qt.ConnectionType.QueuedConnection)
                stop_requested = False
                while not done.wait(0.1):
                    # 协作式取消：调度侧置标记 -> 引擎侧请求停止
                    if ctx.is_cancelled() and not stop_requested:
                        stop_requested = True
                        QMetaObject.invokeMethod(
                            self.engine, "request_stop",
                            Qt.ConnectionType.QueuedConnection)
            finally:
                self.engine.task_finished.disconnect(on_finished)
            if ctx.is_cancelled():
                # 交由调度器落 CANCELLED（而非 DONE/FAILED）
                raise RuntimeError("任务已取消")
            if not result["ok"]:
                raise RuntimeError(str(result["summary"])[:300] or "任务执行失败")

        try:
            self.scheduler.submit(name=task.name, runner=runner,
                                  needs_gui=True, agent_id="gui",
                                  max_retries=0)
        except SchedulerError as exc:
            QMessageBox.warning(self, "任务未受理", str(exc))

    def _start_engine_thread(self) -> None:
        self.engine_thread = QThread()
        self.engine.moveToThread(self.engine_thread)
        self.engine_thread.start()
        # 网页步骤：工作线程发请求 -> 界面线程转交给后台线程（内置 WebView2）执行
        self.bridge.requested.connect(self._on_web_request)

    @Slot(object, object)
    def _on_web_request(self, step_dict: dict, q) -> None:
        # 网页步骤是阻塞式的（等页面加载/脚本返回），不能在界面线程里跑：
        # 内置浏览器有自己的 STA 线程，这里再开一个工作线程承接，主界面
        # 始终保持可操作。
        def _run() -> None:
            try:
                result = self.web.execute_dict(step_dict)
            except Exception as exc:  # noqa: BLE001
                result = {"ok": False, "message": str(exc)}
            q.put(result)

        threading.Thread(target=_run, name="web-step", daemon=True).start()

    @Slot(str, object)
    def _on_confirm_requested(self, prompt: str, q) -> None:
        """工作线程请求用户确认（低置信元素点击等），弹窗后回传布尔结果。"""
        answer = QMessageBox.question(
            self, "需要你确认操作", prompt,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        q.put(answer == QMessageBox.StandardButton.Yes)

    @Slot(list, object)
    def _on_credentials_requested(self, requests: list, q) -> None:
        """工作线程在任务开始前一次性索要登录信息；取消则回传 None。"""
        task_name = (requests[0].get("task_name", "当前任务")
                     if requests else "当前任务")
        q.put(CredentialDialog.ask(self, task_name, requests))

    @Slot(dict, object)
    def _on_user_action_required(self, payload: dict, q) -> None:
        """工作线程请求人工操作（验证码/登录交接等）：弹出**非模态**等待窗。

        不能模态：用户要切到网页窗口里登录/过验证码，再切回本框点完成。
        历史 bug：dlg.exec() 默认应用级模态，会把独立网页窗口整体禁用，
        点任务栏只把焦点弹回本框。工作线程本就在队列上阻塞等结果，
        这里 show() 后由 finished 信号把结果塞回队列即可。
        """
        # 无父窗口：在任务栏有独立按钮，方便用户在网页窗口与本框间切换
        dlg = UserInteractionDialog(payload)
        # 本框停留期间不应阻止应用在主窗口关闭时退出（closeEvent 会主动关它）
        dlg.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        if self._pending_user_action_close is not None:
            # 自动检测在对话框弹出前就完成了：直接按结果收尾，不再弹窗
            reason = self._pending_user_action_close
            self._pending_user_action_close = None
            dlg.close_from_worker(reason)
            q.put(dlg.result_dict())
            dlg.deleteLater()
            return
        self._user_dialog = dlg

        def _finish(_code: int) -> None:
            if self._user_dialog is dlg:
                self._user_dialog = None
            q.put(dlg.result_dict())
            dlg.deleteLater()

        dlg.finished.connect(_finish)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        # 心跳：告知工作线程对话框已成功弹出（弹窗链路存活），其兜底
        # deadline 随之解除——用户在超时态选择「继续等待/重试」是合法路径，
        # 不再被工作线程按绝对时点误杀（2026-10-22 GUI 实测发现）。
        try:
            q.put_nowait({"status": "shown"})
        except queue.Full:  # noqa: PERF203 - 心跳丢失无碍，结果仍会送达
            pass

    @Slot(str)
    def _on_user_action_closed(self, reason: str) -> None:
        """工作线程主动关闭等待对话框（auto_done / task_stopped）。"""
        if self._user_dialog is not None:
            self._user_dialog.close_from_worker(reason)
        else:
            self._pending_user_action_close = reason

    @Slot(bool, str)
    def _on_engine_finished_for_monitor(self, ok: bool, _summary: str) -> None:
        # 把每次任务执行结果计入监控台账（引擎未上报耗时，这里传 0）
        # 平均耗时用引擎实测值（引擎在线程里发射信号前写入 last_elapsed_s）
        # 终态按引擎的 last_outcome 上报：用户主动取消不得计入失败率
        self.monitor.record_task_outcome(
            ok, float(getattr(self.engine, "last_elapsed_s", 0.0) or 0.0),
            outcome=getattr(self.engine, "last_outcome", None))

    # ------------------------------------------------------------------
    def _on_save_task_from_chat(self, task: Task) -> None:
        storage.save_task(task)
        self.page_tasks.reload_tasks(select_id=task.id)
        self.page_chat.plan_saved_or_run()

    def _on_settings_saved(self) -> None:
        theme.apply_theme(self._app, self.settings.theme)
        self.vault.role = self.settings.role
        self.engine.role = self.settings.role
        self.engine.allow_input = self.settings.input_control_enabled
        self.engine.allow_vision = self.settings.screen_vision_enabled
        self.engine.allow_human = self.settings.human_like_input
        # 外部/本地 AI 的地址、密钥、模型可能已变更，解除熔断并重建后端
        self.ai.reset_backends()
        # OCR/UIA 语言与帧缓存一并刷新（可能新装了语言包或刚完成授权）
        from dandanzhushou.core.automation import screen_vision, uia_probe
        screen_vision.reset_cache()
        uia_probe.reset_cache()
        # 气泡内链接颜色内联在富文本里，主题切换后需按新色重建消息流
        self.page_chat.on_theme_changed()
        self.page_chat._refresh_status()
        self._apply_api_state()

    # ------------------------------------------------------------------
    # API
    # ------------------------------------------------------------------
    def _apply_api_state(self) -> None:
        if self.settings.api_enabled:
            try:
                url = self.api.start()
                self.statusBar().showMessage(f"开放 API 已启动：{url}", 8000)
            except Exception as exc:  # noqa: BLE001
                self.settings.api_enabled = False
                self.settings.save()
                QMessageBox.warning(self, "API 启动失败",
                                    f"端口可能被占用或证书生成失败：{exc}")
        else:
            self.api.stop()

    # ------------------------------------------------------------------
    def closeEvent(self, event) -> None:  # noqa: N802
        try:
            # 非模态人工操作等待窗是无父窗口，退出前主动收掉（按取消回传）
            if self._user_dialog is not None:
                self._user_dialog.close_from_worker("task_stopped")
            self.api.stop()
            self.web.close()
            self.page_settings.stop_brain_download()
            # 正在思考的 ask 线程无法被打断：解除父子关系挂到模块级引用上，
            # 让它自然跑完——绝不能带着运行中的 QThread 销毁对象（Qt abort）。
            self.page_chat.detach_ask_thread()
            self.engine.request_stop()  # 运行中的任务协作式停下，quit 才等得动
            # 关闭调度中心：不再受理新任务；守护执行线程随进程退出
            self.scheduler.shutdown(wait=False)
            self.ai.shutdown()  # 释放本地大脑模型与推理线程
            self.monitor.stop()  # 通知采样线程退出（daemon，无需 join）
            if self.engine_thread is not None:
                self.engine_thread.quit()
                self.engine_thread.wait(3000)
            audit.record("APP_EXIT")
        finally:
            event.accept()
