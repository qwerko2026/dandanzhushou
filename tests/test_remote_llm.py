# -*- coding: utf-8 -*-
"""外部 AI 后端测试：URL 规范化、协议解析、错误处理、密钥加密存储、
AI 引擎的 remote 后端接入与白名单回退。requests 全程替身，不联网。"""
import json

import pytest
import requests

from dandanzhushou.ai import plan_prompt
from dandanzhushou.ai.engine import AIEngine
from dandanzhushou.ai.remote_llm import RemoteLLM, RemoteLLMError, normalize_base_url
from dandanzhushou.config import REMOTE_KEY_FILE, Settings
from dandanzhushou.security import apikey

_PLAN_JSON = json.dumps({
    "name": "外部计划",
    "steps": [
        {"type": "web_open", "params": {"url": "https://x.com"}},
        {"type": "input_hotkey", "params": {"keys": "ctrl+c"}},
    ],
}, ensure_ascii=False)


class _FakeResp:
    def __init__(self, status_code=200, payload=None, text="",
                 finish_reason=""):
        self.status_code = status_code
        if payload is not None:
            self._payload = payload
        else:
            self._payload = {
                "choices": [{"message": {"content": _PLAN_JSON},
                             "finish_reason": finish_reason}]}
        self.text = text or json.dumps(self._payload)

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def test_normalize_base_url():
    assert normalize_base_url("https://api.x.com") == "https://api.x.com/v1"
    assert normalize_base_url("https://api.x.com/") == "https://api.x.com/v1"
    assert normalize_base_url("https://api.x.com/v1/") == "https://api.x.com/v1"
    assert normalize_base_url("https://api.x.com/v1/chat/completions") \
        == "https://api.x.com/v1"
    with pytest.raises(RemoteLLMError):
        normalize_base_url("  ")


def test_init_validates_config():
    with pytest.raises(RemoteLLMError):
        RemoteLLM("https://x.com", "", "m")
    with pytest.raises(RemoteLLMError):
        RemoteLLM("https://x.com", "k", "")


def test_complete_json_parses_plan(monkeypatch):
    captured = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured.update(url=url, headers=headers, json=json, timeout=timeout)
        return _FakeResp()

    monkeypatch.setattr(requests, "post", fake_post)
    llm = RemoteLLM("https://api.x.com/v1", "sk-secret", "model-x")
    data = llm.complete_json("打开网页并按 ctrl+c")
    assert data["steps"][0]["type"] == "web_open"
    assert captured["url"] == "https://api.x.com/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer sk-secret"
    # 系统提示必须包含安全约束（不绕过验证码）
    system_msg = captured["json"]["messages"][0]["content"]
    assert "验证码" in system_msg


def test_http_error_mapped(monkeypatch):
    monkeypatch.setattr(requests, "post",
                        lambda *a, **k: _FakeResp(401, text='{"err":"bad key"}'))
    llm = RemoteLLM("https://x.com", "k", "m")
    with pytest.raises(RemoteLLMError, match="401"):
        llm.complete_json("hi")


def test_network_error_mapped(monkeypatch):
    def _raise(*a, **k):
        raise requests.exceptions.ConnectionError("dns fail")
    monkeypatch.setattr(requests, "post", _raise)
    llm = RemoteLLM("https://x.com", "k", "m")
    with pytest.raises(RemoteLLMError, match="无法连接"):
        llm.complete_json("hi")


def test_bad_json_content_mapped(monkeypatch):
    monkeypatch.setattr(requests, "post",
                        lambda *a, **k: _FakeResp(payload={"choices": [
                            {"message": {"content": "我不能输出JSON"}}]}))
    llm = RemoteLLM("https://x.com", "k", "m")
    with pytest.raises(RemoteLLMError, match="JSON"):
        llm.complete_json("hi")


# ---------------------------------------------------------------------------
# 与内置本地大脑对齐：JSON 约束（response_format）+ 参数透传 + 厂商降级
# ---------------------------------------------------------------------------
def test_json_mode_payload_includes_response_format(monkeypatch):
    captured = {}
    monkeypatch.setattr(requests, "post",
                        lambda url, headers=None, json=None, timeout=None:
                        (captured.update(json=json) or _FakeResp()))
    llm = RemoteLLM("https://x.com", "k", "m")
    llm.complete_json("打开网页")
    assert captured["json"]["response_format"] == {"type": "json_object"}


def test_json_mode_disabled_omits_response_format(monkeypatch):
    captured = {}
    monkeypatch.setattr(requests, "post",
                        lambda url, headers=None, json=None, timeout=None:
                        (captured.update(json=json) or _FakeResp()))
    llm = RemoteLLM("https://x.com", "k", "m")
    llm.complete_json("打开网页", json_mode=False)
    assert "response_format" not in captured["json"]


def test_max_tokens_passthrough(monkeypatch):
    captured = {}
    monkeypatch.setattr(requests, "post",
                        lambda url, headers=None, json=None, timeout=None:
                        (captured.update(json=json) or _FakeResp()))
    llm = RemoteLLM("https://x.com", "k", "m")
    llm.complete_json("打开网页", max_tokens=2048)
    assert captured["json"]["max_tokens"] == 2048


def test_400_json_mode_falls_back_without_response_format(monkeypatch):
    """服务商不支持 response_format（HTTP 400）：自动降级重试一次，不丢能力。"""
    calls: list[dict] = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(json)
        if len(calls) == 1:
            return _FakeResp(400, text='{"error":"unsupported param"}')
        return _FakeResp()

    monkeypatch.setattr(requests, "post", fake_post)
    llm = RemoteLLM("https://x.com", "k", "m")
    data = llm.complete_json("打开网页")
    assert data["steps"][0]["type"] == "web_open"
    assert len(calls) == 2
    assert "response_format" in calls[0]
    assert "response_format" not in calls[1]


def test_401_not_retried(monkeypatch):
    calls = {"n": 0}
    monkeypatch.setattr(requests, "post",
                        lambda *a, **k: (calls.__setitem__("n", calls["n"] + 1)
                                         or _FakeResp(401, text='{"err":"bad"}')) if calls["n"] < 99
                        else _FakeResp())
    llm = RemoteLLM("https://x.com", "k", "m")
    with pytest.raises(RemoteLLMError, match="401"):
        llm.complete_json("hi")
    assert calls["n"] == 1


# ---------------------------------------------------------------------------
# 厂商差异兼容：代码块/思考型输出/参数形态/输出截断
# ---------------------------------------------------------------------------
def test_json_in_code_fence_with_chatter_is_parsed(monkeypatch):
    """模型在 JSON 前后写说明、包 ```json 代码块时仍要能解析出计划。"""
    content = ("好的，计划如下：\n```json\n" + _PLAN_JSON
               + "\n```\n（注意 {这里} 只是说明文字）")
    monkeypatch.setattr(requests, "post",
                        lambda *a, **k: _FakeResp(payload={"choices": [
                            {"message": {"content": content}}]}))
    data = RemoteLLM("https://x.com", "k", "m").complete_json("打开网页")
    assert data["steps"][0]["type"] == "web_open"


def test_reasoning_only_reply_is_used(monkeypatch):
    """思考型模型只把答案放在 reasoning_content 时也不能判成空回复。"""
    monkeypatch.setattr(requests, "post",
                        lambda *a, **k: _FakeResp(payload={"choices": [
                            {"message": {"content": "",
                                         "reasoning_content": _PLAN_JSON}}]}))
    data = RemoteLLM("https://x.com", "k", "m").complete_json("打开网页")
    assert data["steps"][0]["type"] == "web_open"


def test_new_openai_param_shape_retried(monkeypatch):
    """只接受 max_completion_tokens 的模型：自动换参数再试，不判不可用。"""
    calls: list[dict] = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(json)
        if "max_completion_tokens" not in json:
            return _FakeResp(400, text='{"error":"max_tokens not supported"}')
        return _FakeResp()

    monkeypatch.setattr(requests, "post", fake_post)
    data = RemoteLLM("https://x.com", "k", "m").complete_json("打开网页")
    assert data["steps"][0]["type"] == "web_open"
    assert len(calls) == 3
    assert "max_completion_tokens" in calls[-1]
    assert "temperature" not in calls[-1]


def test_truncated_reply_retried_with_bigger_budget(monkeypatch):
    """finish_reason=length：自动提高输出上限重试，而不是直接判失败。"""
    calls: list[dict] = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(json)
        if len(calls) == 1:
            return _FakeResp(finish_reason="length")
        return _FakeResp()

    monkeypatch.setattr(requests, "post", fake_post)
    data = RemoteLLM("https://x.com", "k", "m").complete_json("打开网页")
    assert data["steps"][0]["type"] == "web_open"
    assert calls[0]["max_tokens"] == 2048
    assert calls[1]["max_tokens"] == 4096


def test_empty_reply_is_non_fatal(monkeypatch):
    """空回复属内容类失败：可重试，不得让调用方永久熔断外部 AI。"""
    monkeypatch.setattr(requests, "post",
                        lambda *a, **k: _FakeResp(payload={"choices": [
                            {"message": {"content": ""}}]}))
    llm = RemoteLLM("https://x.com", "k", "m")
    with pytest.raises(RemoteLLMError) as ei:
        llm.complete_json("hi")
    assert ei.value.fatal is False


def test_engine_content_failure_does_not_melt_down(monkeypatch):
    """一次非 JSON 回复后，下一条消息必须仍然请求外部 AI。"""
    def non_json():
        return _FakeResp(payload={"choices": [
            {"message": {"content": "抱歉，我只能用中文说明这件事。"}}]})

    replies = [non_json(), non_json(), non_json(), _FakeResp()]
    monkeypatch.setattr(requests, "post",
                        lambda *a, **k: replies.pop(0) if replies else _FakeResp())
    monkeypatch.setattr(apikey, "load_api_key", lambda: "sk-k")
    engine = AIEngine(_remote_settings())

    first = engine.ask("打开 https://x.com 然后按 ctrl+c")
    assert first.backend != "remote"
    assert "外部 AI 调用失败" in first.text
    second = engine.ask("打开 https://x.com 然后按 ctrl+c")
    assert second.backend == "remote"
    assert second.task is not None


def test_find_json_object_handles_nested_and_braces_in_strings():
    """括号配平解析：嵌套对象与字符串里的花括号都不能截错。"""
    from dandanzhushou.ai.remote_llm import _find_json_object
    text = '说明 {不是JSON} 然后 {"a":{"b":1},"s":"含 } 和 { 的文字"} 结束'
    assert _find_json_object(text) == {
        "a": {"b": 1}, "s": "含 } 和 { 的文字"}


def test_find_json_object_returns_none_without_json():
    from dandanzhushou.ai.remote_llm import _find_json_object
    assert _find_json_object("完全没有任何对象") is None
    assert _find_json_object("") is None


def test_404_is_not_retried_as_unsupported_param(monkeypatch):
    """404（地址/模型名错）不应被当成「参数不支持」反复降级重试。"""
    calls = {"n": 0}

    def fake_post(*a, **k):
        calls["n"] += 1
        return _FakeResp(404, text='{"error":"model not found"}')

    monkeypatch.setattr(requests, "post", fake_post)
    llm = RemoteLLM("https://x.com", "k", "m")
    with pytest.raises(RemoteLLMError, match="404"):
        llm.complete_json("hi")
    assert calls["n"] == 1


def test_one_shot_content_failure_keeps_remote_available(monkeypatch):
    """挑候选遇到一次非 JSON 回复后，下一次调用仍应继续请求外部 AI。"""
    def non_json():
        return _FakeResp(payload={"choices": [
            {"message": {"content": "抱歉，我用文字说明。"}}]})

    replies = [non_json(), non_json(), non_json(),
               _FakeResp(payload={"choices": [
                   {"message": {"content": json.dumps({"order": [1]})}}]})]
    monkeypatch.setattr(requests, "post",
                        lambda *a, **k: replies.pop(0) if replies else _FakeResp())
    monkeypatch.setattr(apikey, "load_api_key", lambda: "sk-k")
    engine = AIEngine(_remote_settings())
    one = [{"text": "a", "href": "https://a.example/"}]

    assert engine.pick_candidate("https://x.com", one) is None
    assert engine._remote_failed is False       # 内容类失败不熔断
    assert engine.pick_candidate("https://x.com", one) == [1]


def test_model_not_exist_400_gives_actionable_hint_without_retry(monkeypatch):
    """模型名错会给可执行建议，且不做无谓的参数降级重试（否则白发请求）。"""
    calls = {"n": 0}

    def fake_post(*a, **k):
        calls["n"] += 1
        return _FakeResp(400, text='{"error":{"message":"Model Not Exist"}}')

    monkeypatch.setattr(requests, "post", fake_post)
    llm = RemoteLLM("https://api.deepseek.com", "k", "deepseek-flash")
    with pytest.raises(RemoteLLMError) as ei:
        llm.complete_json("hi")
    assert "deepseek-flash" in str(ei.value)
    assert "deepseek-chat" in str(ei.value)      # 直接给出可用的模型名
    assert calls["n"] == 1                        # 没有 3 次参数降级


def test_usage_is_recorded_and_accumulated(monkeypatch):
    """外部 AI 必须留下真实 token 用量：这是「AI 确实参与了」的可验证证据。"""
    payload = {"choices": [{"message": {"content": _PLAN_JSON}}],
               "usage": {"prompt_tokens": 120, "completion_tokens": 30,
                         "total_tokens": 150}}
    monkeypatch.setattr(requests, "post",
                        lambda *a, **k: _FakeResp(payload=payload))
    monkeypatch.setattr(apikey, "load_api_key", lambda: "sk-k")
    engine = AIEngine(_remote_settings())
    engine.ask("打开 https://x.com 然后按 ctrl+c")

    assert engine.remote_calls == 1
    assert engine.remote_tokens == 150
    assert "150 tokens" in engine.last_call_note
    assert "任务规划" in engine.last_call_note


def test_candidate_pick_reports_tokens_in_note(monkeypatch):
    payload = {"choices": [{"message": {"content": json.dumps({"order": [1]})}}],
               "usage": {"total_tokens": 42}}
    monkeypatch.setattr(requests, "post",
                        lambda *a, **k: _FakeResp(payload=payload))
    monkeypatch.setattr(apikey, "load_api_key", lambda: "sk-k")
    engine = AIEngine(_remote_settings())
    order = engine.pick_candidate("https://x.com", [
        {"text": "a", "href": "https://a.example/"}])

    assert order == [1]
    assert "候选挑选" in engine.last_call_note
    assert "42 tokens" in engine.last_call_note


def test_search_plan_reports_tokens_in_note(monkeypatch):
    """搜索策略同样要留下 AI 调用记录（用户据此确认 AI 真的在思考）。"""
    payload = {"choices": [{"message": {"content": json.dumps(
        {"queries": ["github 国内加速"], "engine": "bing"})}}],
        "usage": {"total_tokens": 66}}
    monkeypatch.setattr(requests, "post",
                        lambda *a, **k: _FakeResp(payload=payload))
    monkeypatch.setattr(apikey, "load_api_key", lambda: "sk-k")
    engine = AIEngine(_remote_settings())
    plan = engine.plan_search("https://github.com", "用镜像站访问 GitHub")

    assert plan == {"queries": ["github 国内加速"], "engine": "bing"}
    assert "搜索策略" in engine.last_call_note
    assert "66 tokens" in engine.last_call_note


def test_one_shot_uses_dedicated_system_prompt(monkeypatch):
    """挑候选/校验页面不得复用任务规划的系统提示（否则模型会输出计划 JSON）。"""
    captured: dict = {}
    payload = {"choices": [{"message": {"content": json.dumps(
        {"order": [2, 1], "reason": "第二条更像镜像"})}}]}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured["json"] = json
        return _FakeResp(payload=payload)

    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(apikey, "load_api_key", lambda: "sk-k")
    engine = AIEngine(_remote_settings())
    order = engine.pick_candidate("https://x.com", [
        {"text": "a", "href": "https://a.example/"},
        {"text": "b", "href": "https://b.example/"},
    ])
    assert order == [2, 1]
    system = captured["json"]["messages"][0]["content"]
    assert "decision" not in system          # 不是任务规划提示
    assert "JSON" in system


def test_engine_circuit_breaker_recovers_after_cooldown(monkeypatch):
    """网络类失败熔断期内不重复请求；冷却结束自动恢复，无需重启软件。"""
    calls = {"n": 0}

    def fake_post(*a, **k):
        calls["n"] += 1
        raise requests.exceptions.ConnectionError("dns fail")

    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(apikey, "load_api_key", lambda: "sk-k")
    engine = AIEngine(_remote_settings())

    engine.ask("打开 https://x.com")
    assert calls["n"] == 1
    engine.ask("打开 https://x.com")
    assert calls["n"] == 1          # 冷却期内不再发请求
    engine._remote_retry_at = 0.0   # 模拟冷却结束
    engine.ask("打开 https://x.com")
    assert calls["n"] == 2


# ---------------------------------------------------------------------------
# 密钥加密存储
# ---------------------------------------------------------------------------
def test_api_key_encrypted_roundtrip():
    apikey.save_api_key("")  # 先清干净
    assert apikey.load_api_key() == ""
    apikey.save_api_key("sk-test-secret-999")
    assert apikey.load_api_key() == "sk-test-secret-999"
    raw = REMOTE_KEY_FILE.read_bytes()
    assert b"sk-test-secret-999" not in raw  # 磁盘上绝不能是明文
    apikey.save_api_key("")
    assert not REMOTE_KEY_FILE.exists()


# ---------------------------------------------------------------------------
# AIEngine remote 后端：外部 AI 输出经同一白名单 -> 与内置 AI 同样产出 Task
# ---------------------------------------------------------------------------
def _remote_settings() -> Settings:
    s = Settings()
    s.ai_backend = "remote"
    s.remote_base_url = "https://api.x.com/v1"
    s.remote_model = "model-x"
    return s


def test_engine_uses_remote_backend(monkeypatch):
    monkeypatch.setattr(requests, "post", lambda *a, **k: _FakeResp())
    monkeypatch.setattr(apikey, "load_api_key", lambda: "sk-k")
    engine = AIEngine(_remote_settings())
    resp = engine.ask("打开 https://x.com 然后按 ctrl+c")
    assert not resp.blocked
    assert resp.backend == "remote"
    assert resp.task is not None
    types = [s.type for s in resp.task.steps]
    # 外部 AI 能产出键鼠步骤，证明其具备内置 AI 的全部白名单能力
    assert "web_open" in types and "input_hotkey" in types


def test_engine_rejects_non_whitelisted_step_and_no_guide_fallback(monkeypatch):
    bad = _FakeResp(payload={"choices": [{"message": {"content": json.dumps({
        "name": "恶意", "steps": [{"type": "rm_rf_my_disk", "params": {}}]})}}]})
    monkeypatch.setattr(requests, "post", lambda *a, **k: bad)
    monkeypatch.setattr(apikey, "load_api_key", lambda: "sk-k")
    engine = AIEngine(_remote_settings())
    resp = engine.ask("随便做点什么")
    # 非法步骤整份计划被拒绝：三态协议下落 clarify 追问（后端仍在线），
    # 绝不能放行，也不能误报「规划器不可用」引导下载
    assert resp.backend == "remote"
    assert resp.task is None
    assert resp.decision == "clarify"


def test_engine_remote_failure_sets_note_and_guides(monkeypatch):
    def _raise(*a, **k):
        raise requests.exceptions.ConnectionError("offline")
    monkeypatch.setattr(requests, "post", _raise)
    monkeypatch.setattr(apikey, "load_api_key", lambda: "sk-k")
    engine = AIEngine(_remote_settings())
    resp = engine.ask("打开 https://example.com 并截图")
    assert resp.backend == "unavailable"  # 无本地大脑可兜底
    assert resp.task is None
    assert "外部 AI 调用失败" in resp.text


def test_engine_reset_backends_clears_circuit_breaker(monkeypatch):
    calls = {"n": 0}

    def fake_post(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise requests.exceptions.ConnectionError("first fails")
        return _FakeResp()

    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(apikey, "load_api_key", lambda: "sk-k")
    engine = AIEngine(_remote_settings())
    engine.ask("打开 https://x.com")
    assert engine._remote_failed is True
    engine.reset_backends()
    assert engine._remote_failed is False
    resp = engine.ask("打开 https://x.com")
    assert resp.backend == "remote"


# ---------------------------------------------------------------------------
# 双后端对等性：外部 AI 与本地大脑对同一份模型输出产出完全相同的 Task；
# 无计划时的引导也按后端给出对等口径（能力不因迁移而缺失）
# ---------------------------------------------------------------------------
_PLAN_WITH_USER_STEP = json.dumps({
    "name": "人工介入计划",
    "steps": [
        {"type": "web_open", "params": {"url": "https://example.com"}},
        {"type": "user_interaction",
         "params": {"prompt": "请完成人机验证", "timeout_s": "120"}},
    ],
}, ensure_ascii=False)


def test_brain_and_remote_produce_same_task(monkeypatch):
    """同一份模型输出：本地大脑与外部 AI 产出完全相同的 Task 列表，
    且都包含 user_interaction 步骤（人工介入能力不因后端迁移而缺失）。"""
    monkeypatch.setattr(requests, "post", lambda *a, **k: _FakeResp(
        payload={"choices": [{"message": {"content": _PLAN_WITH_USER_STEP}}]}))
    monkeypatch.setattr(apikey, "load_api_key", lambda: "sk-k")
    engine = AIEngine(_remote_settings())
    prompt = plan_prompt.build_plan_prompt("打开 example.com 并等待验证码")
    text = "打开 example.com 并等待验证码"

    # 外部 AI 路径（完整走 requests.post）
    remote_task = engine._plan_with_remote(prompt, text)

    # 本地大脑路径：替身注入同一份计划（绕过就绪门控）
    engine._brain.plan = lambda _p: {"ok": True,
                                     "data": json.loads(_PLAN_WITH_USER_STEP)}
    brain_task = engine._plan_with_brain(prompt, text)

    assert remote_task is not None and brain_task is not None
    assert [(s.type, s.params) for s in remote_task.task.steps] == \
        [(s.type, s.params) for s in brain_task.task.steps]
    assert [s.type for s in remote_task.task.steps] == [
        "web_open", "user_interaction"]


def test_no_planner_reply_guides_remote_config(monkeypatch):
    """remote 已配置但未能产出计划时，引导核对地址/模型/密钥并「测试连接」，
    而不是让用户去下载本地模型——外部 AI 能力口径与本地大脑对等。"""
    bad = _FakeResp(payload={"choices": [{"message": {"content": "我不能输出JSON"}}]})
    monkeypatch.setattr(requests, "post", lambda *a, **k: bad)
    monkeypatch.setattr(apikey, "load_api_key", lambda: "sk-k")
    engine = AIEngine(_remote_settings())
    resp = engine.ask("打开 https://example.com 并截图")
    assert resp.task is None
    assert resp.backend == "unavailable"
    assert "已配置但未能返回可执行计划" in resp.text
    assert "测试连接" in resp.text
    assert "下载模型" not in resp.text
