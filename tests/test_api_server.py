# -*- coding: utf-8 -*-
"""本地开放 API 服务测试：限流、版本化、任务调度、聊天。

覆盖：
- 令牌桶限流（burst 内放行、超限 429、实例间互不影响）
- v1/v2 双版本路由（健康检查）
- Bearer Token 认证（缺失/错误 401）
- 任务 CRUD 全链路
- 任务执行接入调度中心：成功、失败重试、断点续跑、协作式取消
- /chat 无大脑引导与超长消息校验

所有用例均使用 APPDATA 已重定向到临时目录（见 tests/conftest.py），
不依赖真实用户数据。
"""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from dandanzhushou.ai.engine import AIEngine
from dandanzhushou.api_server import ApiServer
from dandanzhushou.config import Settings

# 任务终态集合（调度器 JobState）
_TERMINAL = {"done", "failed", "cancelled"}


@pytest.fixture
def make_server():
    """服务器工厂：按用例独立构造 Settings/AIEngine/ApiServer，避免限流/令牌互相污染。"""
    created: list[ApiServer] = []

    def _make(rate_per_min: float = 120, burst: int = 40,
              backoff_base: float = 1.0):
        settings = Settings()
        ai = AIEngine(settings)
        server = ApiServer(settings, ai, rate_per_min=rate_per_min,
                           burst=burst, backoff_base=backoff_base)
        client = TestClient(server.app)
        created.append(server)
        return settings, server, client

    yield _make
    for server in created:
        server.stop()


def _auth(settings: Settings) -> dict:
    """带 Bearer Token 的请求头。"""
    return {"Authorization": f"Bearer {settings.api_token}"}


def _wait_terminal(server: ApiServer, client: TestClient, job_id: str,
                   headers: dict, timeout: float = 20.0):
    """轮询 /jobs/{id} 直到进入终态，返回 (JobRecord, 最终响应 JSON)。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        rec = server._find_record(job_id)
        if rec is not None and rec.state.value in _TERMINAL:
            last = client.get(f"/api/v1/jobs/{job_id}", headers=headers).json()
            return rec, last
        time.sleep(0.05)
    raise AssertionError(f"任务 {job_id} 在 {timeout}s 内未进入终态")


# ---------------------------------------------------------------------------
# 健康检查与认证
# ---------------------------------------------------------------------------
def test_health_no_auth(make_server):
    """健康检查无需认证，返回 200 且含版本号。"""
    _, _, client = make_server()
    resp = client.get("/api/v1/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["version"]


def test_v2_health(make_server):
    """v2 路由与 v1 一致，健康检查可用。"""
    _, _, client = make_server()
    resp = client.get("/api/v2/health")
    assert resp.status_code == 200
    assert resp.json()["version"]


def test_auth_missing_token_401(make_server):
    """无 Token 访问受保护接口返回 401。"""
    _, _, client = make_server()
    assert client.get("/api/v1/tasks").status_code == 401


def test_auth_bad_token_401(make_server):
    """错误 Token 返回 401。"""
    _, _, client = make_server()
    resp = client.get("/api/v1/tasks",
                      headers={"Authorization": "Bearer wrong-token"})
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# 限流
# ---------------------------------------------------------------------------
def test_rate_limit_burst_then_429(make_server):
    """burst=3：前三发通过，第四发 429；另一实例不受影响。"""
    _, _, client = make_server(rate_per_min=60, burst=3)
    for _ in range(3):
        assert client.get("/api/v1/health").status_code == 200
    blocked = client.get("/api/v1/health")
    assert blocked.status_code == 429
    body = blocked.json()
    assert body["detail"] == "请求过于频繁，请稍后再试"
    assert body["retry_after"] >= 1

    # 另一个独立实例拥有自己的令牌桶，不被前一个实例的限流污染
    _, _, other = make_server(rate_per_min=60, burst=3)
    assert other.get("/api/v1/health").status_code == 200


# ---------------------------------------------------------------------------
# 任务 CRUD
# ---------------------------------------------------------------------------
def test_task_crud_full_cycle(make_server):
    """新建 -> 详情 -> 列表 -> 删除 全链路。"""
    settings, _, client = make_server()
    h = _auth(settings)

    created = client.post("/api/v1/tasks", headers=h, json={
        "name": "测试任务", "description": "desc",
        "steps": [{"type": "wait", "params": {"seconds": "1"}}]})
    assert created.status_code == 200
    task_id = created.json()["id"]

    got = client.get(f"/api/v1/tasks/{task_id}", headers=h)
    assert got.status_code == 200
    assert got.json()["name"] == "测试任务"

    listed = client.get("/api/v1/tasks", headers=h)
    ids = [t["id"] for t in listed.json()["tasks"]]
    assert task_id in ids

    removed = client.delete(f"/api/v1/tasks/{task_id}", headers=h)
    assert removed.status_code == 200
    assert client.get(f"/api/v1/tasks/{task_id}", headers=h).status_code == 404


def test_run_credentials_required_rejected_409(make_server):
    """含 ${站点:field} 凭据引用的任务不得经开放 API 执行（409 引导走界面）。"""
    settings, _, client = make_server()
    h = _auth(settings)
    created = client.post("/api/v1/tasks", headers=h, json={
        "name": "需要登录", "steps": [
            {"type": "wait", "params": {"seconds": "0"}},
            {"type": "file_copy",
             "params": {"src": "${公司OA:secret}", "dst": "x"}}]})
    task_id = created.json()["id"]
    resp = client.post(f"/api/v1/tasks/{task_id}/run", headers=h)
    assert resp.status_code == 409
    assert "公司OA" in resp.json()["detail"]


def test_run_user_interaction_rejected_409(make_server):
    """含 user_interaction 步骤的任务必须经界面人工参与（409 引导走界面）。"""
    settings, _, client = make_server()
    h = _auth(settings)
    created = client.post("/api/v1/tasks", headers=h, json={
        "name": "含人工等待", "steps": [
            {"type": "user_interaction",
             "params": {"prompt": "请完成验证码", "timeout_s": "120"}}]})
    task_id = created.json()["id"]
    resp = client.post(f"/api/v1/tasks/{task_id}/run", headers=h)
    assert resp.status_code == 409
    assert "手动" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# 任务执行（调度中心）
# ---------------------------------------------------------------------------
def test_run_file_copy_success(make_server, tmp_path):
    """file_copy 任务执行成功：done、attempts>=1、目标文件产生、返回 task_id。"""
    settings, server, client = make_server()
    h = _auth(settings)

    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_text("1", encoding="utf-8")
    (src / "b.txt").write_text("2", encoding="utf-8")
    dst = tmp_path / "dst"

    task_id = client.post("/api/v1/tasks", headers=h, json={
        "name": "复制", "steps": [
            {"type": "file_copy",
             "params": {"src": str(src), "dst": str(dst)}}]}).json()["id"]

    started = client.post(f"/api/v1/tasks/{task_id}/run", headers=h)
    assert started.status_code == 200
    run_body = started.json()
    assert run_body["state"] == "pending"
    assert run_body["attempts"] == 0
    job_id = run_body["job_id"]

    rec, last = _wait_terminal(server, client, job_id, h)
    assert rec.state.value == "done"
    assert rec.attempts >= 1
    assert last["task_id"] == task_id
    # 目录复制：src 整个拷贝到 dst 下，两个 txt 均就位
    assert (dst / "src" / "a.txt").exists()
    assert (dst / "src" / "b.txt").exists()


def test_run_failure_retry(make_server):
    """未知步骤类型：走满 1+3 次尝试后 failed，error 含「未知步骤」。"""
    settings, server, client = make_server(backoff_base=0.05)
    h = _auth(settings)

    task_id = client.post("/api/v1/tasks", headers=h, json={
        "name": "必失败", "steps": [
            {"type": "definitely_not_a_step", "params": {}}]}).json()["id"]

    job_id = client.post(f"/api/v1/tasks/{task_id}/run",
                         headers=h).json()["job_id"]

    rec, _ = _wait_terminal(server, client, job_id, h)
    assert rec.state.value == "failed"
    assert rec.attempts == 4          # 1 次原始执行 + 3 次重试
    assert "未知步骤" in rec.error


def test_run_resume_from_failed_step(make_server, tmp_path):
    """断点续跑：前两步 file_copy 成功后第三步失败，重试从失败步继续（start_step>=2）。"""
    settings, server, client = make_server(backoff_base=0.05)
    h = _auth(settings)

    (tmp_path / "s1.txt").write_text("1", encoding="utf-8")
    (tmp_path / "s2.txt").write_text("2", encoding="utf-8")
    d1 = tmp_path / "d1"
    d2 = tmp_path / "d2"

    task_id = client.post("/api/v1/tasks", headers=h, json={
        "name": "断点续跑", "steps": [
            {"type": "file_copy",
             "params": {"src": str(tmp_path / "s1.txt"), "dst": str(d1)}},
            {"type": "file_copy",
             "params": {"src": str(tmp_path / "s2.txt"), "dst": str(d2)}},
            {"type": "definitely_not_a_step", "params": {}}]}).json()["id"]

    job_id = client.post(f"/api/v1/tasks/{task_id}/run",
                         headers=h).json()["job_id"]

    rec, last = _wait_terminal(server, client, job_id, h)
    # 前两步成功完成且不重复执行；后续始终从失败步（第 3 步，索引 2）继续
    assert rec.state.value == "failed"
    assert rec.start_step >= 2
    assert last["start_step"] >= 2
    assert (d1 / "s1.txt").exists()
    assert (d2 / "s2.txt").exists()


def test_run_cancel_wait_step(make_server):
    """协作式取消：含 10 秒 wait 步骤的任务立即取消，终态为 cancelled。"""
    settings, server, client = make_server()
    h = _auth(settings)

    task_id = client.post("/api/v1/tasks", headers=h, json={
        "name": "长等待", "steps": [
            {"type": "wait", "params": {"seconds": "10"}}]}).json()["id"]

    job_id = client.post(f"/api/v1/tasks/{task_id}/run",
                         headers=h).json()["job_id"]

    # 立即取消：若尚在排队则直接置 cancelled；若已运行则走协作式取消
    assert server._scheduler.cancel(job_id) is True

    rec, last = _wait_terminal(server, client, job_id, h)
    assert rec.state.value == "cancelled"
    assert last["state"] == "cancelled"


# ---------------------------------------------------------------------------
# 聊天
# ---------------------------------------------------------------------------
def test_chat_without_brain_returns_guide(make_server):
    """大脑未就绪时对话仍 200：返回明确引导文案而非规则伪装的计划。"""
    settings, _, client = make_server()
    h = _auth(settings)
    resp = client.post("/api/v1/chat", headers=h, json={"message": "你好"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["blocked"] is False
    assert body["task"] is None
    assert body["backend"] == "unavailable"
    assert body["reply"]


def test_chat_overlong_message_422(make_server):
    """超长消息（>2000 字）触发 422 校验错误。"""
    settings, _, client = make_server()
    h = _auth(settings)
    resp = client.post("/api/v1/chat", headers=h,
                       json={"message": "长" * 2001})
    assert resp.status_code == 422


def test_base_url_reflects_bound_address_not_later_settings_changes(make_server):
    """回归（2026-10-17 静态审计）：服务已经在跑时改了 host/port/tls 设置，
    base_url() 必须仍返回「实际绑定」的地址，而不是按当前设置算出的新地址
    ——否则状态栏会显示一个并不存在的地址。"""
    class _Alive:
        def is_alive(self) -> bool:
            return True

    settings, server, _ = make_server()
    server._bound_url = server._make_url("127.0.0.1", 19527, False)
    server._thread = _Alive()               # 伪装服务已运行（不真起 uvicorn）
    assert server.base_url() == "http://127.0.0.1:19527/api/v1"

    settings.api_host = "0.0.0.0"
    settings.api_port = 19999
    settings.api_tls = True
    # 仍是实际绑定地址，而不是新设置算出来的 https://0.0.0.0:19999/...
    assert server.base_url() == "http://127.0.0.1:19527/api/v1"

    # 停止后按新设置推算「下一次 start() 将会绑定的地址」
    server.stop()
    assert server.base_url() == "https://0.0.0.0:19999/api/v1"


# ---------------------------------------------------------------------------
# 本轮回归修复：同任务并发去重（M3）+ 退养调度器可查（M2）
# ---------------------------------------------------------------------------
def test_run_task_rejects_duplicate_concurrent_run(make_server):
    """同一任务上一次还在排队/运行中时再次提交必须 409：
    否则两个引擎实例同时消费同一份任务（断点、取消、日志互相踩踏）。"""
    settings, server, client = make_server()
    h = _auth(settings)
    created = client.post("/api/v1/tasks", headers=h, json={
        "name": "去重任务", "steps": [{"type": "wait",
                                       "params": {"seconds": "2"}}]})
    task_id = created.json()["id"]
    first = client.post(f"/api/v1/tasks/{task_id}/run", headers=h)
    assert first.status_code == 200
    job_id = first.json()["job_id"]

    dup = client.post(f"/api/v1/tasks/{task_id}/run", headers=h)
    assert dup.status_code == 409
    assert "已在执行中" in dup.json()["detail"]
    assert job_id in dup.json()["detail"]

    # 等首个任务自然完成后允许再次提交
    _wait_terminal(server, client, job_id, h, timeout=15)
    again = client.post(f"/api/v1/tasks/{task_id}/run", headers=h)
    assert again.status_code == 200
    _wait_terminal(server, client, again.json()["job_id"], h, timeout=15)


def test_stop_retires_scheduler_jobs_still_queryable(make_server):
    """stop() 后执行中的作业必须仍可查（退养旧调度器）：
    原实现直接置 None，用户提交后立刻改设置重启服务，作业状态就永远 404。"""
    settings, server, client = make_server()
    h = _auth(settings)
    created = client.post("/api/v1/tasks", headers=h, json={
        "name": "退养任务", "steps": [{"type": "wait",
                                       "params": {"seconds": "2"}}]})
    task_id = created.json()["id"]
    resp = client.post(f"/api/v1/tasks/{task_id}/run", headers=h)
    assert resp.status_code == 200
    job_id = resp.json()["job_id"]

    server.stop()   # shutdown(wait=False)：执行中的任务继续在守护线程跑
    assert server._scheduler is None

    got = client.get(f"/api/v1/jobs/{job_id}", headers=h)
    assert got.status_code == 200
    body = got.json()
    assert body["job_id"] == job_id
    assert body["task_id"] == task_id
    assert body["state"] in ("pending", "running", "done")

    # 作业全部收尾后，退养调度器被自动清出（不积累）
    _wait_terminal(server, client, job_id, h, timeout=15)
    server._prune_old_schedulers()
    assert server._old_schedulers == []