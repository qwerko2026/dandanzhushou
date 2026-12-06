# -*- coding: utf-8 -*-
"""执行前凭据一次性收集 + 全步骤统一解析测试。"""
from __future__ import annotations

import pytest

from dandanzhushou.core import Step, Task
from dandanzhushou.core.automation import human_input
from dandanzhushou.core.engine import TaskEngine, scan_credential_refs


def _wait_step(seconds="0"):
    return Step("wait", {"seconds": seconds})


def _run(engine, task):
    """同步执行并收集结束信号。"""
    finished = []
    engine.task_finished.connect(lambda ok, summary: finished.append((ok, summary)))
    engine.run_task(task)
    return finished[0]


class FakeBridge:
    def __init__(self, result):
        self.result = result
        self.requests_seen = []

    def ask_credentials(self, requests):
        self.requests_seen.append(requests)
        return self.result


class FakeVault:
    def __init__(self, sites=None):
        self.added = []
        self._sites = sites or {}  # site -> (username, secret)

    def list_entries(self):
        return [type("E", (), {"site": s}) for s in self._sites]

    def add(self, site, username, secret, purpose):
        self._sites[site] = (username, secret)
        self.added.append((site, username, secret, purpose))

    def resolve_reference(self, text):
        import re
        pat = re.compile(r"\$\{([^:}]+):(username|secret)\}")

        def repl(m):
            site, field = m.group(1), m.group(2)
            if site not in self._sites:
                raise KeyError(site)
            u, s = self._sites[site]
            return u if field == "username" else s

        return pat.sub(repl, text)


# ---------------------------------------------------------------------------
# 扫描
# ---------------------------------------------------------------------------
def test_scan_aggregates_sites_and_fields():
    task = Task(name="登录", steps=[
        Step("input_type", {"text": "${公司OA:secret}"}),
        Step("web_open", {"url": "https://x", "username": "${公司OA:username}"}),
        Step("input_type", {"text": "密码${邮箱系统:secret}"}),
        _wait_step(),
    ])
    assert scan_credential_refs(task) == [
        ("公司OA", ["secret", "username"]),
        ("邮箱系统", ["secret"]),
    ]


def test_scan_skips_disabled_and_before_start():
    task = Task(name="t", steps=[
        Step("input_type", {"text": "${A:secret}"}, enabled=False),
        Step("input_type", {"text": "${B:secret}"}),
        Step("input_type", {"text": "${C:secret}"}),
    ])
    assert scan_credential_refs(task) == [("B", ["secret"]), ("C", ["secret"])]
    assert scan_credential_refs(task, start_step=2) == [("C", ["secret"])]


# ---------------------------------------------------------------------------
# 执行前收集
# ---------------------------------------------------------------------------
def test_task_without_refs_runs_directly():
    ok, summary = _run(TaskEngine(), Task(name="t", steps=[_wait_step()]))
    assert ok and "成功 1 步" in summary


def test_missing_credentials_without_bridge_blocks_start():
    engine = TaskEngine(vault=None)
    task = Task(name="登录OA", steps=[
        Step("input_type", {"text": "${公司OA:secret}"}),
        _wait_step(),
    ])
    ok, summary = _run(engine, task)
    assert not ok and "开放 API" in summary and "未执行" in summary


def test_user_cancels_credentials_blocks_start():
    bridge = FakeBridge(result=None)
    engine = TaskEngine(vault=None, interaction_bridge=bridge)
    ok, summary = _run(engine, Task(name="t", steps=[
        Step("input_type", {"text": "${OA:secret}"})]))
    assert not ok and "已取消" in summary
    assert bridge.requests_seen[0][0]["site"] == "OA"


def test_session_credentials_used_by_input_step(monkeypatch):
    typed = []
    monkeypatch.setattr(human_input, "human_type_text",
                        lambda text: typed.append(text) or "已输入")
    bridge = FakeBridge(result=[{
        "site": "OA", "username": "alice", "secret": "p@ss",
        "remember": False, "purpose": "登录"}])
    engine = TaskEngine(vault=None, interaction_bridge=bridge,
                        allow_input=True)
    ok, _ = _run(engine, Task(name="t", steps=[
        Step("input_type", {"text": "${OA:secret}"})]))
    assert ok and typed == ["p@ss"]


def test_remember_saves_to_vault(monkeypatch):
    typed = []
    monkeypatch.setattr(human_input, "human_type_text",
                        lambda text: typed.append(text) or "已输入")
    vault = FakeVault()
    bridge = FakeBridge(result=[{
        "site": "OA", "username": "alice", "secret": "p@ss",
        "remember": True, "purpose": "任务登录"}])
    engine = TaskEngine(vault=vault, interaction_bridge=bridge,
                        allow_input=True)
    ok, _ = _run(engine, Task(name="t", steps=[
        Step("input_type", {"text": "${OA:username}:${OA:secret}"})]))
    assert ok and typed == ["alice:p@ss"]
    assert vault.added and vault.added[0][0] == "OA"


def test_existing_vault_site_not_prompted(monkeypatch):
    typed = []
    monkeypatch.setattr(human_input, "human_type_text",
                        lambda text: typed.append(text) or "已输入")

    class ProbingBridge(FakeBridge):
        def ask_credentials(self, requests):
            raise AssertionError("不应弹窗索要已保存站点的凭据")

    vault = FakeVault(sites={"OA": ("bob", "vault-pwd")})
    engine = TaskEngine(vault=vault, interaction_bridge=ProbingBridge(None),
                        allow_input=True)
    ok, _ = _run(engine, Task(name="t", steps=[
        Step("input_type", {"text": "${OA:secret}"})]))
    assert ok and typed == ["vault-pwd"]


def test_incomplete_credentials_block_start():
    bridge = FakeBridge(result=[{"site": "OA", "username": "",
                                 "secret": "", "remember": False}])
    engine = TaskEngine(vault=None, interaction_bridge=bridge)
    ok, summary = _run(engine, Task(name="t", steps=[
        Step("input_type", {"text": "${OA:secret}"})]))
    assert not ok and "为空" in summary


def test_session_creds_reused_without_prompting():
    """已提供的内存凭据不重复询问，且能直接解析。"""
    prompts = []

    class CountingBridge(FakeBridge):
        def ask_credentials(self, requests):
            prompts.append(requests)
            return None

    engine = TaskEngine(vault=None, interaction_bridge=CountingBridge(None))
    engine._session_creds["OA"] = ("alice", "p@ss")
    task = Task(name="续跑", steps=[Step("input_type", {"text": "${OA:secret}"})])
    engine._prepare_credentials(task)  # 不应抛错/弹窗
    step = task.steps[0]
    resolved = engine._resolve_step_refs(step)
    assert resolved.params["text"] == "p@ss"
    # 原步骤必须保留占位符（明文只允许存在于执行副本，防泄露进提示词/磁盘）
    assert step.params["text"] == "${OA:secret}"
    assert prompts == []


def test_resolve_refs_never_mutate_original_step():
    """解析结果只进副本：to_dict 快照/重规划提示词/自动保存看到的都是占位符。"""
    engine = TaskEngine(vault=None)
    engine._session_creds["OA"] = ("alice", "p@ss")
    step = Step("web_fill", {"selector": "#u",
                             "value": "${OA:username}/${OA:secret}"})
    resolved = engine._resolve_step_refs(step)
    assert resolved.params["value"] == "alice/p@ss"
    assert step.params["value"] == "${OA:username}/${OA:secret}"


def test_unresolved_ref_fails_step():
    engine = TaskEngine(vault=None)  # 无桥无库
    with pytest.raises(RuntimeError, match="缺少站点"):
        engine._resolve_step_refs(Step("input_type", {"text": "${OA:secret}"}))


# ---------------------------------------------------------------------------
# 收集对话框（控件逻辑，不弹窗交互）
# ---------------------------------------------------------------------------
from PySide6.QtWidgets import QApplication  # noqa: E402

from dandanzhushou.ui.credential_dialog import CredentialDialog, _SiteBox  # noqa: E402

_app = QApplication.instance() or QApplication([])


def test_site_box_validates_empty_fields():
    box = _SiteBox("公司OA", ["username", "secret"], "自动登录")
    assert box.collect() is None  # 未填时不完整
    box.username.setText("alice")
    assert box.collect() is None  # 仍缺口令
    box.secret.setText("p@ss")
    item = box.collect()
    assert item["site"] == "公司OA"
    assert item["username"] == "alice" and item["secret"] == "p@ss"
    assert item["remember"] is False  # 默认仅本次内存使用
    assert not box.purpose.isEnabled()
    box.remember.setChecked(True)
    assert box.collect()["remember"] is True
    assert box.purpose.isEnabled()


def test_dialog_result_items_shape():
    dlg = CredentialDialog("登录任务", [
        {"site": "OA", "fields": ["username", "secret"], "purpose": "登录"},
        {"site": "邮箱", "fields": ["secret"], "purpose": "登录"}])
    assert len(dlg._boxes) == 2
    boxes = dlg._boxes
    boxes[0].username.setText("u1")
    boxes[0].secret.setText("s1")
    boxes[1].secret.setText("s2")
    items = dlg.result_items()
    assert [i["site"] for i in items] == ["OA", "邮箱"]
    assert items[1]["username"] == ""  # 仅需口令的站点用户名为空串
