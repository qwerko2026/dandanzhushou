# -*- coding: utf-8 -*-
"""AI 对话页「自主决策」UI 回归：澄清候选链接、决策分发、永久删除二次确认。

纯函数 render_option_links / parse_answer_href 做完整往返；ChatPage 用
offscreen Qt 实例化，只验证信号与按钮状态，不真正起推理线程。
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QLabel, QMessageBox  # noqa: E402

from dandanzhushou.ai.engine import AIEngine, AIResponse  # noqa: E402
from dandanzhushou.config import Settings  # noqa: E402
from dandanzhushou.core import Step, Task  # noqa: E402
from dandanzhushou.ui import chat_page  # noqa: E402
from dandanzhushou.ui.chat_page import (  # noqa: E402
    ChatPage, parse_answer_href, render_option_links,
)

app = QApplication.instance() or QApplication([])


# --------------------------------------------------------------------------
# 纯函数：候选链接编码/解码
# --------------------------------------------------------------------------
def test_option_links_roundtrip():
    opts = ["记事本", "计算器"]
    html_text = render_option_links(opts)
    assert 'href="ddc://answer/' in html_text
    # 中文经百分号编码，展示文本在标签体内
    assert ">记事本<" in html_text and ">计算器<" in html_text
    for raw in opts:
        import re
        from urllib.parse import quote
        m = re.search(r'href="ddc://answer/([^"]+)"', html_text)
        assert m is not None
        assert parse_answer_href(f"ddc://answer/{quote(raw)}") == raw


def test_option_links_escape_html_and_cap_four():
    opts = ["a", "b", "c", "d", "e"]
    html_text = render_option_links(opts)
    assert html_text.count("<a ") == 4  # 最多 4 个候选

    evil = render_option_links(["<script>x</script>"])
    assert "<script>" not in evil
    assert "&lt;script&gt;" in evil
    from urllib.parse import quote
    href = f"ddc://answer/{quote('<script>x</script>')}"
    assert parse_answer_href(href) == "<script>x</script>"


def test_parse_answer_href_rejects_other_schemes():
    assert parse_answer_href("https://example.com/") == ""
    assert parse_answer_href("http://answer/x") == ""
    assert parse_answer_href("ddc://other/x") == ""
    assert parse_answer_href("not a url") == ""
    assert parse_answer_href("") == ""


# --------------------------------------------------------------------------
# ChatPage：三态响应分发 + 风险确认框
# --------------------------------------------------------------------------
def _page() -> ChatPage:
    return ChatPage(AIEngine(Settings(ai_enabled=True)))


def _act_response(permanent: bool = False) -> AIResponse:
    task = Task(name="删除文件", steps=[Step("file_delete", {
        "src": "D:/secret.txt",
        "permanent": "true" if permanent else "false"})])
    risks = (["永久删除（不进回收站，无法恢复）：D:/secret.txt"]
             if permanent else [])
    return AIResponse("已为你规划好任务", task=task, backend="local_llm",
                      decision="act", risk_actions=risks)


def test_clarify_response_disables_run_and_renders_options():
    page = _page()
    resp = AIResponse("你想打开哪个应用？", backend="local_llm",
                      decision="clarify", question="你想打开哪个应用？",
                      options=["记事本", "计算器"])
    page._on_answered(resp)
    assert page._last_task is None
    assert page.btn_run.isEnabled() is False
    assert page.btn_save.isEnabled() is False
    # 澄清消息落盘且气泡按 BubbleAI 渲染（QLabel 富文本内含追问与候选链接）
    last = page._messages[-1]
    assert last["role"] == "clarify" and "你想打开哪个应用" in last["text"]
    assert "记事本" in last["options"] and "计算器" in last["options"]
    labels = page.chat_scroll.findChildren(QLabel)
    dom = "".join(l.text() for l in labels)
    assert "你想打开哪个应用" in dom
    assert "记事本" in dom and "ddc://answer/" in dom
    page.ai.shutdown()


def test_act_response_enables_run_and_stores_risk():
    page = _page()
    page._on_answered(_act_response(permanent=True))
    assert page._last_task is not None
    assert page.btn_run.isEnabled() is True
    assert page._last_risk and "secret.txt" in page._last_risk[0]
    page.ai.shutdown()


def test_permanent_delete_requires_yes_confirmation(monkeypatch):
    page = _page()
    page._on_answered(_act_response(permanent=True))
    emitted: list[Task] = []
    page.run_task_requested.connect(lambda t: emitted.append(t))

    class _Box:
        Icon = QMessageBox.Icon
        StandardButton = QMessageBox.StandardButton

        def __init__(self, *a, **k):
            pass

        def setIcon(self, *a): pass
        def setWindowTitle(self, *a): pass
        def setText(self, *a): pass
        def setStandardButtons(self, *a): pass
        def setDefaultButton(self, *a): pass

        def exec(self):
            return QMessageBox.StandardButton.No

    monkeypatch.setattr(chat_page, "QMessageBox", _Box)
    page._run_last()
    assert emitted == []  # 选 No：不执行

    class _BoxYes(_Box):
        def exec(self):
            return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(chat_page, "QMessageBox", _BoxYes)
    page._run_last()
    assert len(emitted) == 1  # 选 Yes：放行
    page.ai.shutdown()


def test_recycle_delete_runs_without_dialog(monkeypatch):
    page = _page()
    page._on_answered(_act_response(permanent=False))
    emitted: list[Task] = []
    page.run_task_requested.connect(lambda t: emitted.append(t))

    def _boom(*a, **k):
        raise AssertionError("回收站删除不应弹确认框")

    monkeypatch.setattr(chat_page, "QMessageBox", _boom)
    page._run_last()
    assert len(emitted) == 1
    page.ai.shutdown()
