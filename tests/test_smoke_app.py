# -*- coding: utf-8 -*-
"""GUI 离屏冒烟测试：所有页面可构建、可切换，AI 对话链路通畅。"""
import gc
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from dandanzhushou.config import Settings  # noqa: E402
from dandanzhushou.ui.main_window import MainWindow  # noqa: E402

app = QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _cleanup_windows():
    yield
    app.processEvents()
    app.closeAllWindows()
    app.processEvents()
    gc.collect()


def _make_window() -> MainWindow:
    settings = Settings()
    settings.agreement_accepted = True
    settings.onboarding_done = True
    win = MainWindow(app, settings)
    app.processEvents()
    return win


def test_main_window_all_pages_build():
    win = _make_window()
    for i in range(win.stack.count()):
        win._switch(i)
        app.processEvents()
    assert win.windowTitle()
    win.web.close()


def test_main_window_fits_screen_work_area():
    """回归：初始窗口曾硬编码 1280x820，在 1280x720 屏上底部输入框被任务栏
    裁掉，用户看到「显示不全」。初始尺寸必须不超过屏幕工作区。"""
    win = _make_window()
    avail = app.primaryScreen().availableGeometry()
    assert win.width() <= avail.width(), (win.width(), avail.width())
    assert win.height() <= avail.height(), (win.height(), avail.height())
    # 对话页输入框/发送按钮必须在窗口可见区域内
    page = win.page_chat
    page.render  # noqa: B018 - 确保控件已构建
    assert page.input.isVisibleTo(page)
    assert page.btn_send.isVisibleTo(page)
    assert page.input.y() + page.input.height() <= page.height()
    win.web.close()


def test_main_window_content_actually_laid_out():
    """回归：曾有一个 QWidget 被装了两个布局，第二个被 Qt 静默拒绝，
    侧边栏与页面堆栈失去几何管理，用户看到白屏。"""
    win = _make_window()
    central = win.centralWidget()
    layout = central.layout()
    assert layout is not None, "中心区域没有任何布局，窗口会白屏"
    assert layout.count() == 2, "布局必须同时管理侧边栏与页面堆栈"
    win.show()
    app.processEvents()
    # 页面堆栈必须实际占据除侧边栏（展开态）外的宽度，而不是缩在角落；
    # 窄屏下侧栏可能正在播放折叠动画，用展开宽度比较可避免时序抖动
    assert win.stack.width() >= win.width() - win._SIDEBAR_EXPANDED - 4
    assert win.stack.height() > 400
    win.close()
    win.web.close()


def _wait_ask_done(page, timeout_ms: int = 5000) -> None:
    """AI 调用在后台 QThread 执行：泵事件直到 worker 回主线程收尾。"""
    import time
    end = time.monotonic() + timeout_ms / 1000
    app.processEvents()
    while page._ask_thread is not None and time.monotonic() < end:
        app.processEvents()
        page._ask_thread.wait(50) if page._ask_thread is not None else None
    assert page._ask_thread is None, "AI 后台线程超时未结束"


def test_chat_page_plans_task():
    """规则引擎已移除：沙箱无大脑模型，用内存假大脑覆盖「规划完成→点亮
    立即执行/保存按钮」的 GUI 链路；无模型引导链路见另一条用例。"""
    from dandanzhushou.ai.engine import AIResponse
    from dandanzhushou.core import Step, Task

    win = _make_window()
    page = win.page_chat
    real_ai = page.ai

    class _FakeAI:
        settings = real_ai.settings

        def brain_active(self) -> bool:
            return True

        def ask(self, text: str) -> AIResponse:
            task = Task(name="冒烟计划", steps=[
                Step(type="web_open",
                     params={"url": "https://example.com"}),
            ])
            return AIResponse("计划好了", task=task, backend="local_llm")

    page.ai = _FakeAI()
    page.input.setPlainText("打开 https://example.com 并截图")
    page._send()
    _wait_ask_done(page)
    assert page.btn_run.isEnabled()
    assert page.btn_save.isEnabled()
    assert page._last_task is not None
    win.web.close()


def test_chat_page_without_brain_shows_guide():
    """无大脑模型时：发送消息不点亮执行按钮，显示引导，任务为 None。"""
    win = _make_window()
    page = win.page_chat
    # 默认 brain 后端 + 沙箱无模型：引导卡片处于显式可见状态
    # （窗口未 show 时用 isVisibleTo 判定祖先一旦可见它就可见）
    assert page.brain_guide.isVisibleTo(page)
    page.input.setPlainText("打开 https://example.com 并截图")
    page._send()
    _wait_ask_done(page)
    assert page.btn_run.isEnabled() is False
    assert page.btn_save.isEnabled() is False
    assert page._last_task is None
    win.web.close()


def test_monitor_chart_window_uses_fixed_time_domain():
    """时间窗必须让 X 轴锚定 [now-seconds, now]：软件只运行了几分钟时，
    切到 1 小时/24 小时也要看到整窗坐标轴跨度（回归：曾取数据自身 min/max，
    数据不足整窗时切窗口画面毫无变化，用户看到「按钮没用」）。"""
    win = _make_window()
    card = win.page_monitor.chart_cpu_mem
    card._on_window(3600)
    app.processEvents()
    assert card.chart._t_end - card.chart._t_start == pytest.approx(3600, abs=2)
    card._on_window(86400)
    app.processEvents()
    assert card.chart._t_end - card.chart._t_start == pytest.approx(86400, abs=2)
    win.web.close()


def test_page_fade_effect_removed_after_animation():
    """切页淡入落定后 QGraphicsOpacityEffect 必须卸载。持久挂在含 QScrollArea
    的设置页上会走离屏 pixmap 渲染，首次显示内容尺寸缓存过期，表现为内容
    截断、滚动或 resize 窗口后才恢复。"""
    import time
    win = _make_window()
    win.show()
    app.processEvents()
    for i in range(win.stack.count()):
        win._switch(i)
        end = time.monotonic() + 1.0
        while time.monotonic() < end and \
                win.stack.widget(i).graphicsEffect() is not None:
            app.processEvents()
            time.sleep(0.02)
    assert all(win.stack.widget(i).graphicsEffect() is None
               for i in range(win.stack.count()))
    win.close()
    win.web.close()


def test_settings_page_fields_populate():
    win = _make_window()
    # 设置页控件与 Settings 初始值一致
    assert win.page_settings.cmb_theme.currentText() == win.settings.theme
    assert win.page_settings.spn_port.value() == win.settings.api_port
    # 屏幕识别与键鼠授权默认均为关闭（opt-in 合规设计）
    assert win.page_settings.chk_vision.isChecked() is False
    assert win.page_settings.chk_input.isChecked() is False
    assert win.engine.allow_vision is False
    win.page_settings.cmb_theme.setCurrentText("dark")
    assert win.page_settings.cmb_theme.currentText() == "dark"
    win.web.close()
