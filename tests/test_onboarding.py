# -*- coding: utf-8 -*-
"""新手引导向导 + 设置页角色/API 降级兜底的回归测试。"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from dandanzhushou.config import Settings  # noqa: E402
from dandanzhushou.security.vault import Vault  # noqa: E402
from dandanzhushou.ui import settings_page as sp_mod  # noqa: E402
from dandanzhushou.ui.first_run import OnboardingWizard, build_tour_pages  # noqa: E402
from dandanzhushou.ui.settings_page import SettingsPage  # noqa: E402

app = QApplication.instance() or QApplication([])


# --------------------------------------------------------------------------
# 引导向导
# --------------------------------------------------------------------------
def test_first_run_wizard_contains_tour_personalization_and_ready():
    w = OnboardingWizard(Settings(theme="light", ai_enabled=True),
                         first_run=True)
    titles = [w.page(pid).title() for pid in w.pageIds()]
    # 10 页功能巡游 + 个性化选择 + 就绪
    assert len(titles) == len(build_tour_pages()) + 2
    assert any("个性化" in t for t in titles)
    assert titles[-1] == "一切就绪"
    # 六个功能页都要在巡游里出现
    joined = "\n".join(titles)
    for name in ("AI 对话", "任务", "运行监控", "凭据库", "审计日志", "设置"):
        assert name in joined


def test_first_run_finish_commits_choices():
    s = Settings(theme="light", ai_enabled=True)
    w = OnboardingWizard(s, first_run=True)
    w.theme_page.rb_dark.setChecked(True)
    w.theme_page.chk_ai.setChecked(False)
    w.accept()
    assert s.onboarding_done is True
    assert s.theme == "dark" and s.ai_enabled is False


def test_review_wizard_has_no_personalization_and_does_not_save():
    s = Settings(theme="light", ai_enabled=True)
    s.onboarding_done = True
    calls = []
    s.save = lambda: calls.append(1)
    w = OnboardingWizard(s, first_run=False)
    titles = [w.page(pid).title() for pid in w.pageIds()]
    assert len(titles) == len(build_tour_pages()) + 1  # 无个性化页
    assert not any("个性化" in t for t in titles)
    w.accept()
    assert calls == []  # 重看引导绝不落盘设置
    assert s.theme == "light" and s.ai_enabled is True


# --------------------------------------------------------------------------
# 设置页：管理员开启 API 后降为标准用户保存，必须强制关闭 API
# --------------------------------------------------------------------------
class _SilentBox:
    StandardButton = QMessageBox.StandardButton

    @staticmethod
    def warning(*a, **k):
        return None

    @staticmethod
    def question(*a, **k):
        return QMessageBox.StandardButton.No

    @staticmethod
    def information(*a, **k):
        return None


def test_standard_user_save_forces_api_disabled(monkeypatch):
    monkeypatch.setattr(sp_mod, "QMessageBox", _SilentBox)
    s = Settings(role="admin", api_enabled=True)
    page = SettingsPage(s, Vault("admin"))
    assert page.chk_api.isChecked() is True
    # 在界面上把角色切到标准用户后保存
    idx = page.cmb_role.findData("standard")
    page.cmb_role.setCurrentIndex(idx)
    page.save()
    assert s.api_enabled is False
    assert page.chk_api.isChecked() is False
    assert s.role == "standard"


# --------------------------------------------------------------------------
# 设置页本轮回归修复
# --------------------------------------------------------------------------
class _RecordingBox(_SilentBox):
    warnings: list = []

    @staticmethod
    def warning(*a, **k):
        _RecordingBox.warnings.append(a[-1] if a else "")
        return None


def test_remote_save_aborts_without_api_key(monkeypatch):
    """选择外部接口但尚未保存密钥：必须中止保存——只警告不中止会让用户
    以为密钥已保存，remote 后端运行时才失败。"""
    from dandanzhushou.security import apikey as apikey_mod

    _RecordingBox.warnings = []
    monkeypatch.setattr(sp_mod, "QMessageBox", _RecordingBox)
    monkeypatch.setattr(apikey_mod, "has_api_key", lambda: False)
    s = Settings(role="admin", ai_enabled=True, ai_backend="remote")
    page = SettingsPage(s, Vault("admin"))
    idx = page.cmb_backend.findData("remote")
    page.cmb_backend.setCurrentIndex(idx)
    calls: list = []
    s.save = lambda: calls.append(1)  # type: ignore[method-assign]
    page.save()
    assert _RecordingBox.warnings and "密钥" in str(_RecordingBox.warnings[-1])
    assert calls == []  # 密钥落库前绝不写其余设置


def test_retire_thread_releases_after_finish():
    """退养线程自然结束后必须从模块引用区释放，不留下永久泄漏。"""
    from PySide6.QtCore import QThread

    th = QThread()
    worker = object()
    sp_mod._retire_thread(th, worker)
    assert (th, worker) in sp_mod._RETIRING
    th.start()
    th.quit()
    assert th.wait(2000) is True
    for _ in range(100):  # finished -> _release 需要事件循环跑一拍
        app.processEvents()
        if (th, worker) not in sp_mod._RETIRING:
            break
    assert (th, worker) not in sp_mod._RETIRING
