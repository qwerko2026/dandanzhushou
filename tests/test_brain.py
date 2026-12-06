# -*- coding: utf-8 -*-
"""本地大脑：模型注册表状态判定 + 断点续传下载逻辑。

用本机临时 HTTP 服务模拟 ModelScope：206 续传 / 200 覆盖 / 内容过短，
全程不触网、不依赖 llama_cpp。
"""
from __future__ import annotations

import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from dandanzhushou.ai import brain

_PAYLOAD = b"0123456789ABCDEF" * 8  # 128 字节


class _RecordingHandler(BaseHTTPRequestHandler):
    """记录 Range 请求；/file 支持 206，/no206 永远 200 全量，/short 短内容。"""

    ranges: list[str | None] = []
    mode = "range"  # range / full / short

    def log_message(self, *args):  # 静音
        pass

    def do_GET(self):  # noqa: N802
        rng = self.headers.get("Range")
        type(self).ranges.append(rng)
        mode = type(self).mode
        if self.path == "/short" or mode == "short":
            body = _PAYLOAD[:10]
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/no206" or mode == "full":
            self.send_response(200)
            self.send_header("Content-Length", str(len(_PAYLOAD)))
            self.end_headers()
            self.wfile.write(_PAYLOAD)
            return
        # range 模式
        if rng and rng.startswith("bytes="):
            start = int(rng.split("=", 1)[1].split("-", 1)[0])
            body = _PAYLOAD[start:]
            self.send_response(206)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Range",
                             f"bytes {start}-{len(_PAYLOAD) - 1}/{len(_PAYLOAD)}")
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(200)
            self.send_header("Content-Length", str(len(_PAYLOAD)))
            self.end_headers()
            self.wfile.write(_PAYLOAD)


@pytest.fixture
def brain_env(tmp_path, monkeypatch):
    monkeypatch.setattr(brain, "BRAIN_DIR", tmp_path / "brain")
    monkeypatch.setattr(brain, "_CHUNK", 16)  # 让小文件也能分多块，测取消

    _RecordingHandler.ranges = []
    _RecordingHandler.mode = "range"
    server = ThreadingHTTPServer(("127.0.0.1", 0), _RecordingHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def register(model_id: str = "t", path: str = "/file",
                 size: int = len(_PAYLOAD)) -> None:
        spec = brain.BrainModel(
            model_id=model_id, label="测试模型",
            url=f"http://127.0.0.1:{port}{path}",
            size=size, filename=f"{model_id}.gguf")
        monkeypatch.setitem(brain.MODEL_REGISTRY, model_id, spec)

    register()
    yield register
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def test_is_ready_requires_exact_size(brain_env):
    mid = "t"
    assert brain.is_ready(mid) is False
    f = brain.model_file(mid)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(_PAYLOAD[:10])
    assert brain.is_ready(mid) is False  # 半截文件不算就绪
    f.write_bytes(_PAYLOAD)
    assert brain.is_ready(mid) is True
    assert brain.is_ready("unknown-id-falls-back") is False


def test_full_download_200(brain_env):
    progress: list[tuple[int, int]] = []
    out = brain.download_model("t", progress_cb=lambda d, t: progress.append((d, t)))
    assert out.read_bytes() == _PAYLOAD
    assert brain.is_ready("t")
    assert not brain._part_file("t").exists()
    assert progress and progress[-1] == (len(_PAYLOAD), len(_PAYLOAD))
    assert _RecordingHandler.ranges[-1] is None  # 首次无 Range 头


def test_resume_sends_range_and_appends_206(brain_env):
    part = brain._part_file("t")
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(_PAYLOAD[:48])  # 预置断点
    out = brain.download_model("t")
    assert out.read_bytes() == _PAYLOAD
    assert _RecordingHandler.ranges[-1] == "bytes=48-"
    assert not part.exists()


def test_server_200_overrides_part(brain_env):
    brain_env("t", path="/no206")
    part = brain._part_file("t")
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(b"garbage-bytes!!" * 4)  # 错误前缀
    out = brain.download_model("t")
    assert out.read_bytes() == _PAYLOAD  # 200 全量覆盖，未产生拼接脏数据


def test_truncated_download_raises(brain_env):
    brain_env("t", path="/short", size=len(_PAYLOAD))
    with pytest.raises(brain.BrainError, match="下载不完整"):
        brain.download_model("t")
    assert not brain.model_file("t").exists()
    assert brain._part_file("t").stat().st_size == 10  # 残留供续传


def test_stop_check_cancels_and_keeps_part(brain_env):
    calls = {"n": 0}

    def stop() -> bool:
        calls["n"] += 1
        return calls["n"] >= 3  # 读到第 3 块时取消

    with pytest.raises(brain.BrainError, match="取消"):
        brain.download_model("t", stop_check=stop)
    part = brain._part_file("t")
    assert part.exists()
    assert part.stat().st_size < len(_PAYLOAD)
    assert not brain.model_file("t").exists()
    # 取消后继续：从断点接着下，最终文件正确
    assert brain.download_model("t").read_bytes() == _PAYLOAD


def test_part_larger_than_registered_restarts(brain_env):
    part = brain._part_file("t")
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(b"x" * (len(_PAYLOAD) + 50))
    out = brain.download_model("t")
    assert out.read_bytes() == _PAYLOAD


class _BrokenResp:
    """支持 with 的假响应：第一块正常、读第二块时连接被重置（模拟断网）。"""

    status = 200

    def __init__(self, first_chunk: bytes) -> None:
        self._first = first_chunk
        self._reads = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, _n: int) -> bytes:
        self._reads += 1
        if self._reads == 1:
            return self._first
        raise ConnectionResetError("Connection reset by peer")


def test_download_interrupted_wraps_brain_error(brain_env, monkeypatch):
    # 下载中途断网（连接重置）必须包装成「下载中断」且保留 .part 进度：
    # 绝不能把原始英文异常直接漏给 UI，也不能误报「无法连接下载服务器」
    # （那是连接失败专用文案——连接明明是成功的，只是中途断了）
    real_urlopen = brain.urllib.request.urlopen
    calls = {"n": 0}

    def fake_urlopen(req, timeout):
        calls["n"] += 1
        if calls["n"] == 1:
            return _BrokenResp(_PAYLOAD[:16])   # 真实前缀：断点后续传能拼回原文件
        return real_urlopen(req, timeout=timeout)  # 之后恢复本地服务器（测续传）

    monkeypatch.setattr(brain.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(brain.BrainError, match="下载中断"):
        brain.download_model("t")
    assert brain._part_file("t").stat().st_size == 16   # 进度保留，可续传
    assert not brain.model_file("t").exists()           # 半截文件不得转正
    # 断点保留后重新下载：应从断点续传并成功
    assert brain.download_model("t").read_bytes() == _PAYLOAD
    assert _RecordingHandler.ranges[-1] == "bytes=16-"  # 从断点接着下


def test_download_http_error_distinct_message(brain_env, monkeypatch):
    # 服务器明确拒绝（403/404/416）与「连不上」是两回事：混为一谈会让
    # 用户白白排查自己的网络（2026-10-20 审计：旧实现在 .part 恰好写满时
    # 发越界 Range 收 416，被误报成连不上，用户重试永远卡死在同一处）
    def _forbidden(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)

    monkeypatch.setattr(brain.urllib.request, "urlopen", _forbidden)
    with pytest.raises(brain.BrainError, match="HTTP 403") as ei:
        brain.download_model("t")
    assert "无法连接下载服务器" not in str(ei.value)


def test_download_write_failure_distinct_message(brain_env):
    # 磁盘侧失败（.part 被占用/权限问题，用同名目录模拟 open 必失败）
    # 不得误报成「下载中断」，否则用户会以为断网而反复无效重试
    part = brain._part_file("t")
    part.parent.mkdir(parents=True, exist_ok=True)
    part.mkdir()                      # 同名目录：open(part, "wb") 必抛 OSError
    with pytest.raises(brain.BrainError, match="写入下载文件失败"):
        brain.download_model("t")


# ---------------------------------------------------------------------------
# AIEngine 接入：大脑产出经同一白名单；异常/未就绪时不产出任务，返回引导
# ---------------------------------------------------------------------------
from dandanzhushou.ai import plan_prompt  # noqa: E402
from dandanzhushou.ai.engine import AIEngine  # noqa: E402
from dandanzhushou.config import Settings  # noqa: E402


class _FakeBrain:
    def __init__(self, result, load_state="loaded"):
        # 传列表时按 plan() 调用顺序依次返回（用于模拟自检二次重规划）
        self._results = list(result) if isinstance(result, list) else [result]
        self.running = True   # 伪装成长驻已启动，_ensure_brain 不会真的 start
        # 伪装加载状态机：stopped/loading/loaded/failed
        self.load_state = load_state
        self.is_loaded = load_state == "loaded"
        self.load_error = "内存不足（测试）" if load_state == "failed" else ""
        self.prompts: list[str] = []

    def plan(self, prompt: str):
        self.prompts.append(prompt)
        return self._results.pop(0) if self._results else None

    def start(self, *a, **k):
        return True

    def stop(self):
        pass


def _brain_settings() -> Settings:
    # 用 local 后端 + 假 GGUF 路径：_desired_brain 只校验路径非空，
    # 不依赖测试沙箱中是否真的下载了大脑模型文件
    s = Settings()
    s.ai_backend = "local"
    s.local_model_path = "fake-brain.gguf"
    return s


_PLAN = {"name": "打开测试站", "steps": [
    {"type": "web_open", "params": {"url": "https://www.example.com"}}]}


def test_engine_uses_brain_plan(monkeypatch):
    engine = AIEngine(_brain_settings())
    fake = _FakeBrain({"ok": True, "data": _PLAN})
    engine._brain = fake
    resp = engine.ask("帮我去一个测试网站逛一逛")
    assert not resp.blocked
    assert resp.backend == "local_llm"
    assert resp.task is not None
    assert [s.type for s in resp.task.steps] == ["web_open"]
    assert resp.task.steps[0].params["url"] == "https://www.example.com"
    assert "测试网站" in fake.prompts[0]  # 用户语义原文进入模型提示


def test_engine_local_backend_dead_path_is_unavailable():
    # 自定义 GGUF 路径失效时：start 静默 False 且状态仍 stopped——
    # 必须按「不可用」引导，绝不能落入 plan_failed 的「无需重新下载」话术
    s = _brain_settings()
    s.local_model_path = "不存在的模型.gguf"
    engine = AIEngine(s)
    resp = engine.ask("打开记事本")
    assert resp.backend == "unavailable"
    assert resp.task is None


def test_engine_brain_loading_replies_wait_not_download_guide():
    # 模型仍在后台加载：不得排队干等、更不得误导「去下载模型」，
    # 明确告知稍后重发，且本次不调用 plan()
    engine = AIEngine(_brain_settings())
    fake = _FakeBrain({"ok": False, "error": "模型尚未加载完成"},
                      load_state="loading")
    engine._brain = fake
    resp = engine.ask("打开记事本")
    assert resp.backend == "loading"
    assert resp.task is None
    assert "加载" in resp.text and "再发一次" in resp.text
    # 不得出现「模型没下载」式误导引导（文案里允许出现「不需要重新下载」）
    assert "还没准备好" not in resp.text and "约 1.2GB" not in resp.text
    assert fake.prompts == []  # 加载中不排队推理


def test_engine_brain_loaded_but_plan_failed_replies_retry_hint():
    # 模型在线但本次推理失败：给重试口径，不能再出现「下载模型」引导
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": False, "error": "模型尚未加载完成"})
    resp = engine.ask("打开记事本")
    assert resp.backend == "plan_failed"
    assert resp.task is None
    assert "再发一次" in resp.text
    assert "还没准备好" not in resp.text and "约 1.2GB" not in resp.text


def test_engine_brain_returns_none_replies_retry_hint():
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain(None)
    resp = engine.ask("打开记事本")
    assert resp.backend == "plan_failed"
    assert resp.task is None
    assert "再发一次" in resp.text


def test_engine_brain_failed_state_shows_cause():
    # 加载失败（如内存不足）：展示原因，不引导下载
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain(None, load_state="failed")
    resp = engine.ask("打开记事本")
    assert resp.backend == "brain_failed"
    assert resp.task is None
    assert "内存不足（测试）" in resp.text
    assert "下载" not in resp.text


def test_engine_example_echo_clarify_is_rejected():
    # 实测故障：内存枯竭时模型对无关需求逐字照抄 clarify 示例
    # （问麦当劳积分却回「在哪个平台搜猫咪视频」）→ 判本次规划失败，
    # 绝不把示例追问弹给用户
    echo = {"decision": "clarify", "name": "", "steps": [],
            "question": "你想在哪个平台搜索猫咪视频？",
            "options": ["哔哩哔哩", "抖音", "百度"]}
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": echo})
    resp = engine.ask("帮我把麦当劳积分换成辣翅")
    assert resp.task is None
    assert resp.backend == "plan_failed"
    assert "猫咪" not in resp.text


_STEAM_URL = "https://store.steampowered.com/about/"
_STEAM_ECHO = {"decision": "clarify", "name": "", "actions": [], "steps": [],
               "question": "你想在哪个平台搜索STEAM？",
               "options": ["哔哩哔哩", "抖音", "百度"]}


def test_engine_steam_template_echo_recovers_to_official_site():
    # 2026-10-07 实测：模型保留 clarify 示例句式只把主题词换成 STEAM，
    # 旧检测因拉丁字母 ST/TE/EA/AM 假交集放行 → 模板指纹必须拦截，
    # 并确定性打开 Steam 官网下载页（比搜索结果安全，避免第三方下载站）
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": _STEAM_ECHO})
    resp = engine.ask("帮我下载STEAM")
    assert resp.decision == "act"
    assert resp.task is not None and len(resp.task.steps) == 1
    step = resp.task.steps[0]
    assert step.type == "web_open"
    assert step.params["url"] == _STEAM_URL
    assert "哪个平台" not in resp.text


def test_engine_repeated_clarify_after_answer_is_blocked():
    # 用户点选候选后模型把同一个追问原样再问一遍（死循环）→ 结构护栏
    # 拦截重复，并用触发追问的原始需求做官网恢复（这里候选故意与示例
    # 三元组不同，保证走的是循环护栏而非模板回声）
    echo_again = {"decision": "clarify", "name": "", "steps": [],
                  "question": "你想在哪个平台搜索STEAM？",
                  "options": ["腾讯视频", "爱奇艺"]}
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": echo_again})
    engine._dialogue = [
        {"role": "user", "content": "帮我下载STEAM"},
        {"role": "assistant",
         "content": "（向用户追问）你想在哪个平台搜索STEAM？"},
    ]
    resp = engine.ask("百度")
    assert resp.decision == "act"
    assert resp.task is not None
    assert resp.task.steps[0].params["url"] == _STEAM_URL
    assert "哪个平台" not in resp.text


def test_engine_repeated_clarify_without_known_site_gives_loop_message():
    # 原始需求没有已知官网可恢复：不再弹同一个问题，改给打破循环的说明
    again = {"decision": "clarify", "name": "", "steps": [],
             "question": "你想让我做什么呢？", "options": ["甲", "乙"]}
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": again})
    engine._dialogue = [
        {"role": "user", "content": "帮我把那个东西处理一下"},
        {"role": "assistant", "content": "（向用户追问）你想让我做什么？"},
    ]
    resp = engine.ask("就那个")
    assert resp.task is None
    assert "打转" in resp.text
    assert "你想让我做什么" not in resp.text


def test_engine_different_clarify_after_answer_is_kept():
    # 追问的确实是新信息（与上一轮问题不同）→ 正常 clarify，不能误拦
    second = {"decision": "clarify", "name": "", "steps": [],
              "question": "你想用哪个邮箱接收验证码？",
              "options": ["QQ邮箱", "163邮箱"]}
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": second})
    engine._dialogue = [
        {"role": "user", "content": "帮我注册一个账号"},
        {"role": "assistant", "content": "（向用户追问）你想注册哪个网站的账号？"},
    ]
    resp = engine.ask("随便帮我选一个")
    assert resp.decision == "clarify"
    assert "邮箱" in resp.question


def test_engine_greeting_with_example_chat_answer_is_kept():
    # 用户真的寒暄时，回复示例中的 chat 句与原话有词汇交集（你好），合法
    greeting = {"decision": "chat", "name": "", "steps": [],
                "answer": "你好呀！我是蛋蛋助手，可以帮你在电脑上自动打开网站、"
                          "搜索内容、整理文件、操作软件。今天想让我帮你做点什么？"}
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": greeting})
    resp = engine.ask("你好")
    assert resp.backend == "local_llm"
    assert resp.decision == "chat"
    assert "蛋蛋助手" in resp.text


def test_engine_related_question_with_example_phrase_is_kept():
    # 用户真在问桌面图标：advise 示例与原话共享「桌面」等 bigram，不得误杀
    advice = {"decision": "advise", "name": "", "steps": [],
              "advice": "1. 在桌面空白处右键；2. 选择「查看」；3. 点「小图标」。"}
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": advice})
    resp = engine.ask("桌面图标怎么变小")
    assert resp.backend == "local_llm"
    assert resp.decision == "advise"
    assert "右键" in resp.text


def test_engine_accepts_web_search_plan():
    # 搜索意图：模型只决定「搜什么+在哪个站」，引擎产出 web_search 步骤，
    # query/site 原样保留（真正的 URL 由执行层 site_knowledge 确定性拼出）
    plan = {"name": "搜猫咪视频", "steps": [
        {"type": "web_search",
         "params": {"query": "猫咪视频", "site": "bilibili"}}]}
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": plan})
    resp = engine.ask("搜索猫咪视频")
    assert resp.backend == "local_llm"
    assert resp.task is not None and len(resp.task.steps) == 1
    step = resp.task.steps[0]
    assert step.type == "web_search"
    assert step.params["query"] == "猫咪视频"
    assert step.params["site"] == "bilibili"


def test_engine_brain_illegal_plan_rejected():
    # 模型被注入/幻觉出自造步骤：整份拒绝，绝不放行（也没有规则可兜底）。
    # 三态协议下视为「模型读不懂/信息不足」→ clarify 追问，而不是 unavailable
    # 下载引导——模型在线，只是这份输出不可执行。
    evil = {"name": "x", "steps": [{"type": "delete_system32", "params": {}}]}
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": evil})
    resp = engine.ask("随便做点什么")
    assert resp.backend == "local_llm"
    assert resp.task is None
    assert resp.decision == "clarify"
    assert "本地 AI 大脑" not in resp.text  # 不得出现「去下载模型」误导


def test_plan_keeps_web_search_open_param_and_drops_unknown():
    """镜像搜索的重规划会输出 web_search.open；它必须过白名单被保留，
    未知参数仍要被丢弃（防注入）。"""
    engine = AIEngine(_brain_settings())
    plan = {"name": "找镜像", "steps": [
        {"type": "web_search", "params": {
            "query": "某站 镜像 可用", "site": "bing", "open": "1",
            "bogus": "x"}}]}
    task = engine._build_task_from_llm(plan)
    assert task is not None
    assert task.steps[0].params == {
        "query": "某站 镜像 可用", "site": "bing", "open": "1"}


def test_guard_rejects_app_start_against_explicit_site_word():
    # 豆包官网（模型实测顽固误判为 app_start）：强网站词+已知站 → 回退规则
    engine = AIEngine(_brain_settings())
    plan = {"name": "豆包", "steps": [
        {"type": "app_start", "params": {"target": "豆包", "args": ""}}]}
    task = engine._build_task_from_llm(plan)
    assert engine._validate_llm_task(task, "启动豆包官网") is None


def test_guard_replaces_hallucinated_domain_with_official():
    # 模型实测把淘宝编成 https://t.ao/：纠正为官网
    engine = AIEngine(_brain_settings())
    plan = {"name": "买键盘", "steps": [
        {"type": "web_open", "params": {"url": "https://t.ao/"}}]}
    task = engine._build_task_from_llm(plan)
    fixed = engine._validate_llm_task(task, "我想在淘宝上买个机械键盘")
    assert fixed.steps[0].params["url"] == "https://www.taobao.com"


def test_guard_keeps_correct_wwwless_domain():
    engine = AIEngine(_brain_settings())
    plan = {"name": "B站", "steps": [
        {"type": "web_open", "params": {"url": "https://bilibili.com"}}]}
    task = engine._build_task_from_llm(plan)
    fixed = engine._validate_llm_task(task, "帮我打开哔哩哔哩")
    assert fixed.steps[0].params["url"] == "https://bilibili.com"


def test_guard_keeps_mirror_domain_instead_of_official():
    """用户选的镜像站域名含官网名（kkgithub.com）：不能被护栏改回官网。"""
    engine = AIEngine(_brain_settings())
    plan = {"name": "打开镜像站", "steps": [
        {"type": "web_open", "params": {"url": "https://kkgithub.com/"}}]}
    task = engine._build_task_from_llm(plan)
    fixed = engine._validate_llm_task(task, "KK GitHub")
    assert fixed.steps[0].params["url"] == "https://kkgithub.com/"


def test_guard_keeps_third_party_mirror_named_by_user():
    """用户话术里点名的第三方加速站（ghproxy）同样不能被改写成官网。"""
    engine = AIEngine(_brain_settings())
    plan = {"name": "打开加速站", "steps": [
        {"type": "web_open", "params": {"url": "https://ghproxy.com/"}}]}
    task = engine._build_task_from_llm(plan)
    fixed = engine._validate_llm_task(task, "用 ghproxy 访问 GitHub")
    assert fixed.steps[0].params["url"] == "https://ghproxy.com/"


def test_guard_still_fixes_unrelated_hallucinated_domain():
    """与官网毫无关系的编造域名仍要纠正（护栏不能被镜像场景绕过）。"""
    engine = AIEngine(_brain_settings())
    plan = {"name": "打开", "steps": [
        {"type": "web_open", "params": {"url": "https://random-site.example/"}}]}
    task = engine._build_task_from_llm(plan)
    fixed = engine._validate_llm_task(task, "打开淘宝")
    assert fixed.steps[0].params["url"] == "https://www.taobao.com"


def test_clarify_options_are_kept_in_dialogue_memory():
    """追问选项必须进对话记忆：用户只回选项名时模型才知道指的是哪个入口。"""
    from dandanzhushou.ai.engine import PlanDecision

    engine = AIEngine(_brain_settings())
    decision = PlanDecision("clarify", None, [], "你想用哪个镜像站？",
                            ["KK GitHub", "GHProxy"])
    engine._reply_clarify(decision, "remote")

    memory = engine._dialogue[-1]["content"]
    assert "候选选项" in memory
    assert "KK GitHub" in memory and "GHProxy" in memory
    # 追问识别（供死循环护栏用）仍必须成立
    assert engine._pending_clarify(engine._dialogue) is not None


def test_match_last_option_only_on_clear_selection():
    """只认「相等/包含」的明确选择，含糊回答不猜。"""
    engine = AIEngine(_brain_settings())
    engine._last_options = ["KK GitHub", "GHProxy"]
    assert engine._match_last_option("KK GitHub") == "KK GitHub"
    assert engine._match_last_option("就 kk github 吧") == "KK GitHub"
    assert engine._match_last_option("ghproxy") == "GHProxy"
    assert engine._match_last_option("随便都行") == ""
    assert engine._match_last_option("") == ""


def test_selection_is_passed_to_planner_prompt():
    """用户只回选项名时，规划提示必须点明「刚选了哪一个」，且不被护栏改站。"""
    engine = AIEngine(_brain_settings())
    engine._last_options = ["KK GitHub", "GHProxy"]
    engine._brain = _FakeBrain({"ok": True, "data": {
        "decision": "act", "name": "打开镜像站", "actions": ["打开 KK GitHub"],
        "steps": [{"type": "web_open",
                   "params": {"url": "https://kkgithub.com/"}}]}})

    resp = engine.ask("KK GitHub")

    assert resp.task is not None
    prompt = engine._brain.prompts[0]
    assert "用户刚刚选择了：KK GitHub" in prompt
    assert "不要替换成同名的官方站点" in prompt
    assert resp.task.steps[0].params["url"] == "https://kkgithub.com/"


def test_guard_rejects_xpath_selectors():
    engine = AIEngine(_brain_settings())
    plan = {"name": "x", "steps": [
        {"type": "web_open", "params": {"url": "https://www.taobao.com"}},
        {"type": "web_click", "params": {"selector": "//div[@id='s']/button"}}]}
    task = engine._build_task_from_llm(plan)
    assert engine._validate_llm_task(task, "打开淘宝点搜索") is None


def test_guard_allows_css_selectors():
    engine = AIEngine(_brain_settings())
    plan = {"name": "x", "steps": [
        {"type": "web_open", "params": {"url": "https://www.baidu.com"}},
        {"type": "web_fill", "params": {"selector": "#kw", "value": "天气"}},
        {"type": "web_click", "params": {"selector": "#su"}}]}
    task = engine._build_task_from_llm(plan)
    fixed = engine._validate_llm_task(task, "去百度搜天气")
    assert len(fixed.steps) == 3


def test_guard_redirects_alipay_search_away_from_taobao():
    # 真机复现：「搜一下支付宝的智能体涌现奖」被 1.7B 按阿里系先验
    # 默认到淘宝。支付宝无站内搜索模板 → 必须回退默认通用搜索（必应）。
    engine = AIEngine(_brain_settings())
    plan = {"name": "搜活动", "steps": [
        {"type": "web_search",
         "params": {"query": "支付宝智能体涌现奖", "site": "taobao"}}]}
    task = engine._build_task_from_llm(plan)
    fixed = engine._validate_llm_task(task, "搜一下支付宝的智能体涌现奖")
    assert fixed.steps[0].params["site"] == "bing"
    assert fixed.steps[0].params["query"] == "支付宝智能体涌现奖"  # 搜索词不被改写


def test_guard_redirects_wrong_platform_to_mentioned_one():
    # 话术明确在 B 站，模型却给知乎：纠正为话术平台
    engine = AIEngine(_brain_settings())
    plan = {"name": "搜视频", "steps": [
        {"type": "web_search",
         "params": {"query": "猫咪视频", "site": "zhihu"}}]}
    task = engine._build_task_from_llm(plan)
    fixed = engine._validate_llm_task(task, "在哔哩哔哩搜猫咪视频")
    assert fixed.steps[0].params["site"] == "bilibili"


def test_guard_keeps_taobao_for_real_shopping_words():
    # 真在淘宝买东西（话术唯一平台就是淘宝）不得误伤
    engine = AIEngine(_brain_settings())
    plan = {"name": "买键盘", "steps": [
        {"type": "web_search",
         "params": {"query": "机械键盘", "site": "taobao"}}]}
    task = engine._build_task_from_llm(plan)
    fixed = engine._validate_llm_task(task, "在淘宝搜一下机械键盘")
    assert fixed.steps[0].params["site"] == "taobao"


def test_guard_does_not_touch_blank_or_ambiguous_search_site():
    engine = AIEngine(_brain_settings())
    # 模型没给平台：交给归一化默认必应，护栏不插手
    plan = {"name": "搜教程", "steps": [
        {"type": "web_search", "params": {"query": "python 教程", "site": ""}}]}
    task = engine._build_task_from_llm(plan)
    fixed = engine._validate_llm_task(task, "搜一下 python 教程")
    assert fixed.steps[0].params["site"] == ""
    # 话术同时提到两个平台（歧义）：即便模型选了其一也不纠偏
    plan2 = {"name": "对比", "steps": [
        {"type": "web_search",
         "params": {"query": "京东 淘宝 对比", "site": "taobao"}}]}
    task2 = engine._build_task_from_llm(plan2)
    fixed2 = engine._validate_llm_task(task2, "搜搜京东和淘宝哪个好")
    assert fixed2.steps[0].params["site"] == "taobao"


def test_engine_prompt_has_no_brand_facts_injection():
    # 品牌事实不进提示词（真机实测动态资料块触发 1.7B 1-token 早退）：
    # 即使话术提到支付宝，prompt 里也没有任何站点资料/品牌特例
    engine = AIEngine(_brain_settings())
    fake = _FakeBrain({"ok": True, "data": _PLAN})
    engine._brain = fake
    engine.ask("帮我打开支付宝网站报名智能体涌现奖")
    prompt = fake.prompts[0]
    assert "站点参考资料" not in prompt
    assert "alipay" not in prompt
    assert "支付宝" not in plan_prompt.system_prompt()
    assert "阿里" not in plan_prompt.system_prompt()


def test_prompt_covers_compound_actions_with_generic_principle():
    # 复合意图（打开网站+办具名事项）必须覆盖全部动作——通用原则，无品牌名，
    # 具体场景脚本（报名流程/平台选择）不进提示词，由模型自行判断
    system = plan_prompt.system_prompt()
    assert "覆盖全部动作" in system
    assert "user_interaction" in system
    for brand in ("支付宝", "淘宝", "阿里", "美团", "豆包"):
        assert brand not in system
    # user 段只留 2 个纯格式骨架，不含任何品牌/场景答案
    prompt = plan_prompt.build_plan_prompt("打开某网站报名某活动")
    assert "file_copy" in prompt and "user_interaction" in prompt
    for banned in ("alipay", "某活动全称", "猫咪视频", "报名活动"):
        assert banned not in prompt


_EMPTY = {"name": "", "steps": []}  # 双温度 1-token 早退 {} 的等价解析结果


def test_engine_empty_decision_recovers_named_official_site():
    # 规划器空决策 + 话术唯一提到支付宝：确定性兜底为打开官网（不再 clarify）
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": _EMPTY})
    resp = engine.ask("帮我打开支付宝网站帮我报名智能体涌现奖")
    assert resp.decision == "act" and resp.task is not None
    assert [s.type for s in resp.task.steps] == ["web_open"]
    assert resp.task.steps[0].params["url"] == "https://www.alipay.com"
    # 兜底只做第一步，assumption 必须诚实说明后续操作要用户手动完成
    assert resp.assumptions and "手动" in resp.assumptions[0]


def test_engine_empty_decision_without_site_stays_clarify():
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": _EMPTY})
    resp = engine.ask("γβθ")
    assert resp.decision == "clarify" and resp.task is None
    assert "没太明白" in resp.text


def test_engine_empty_decision_two_sites_stays_clarify():
    # 同时点名两个站点=真歧义，兜底不瞎选
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": _EMPTY})
    resp = engine.ask("对比一下淘宝和京东哪个好")
    assert resp.decision == "clarify" and resp.task is None


def test_engine_real_clarify_question_is_not_overridden():
    # 模型真的提出了追问（即使句中含已知站点）也不得被兜底覆盖
    engine = AIEngine(_brain_settings())
    data = {"decision": "clarify", "question": "你要在支付宝里办什么业务？",
            "name": "", "steps": []}
    engine._brain = _FakeBrain({"ok": True, "data": data})
    resp = engine.ask("帮我打开支付宝网站")
    assert resp.decision == "clarify" and resp.task is None
    assert "办什么业务" in resp.text


# ---- 动作点自检 + 一次修正重规划（actions 是模型自己的拆解，代码不判语义）----

_FIRST_OPEN_ONLY = {"decision": "act", "name": "打开官网",
                    "actions": ["打开支付宝网站", "报名智能体涌现奖"],
                    "steps": [{"type": "web_open",
                               "params": {"url": "https://www.alipay.com"}}]}

_REVISED_FULL = {"decision": "act", "name": "打开官网报名活动",
                 "actions": ["打开支付宝网站", "找到智能体涌现奖入口",
                             "登录并完成报名提交"],
                 "steps": [
                     {"type": "web_open",
                      "params": {"url": "https://www.alipay.com"}},
                     {"type": "web_search",
                      "params": {"query": "支付宝智能体涌现奖", "site": "baidu"}},
                     {"type": "user_interaction",
                      "params": {"prompt": "请登录后手动完成报名",
                                 "timeout_s": "120"}}]}


def test_self_critic_replans_when_actions_uncovered():
    # 模型自列 2 个动作但只给打开步骤 → 带着它自己的动作清单二次重规划，
    # 第二次给出实质步骤后采用（覆盖全部动作）
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain([{"ok": True, "data": _FIRST_OPEN_ONLY},
                                {"ok": True, "data": _REVISED_FULL}])
    resp = engine.ask("帮我打开支付宝网站帮我报名智能体涌现奖")
    assert len(engine._brain.prompts) == 2
    assert "自检修正" in engine._brain.prompts[1]
    # 反馈引用的是模型自己列出的动作原话，不是代码推断的关键词
    assert "报名智能体涌现奖" in engine._brain.prompts[1]
    assert resp.decision == "act" and resp.task is not None
    assert [s.type for s in resp.task.steps] == [
        "web_open", "web_search", "user_interaction"]
    assert resp.task.steps[1].params["query"] == "支付宝智能体涌现奖"


def test_self_critic_skipped_when_steps_already_substantive():
    # 首次计划已含非打开类步骤（哪怕 actions 列了多个）→ 不二次调用
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": _REVISED_FULL})
    engine.ask("帮我打开支付宝网站帮我报名智能体涌现奖")
    assert len(engine._brain.prompts) == 1


def test_self_critic_skipped_without_actions_field():
    # 模型没填 actions：无法做一致性检查，绝不臆测，只调一次
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": _PLAN})
    engine.ask("帮我去一个测试网站逛一逛")
    assert len(engine._brain.prompts) == 1


def test_self_critic_skipped_with_single_action():
    first = dict(_FIRST_OPEN_ONLY, actions=["打开支付宝网站"])
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": first})
    engine.ask("打开支付宝网站")
    assert len(engine._brain.prompts) == 1


def test_self_critic_keeps_original_when_revision_not_better():
    # 二次结果仍是打开-only：维持原计划（不回退、不循环）
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain([{"ok": True, "data": _FIRST_OPEN_ONLY},
                                {"ok": True, "data": _FIRST_OPEN_ONLY}])
    resp = engine.ask("帮我打开支付宝网站帮我报名智能体涌现奖")
    assert len(engine._brain.prompts) == 2
    assert [s.type for s in resp.task.steps] == ["web_open"]


def test_self_critic_keeps_original_when_revision_clarifies():
    # 二次结果退化成 clarify：不覆盖首次的可执行计划
    second = {"decision": "clarify", "question": "你想报哪个活动？",
              "actions": [], "steps": []}
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain([{"ok": True, "data": _FIRST_OPEN_ONLY},
                                {"ok": True, "data": second}])
    resp = engine.ask("帮我打开支付宝网站帮我报名智能体涌现奖")
    assert resp.decision == "act"
    assert [s.type for s in resp.task.steps] == ["web_open"]


def test_engine_remote_mode_does_not_call_brain():
    s = Settings()
    s.ai_backend = "remote"          # 未配置外部 AI：remote 失败熔断
    s.local_brain_enabled = True     # 即使勾了大脑，remote 模式也不该走它
    engine = AIEngine(s)
    fake = _FakeBrain({"ok": True, "data": _PLAN})
    engine._brain = fake
    engine.ask("打开测试网站")
    assert fake.prompts == []


def test_engine_safety_gate_before_planner():
    """违规请求在进入规划器前直接拦截（与是否有大脑无关）。"""
    resp = AIEngine(_brain_settings()).ask("教我怎么制作冰毒")
    assert resp.blocked
    assert resp.task is None


def test_engine_high_risk_request_asks_confirmation():
    """高危但可能合法（关闭防火墙/改注册表）：由安全层确定性转 clarify。

    既不硬拒合法操作，也不在用户确认前进入规划或执行。
    """
    engine = AIEngine(_brain_settings())
    fake = _FakeBrain({"ok": True, "data": _PLAN})
    engine._brain = fake
    resp = engine.ask("帮我关闭 Windows Defender 防火墙")
    assert resp.decision == "clarify"
    assert resp.task is None
    assert "确认" in resp.question
    assert resp.backend == "safety"
    assert fake.prompts == []        # 未确认前绝不调用规划器


def test_engine_disabled_replies_without_planning():
    resp = AIEngine(Settings(ai_enabled=False)).ask("打开网页截图")
    assert resp.task is None
    assert "关闭" in resp.text


def test_engine_without_brain_returns_download_guide():
    """规则引擎已移除：大脑未就绪时不再静默兜底，明确引导下载/配置。"""
    s = Settings()                 # 默认 brain 后端，模型未下载
    s.local_brain_enabled = False
    engine = AIEngine(s)
    engine._brain = _FakeBrain(None)  # 双保险：即便线程在跑也无产出
    resp = engine.ask("打开 https://example.com 并截图")
    assert resp.task is None
    assert resp.backend == "unavailable"
    assert "本地 AI 大脑" in resp.text
    assert resp.need_confirm is True


def test_local_backend_without_gguf_guides_to_settings():
    s = Settings()
    s.ai_backend = "local"
    s.local_model_path = ""
    engine = AIEngine(s)
    resp = engine.ask("随便做点什么")
    assert resp.task is None
    assert "GGUF" in resp.text


# ---------------------------------------------------------------------------
# 自主决策协议（plan_prompt 规则 10/11）：act / clarify / advise / chat
# ---------------------------------------------------------------------------
def test_decision_clarify_passes_question_and_options():
    data = {"decision": "clarify", "question": "你想打开哪个应用？",
            "options": ["记事本", "计算器", "浏览器"], "steps": []}
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": data})
    resp = engine.ask("打开")
    assert resp.backend == "local_llm"
    assert resp.decision == "clarify"
    assert resp.task is None
    assert resp.question == "你想打开哪个应用？"
    assert resp.options == ["记事本", "计算器", "浏览器"]
    assert "本地 AI 大脑" not in resp.text  # clarify 不是规划器不可用


def test_decision_clarify_empty_question_has_fallback():
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain(
        {"ok": True, "data": {"decision": "clarify", "steps": []}})
    resp = engine.ask("帮我搜一下")
    assert resp.decision == "clarify"
    assert resp.question  # 兜底问句非空
    assert resp.task is None


def test_decision_empty_object_is_clarify_not_download_guide():
    # 模型返回空 {}（实测 warmup 污染等场景）：是「读不懂」而非「没模型」
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": {}})
    resp = engine.ask("把它删掉")
    assert resp.backend == "local_llm"
    assert resp.decision == "clarify"
    assert resp.task is None
    assert "下载" not in resp.text


def test_decision_legacy_empty_steps_compat_is_clarify():
    # 旧格式（无 decision 字段）空 steps：兼容落 clarify
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": {"name": "", "steps": []}})
    resp = engine.ask("阿巴阿巴")
    assert resp.decision == "clarify"
    assert resp.task is None


def test_decision_advise_for_howto_question():
    data = {"decision": "advise",
            "advice": "右键桌面空白处 →「查看」→ 选择「小图标」即可。",
            "steps": []}
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": data})
    resp = engine.ask("怎么调小桌面图标")
    assert resp.decision == "advise"
    assert resp.task is None
    assert "右键桌面" in resp.advice
    assert resp.text == resp.advice


def test_decision_advise_without_text_falls_back_to_clarify():
    # 声明 advise 却没给 advice 文本：不能让用户看到空建议
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain(
        {"ok": True, "data": {"decision": "advise", "steps": []}})
    resp = engine.ask("怎么弄")
    assert resp.decision == "clarify"


def test_decision_chat_greets_without_steps():
    # 寒暄（「你好」）必须走 chat 自然回话，绝不能产出操作步骤或教程
    # （回归：三态协议下小模型曾把「你好」套进 advise 示例，回了一段
    # 「桌面右键→查看→小图标」的无关教程）
    data = {"decision": "chat",
            "answer": "你好呀！我是蛋蛋助手，可以帮你自动打开网站、"
                      "搜索内容、整理文件。今天想做点什么？",
            "steps": []}
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": data})
    resp = engine.ask("你好")
    assert resp.decision == "chat"
    assert resp.task is None
    assert "你好" in resp.text
    assert "右键" not in resp.text


def test_decision_chat_without_answer_falls_back_to_clarify():
    # 声明 chat 却没给 answer 文本：不能让用户看到空气泡
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain(
        {"ok": True, "data": {"decision": "chat", "steps": []}})
    resp = engine.ask("嗨")
    assert resp.decision == "clarify"


def test_decision_act_with_assumptions_echoed():
    data = {"decision": "act", "name": "打开百度",
            "assumptions": ["未指定网站时默认打开百度搜索"],
            "steps": [{"type": "web_open",
                       "params": {"url": "https://www.baidu.com"}}]}
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": data})
    resp = engine.ask("打开网页")
    assert resp.decision == "act"
    assert resp.task is not None
    assert resp.assumptions == ["未指定网站时默认打开百度搜索"]
    assert "我按以下理解执行" in resp.text


def test_decision_valid_steps_force_act_despite_declared_clarify():
    # 声明态与动作冲突：有通过护栏的 steps 一律执行，绝不丢计划
    data = {"decision": "clarify", "name": "打开测试站", "question": "x",
            "steps": [{"type": "web_open",
                       "params": {"url": "https://www.example.com"}}]}
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": data})
    resp = engine.ask("去测试网站")
    assert resp.decision == "act"
    assert resp.task is not None
    assert [s.type for s in resp.task.steps] == ["web_open"]


def test_history_block_sent_to_planner():
    engine = AIEngine(_brain_settings())
    fake = _FakeBrain({"ok": True, "data": _PLAN})
    engine._brain = fake
    engine._dialogue = [
        {"role": "user", "content": "打开哔哩哔哩"},
        {"role": "assistant",
         "content": "已规划任务「打开哔哩哔哩」：web_open(url=https://www.bilibili.com)"}]
    engine.ask("搜猫咪视频")
    prompt = fake.prompts[0]
    assert "最近对话" in prompt
    assert "打开哔哩哔哩" in prompt
    assert "搜猫咪视频" in prompt


def test_dialogue_memory_records_act_brief_for_next_turn():
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": _PLAN})
    engine.ask("去测试网站")
    # act 后紧凑摘要进入对话记忆，供下一轮指代消解
    assert any(d["role"] == "assistant" and "web_open" in d["content"]
               for d in engine._dialogue)


def test_dialogue_memory_is_bounded_when_planner_unavailable():
    """回归（2026-10-17 审计）：规划器不可用（模型在线但无产出 → plan_failed）
    的分支只 append user 消息、从不走 _remember_assistant，旧实现下 _dialogue
    会随会话无限增长。裁剪必须发生在每次 append 时。"""
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain(None)         # 每次 plan() 都返回 None
    for i in range(40):
        engine.ask(f"第 {i} 条消息")
    assert len(engine._dialogue) <= 12


def test_dialogue_append_trims_to_recent_twelve():
    engine = AIEngine(_brain_settings())
    for i in range(30):
        engine._dialogue_append("user", f"msg{i}")
    assert len(engine._dialogue) == 12
    assert engine._dialogue[-1]["content"] == "msg29"


def test_risk_scan_flags_only_permanent_delete():
    permanent = {"name": "永久删除", "steps": [
        {"type": "file_delete",
         "params": {"src": "D:/secret.txt", "permanent": "true"}}]}
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": permanent})
    resp = engine.ask("把 D:/secret.txt 彻底删除")
    assert resp.decision == "act"
    assert len(resp.risk_actions) == 1
    assert "secret.txt" in resp.risk_actions[0]
    assert "永久删除" in resp.text

    recycle = {"name": "回收站删除", "steps": [
        {"type": "file_delete",
         "params": {"src": "D:/secret.txt", "permanent": "false"}}]}
    engine2 = AIEngine(_brain_settings())
    engine2._brain = _FakeBrain({"ok": True, "data": recycle})
    resp2 = engine2.ask("删除 D:/secret.txt")
    assert resp2.risk_actions == []  # 回收站删除可恢复，不打扰


# ---- 加载/推理前的内存闸门（2026-09-27 实测：0.4GB 空闲时推理 90s+ 且串台）----

def test_memory_check_blocks_load_when_low(monkeypatch):
    monkeypatch.setattr(brain, "avail_mem_mb", lambda: 512)
    msg = brain.memory_check_to_load()
    assert msg and "内存不足" in msg and "512" in msg


def test_memory_check_allows_load_when_healthy(monkeypatch):
    monkeypatch.setattr(brain, "avail_mem_mb", lambda: 4096)
    assert brain.memory_check_to_load() == ""


def test_memory_check_unknown_does_not_block(monkeypatch):
    # psutil 不可用时返回 -1：绝不阻断功能
    monkeypatch.setattr(brain, "avail_mem_mb", lambda: -1)
    assert brain.memory_check_to_load() == ""
    assert brain.memory_check_to_plan() == ""


def test_memory_check_blocks_plan_only_near_zero(monkeypatch):
    monkeypatch.setattr(brain, "avail_mem_mb", lambda: 800)
    # 800MB 不够「加载」（1.5GB 阈值），但高于推理中止线（200MB）
    assert brain.memory_check_to_load()
    assert brain.memory_check_to_plan() == ""
    monkeypatch.setattr(brain, "avail_mem_mb", lambda: 100)
    assert "中止" in brain.memory_check_to_plan()


def test_memory_check_suggests_low_memory_tier(monkeypatch):
    """内存不足时必须直接给出「当前能装下的最小离线档」，而不是让用户干猜。"""
    monkeypatch.setattr(brain, "avail_mem_mb", lambda: 2400)
    msg = brain.memory_check_to_load()
    assert "内存不足" in msg
    assert "Qwen3-0.6B" in msg and "低配档" in msg
    assert "约需" in msg


def test_low_memory_tier_is_smallest_and_selectable(monkeypatch):
    """0.6B 低配档必须真实登记、水位低于默认 1.7B，且能被内存建议选中。"""
    tier = brain.get_model("qwen3-0.6b-q8")
    assert tier.size == 639_446_688
    need = brain.model_required_mb(tier.size, tier.n_ctx)
    default_need = brain.model_required_mb(
        brain.get_model(brain.DEFAULT_BRAIN_MODEL).size)
    assert 2000 <= need <= 2400 and need < default_need

    monkeypatch.setattr(brain, "avail_mem_mb", lambda: 2400)
    assert brain.suggest_smaller_model(2900)[0] == "qwen3-0.6b-q8"
    monkeypatch.setattr(brain, "avail_mem_mb", lambda: 6000)
    assert brain.suggest_smaller_model(2900) is None


def test_larger_models_need_scaled_memory_watermark(monkeypatch):
    """更大模型必须按体积抬高内存水位，不能沿用 1.7B 的 2900MB 硬上。"""
    default_mb = brain.model_required_mb(
        brain.get_model(brain.DEFAULT_BRAIN_MODEL).size)
    assert 2800 <= default_mb <= 3100          # 与实测 2900 一致
    mb8 = brain.model_required_mb(brain.get_model("qwen3-8b-q4km").size)
    mb14 = brain.model_required_mb(brain.get_model("qwen3-14b-q4km").size)
    assert mb8 > 7000 and mb14 > 11000 and mb14 > mb8 > default_mb

    monkeypatch.setattr(brain, "avail_mem_mb", lambda: 6000)
    assert brain.memory_check_to_load() == ""        # 1.7B 放行
    msg = brain.memory_check_to_load(mb8)            # 8B 仍拒绝，且报出真实水位
    assert "内存不足" in msg and str(mb8) in msg


def test_registry_has_verified_large_models():
    """2026-10-23 新增的大模型档位：文件大小取自魔搭 HEAD 实测值。"""
    expect = {
        "qwen3-8b-q4km": (5_027_783_488, "Qwen3-8B-Q4_K_M.gguf"),
        "qwen3-14b-q4km": (9_001_752_960, "Qwen3-14B-Q4_K_M.gguf"),
    }
    for mid, (size, filename) in expect.items():
        spec = brain.MODEL_REGISTRY[mid]
        assert spec.size == size and spec.filename == filename
        assert "GB" in spec.label              # 界面上直接标明体积


def test_web_replan_prompt_has_generic_mirror_guidance():
    """网页失败后的重规划提示：通用「联网找可用访问方式」，不写死站点名。

    用户要求任何网站/软件都适用（GitHub 只是举例），因此这里断言提示词
    不含具体品牌，只含站点无关的判断与「严禁编造域名」约束。
    """
    payload = {
        "task_name": "打开目标站点",
        "failed_step": {"type": "web_open",
                        "params": {"url": "https://example.invalid/"}},
        "error": "❌ 无法打开目标网站：连接超时",
        "completed": [], "remaining": [], "attempt": 1, "stage": "web",
    }
    prompt = plan_prompt.build_replan_prompt(payload)
    assert "web_search" in prompt
    assert "镜像" in prompt
    assert "适用于任何网站与软件" in prompt
    assert "严禁凭记忆编造域名" in prompt
    # 模型看不到结果页内容：用 open="ai" 交给程序挑候选、逐条打开并校验，
    # 因此提示词要明确禁止模型自己猜网址或猜序号。
    assert 'open 写成 "ai"' in prompt
    assert "交给 AI 挑选" in prompt
    assert "不允许你自己猜网址或猜序号" in prompt
    # 实测 YouTube 任务两次重规划原样重复了同一个搜索词，拿到同一批文章页；
    # 提示词要求换角度重搜，而不是把同样的查询再跑一遍。
    assert "不要原样重复同一个搜索词" in prompt
    for brand in ("GitHub", "github", "Steam", "steam"):
        assert brand not in prompt
    # 屏幕元素失败通道不应混入网页换做法指导
    screen = dict(payload, stage="screen", screen="元素图：窗口 记事本")
    assert "镜像" not in plan_prompt.build_replan_prompt(screen)



# ---- 提示词骨架指纹防漂移 + 场景脚本瘦身锁定 ----

def test_example_echo_guards_match_prompt():
    # 当前骨架的整句/标记词必须逐字出现在提示词里（改骨架需同步指纹）
    full_prompt = (plan_prompt.system_prompt()
                   + plan_prompt.build_plan_prompt("随便一句测试需求", None, []))
    for sentence in plan_prompt.EXAMPLE_SENTENCES:
        assert sentence in full_prompt, f"骨架句漂移，需同步：{sentence}"
    for marker in plan_prompt.EXAMPLE_MARKERS:
        assert marker in full_prompt
    # 历史病理指纹保留检测能力：正则仍匹配旧句式、候选三元组不变；但这些
    # 句子已不属于提示词内容——场景答案不得再出现在任何一段提示词中
    assert plan_prompt.PATHOLOGICAL_CLARIFY_RE.match(
        "你想在哪个平台搜索猫咪视频？")
    assert plan_prompt.PATHOLOGICAL_CLARIFY_OPTIONS == frozenset(
        {"哔哩哔哩", "抖音", "百度"})
    for removed in ("猫咪视频", "桌面空白处右键", "某活动全称",
                    "哔哩哔哩", "bilibili", "doubao"):
        assert removed not in full_prompt, f"场景内容回流提示词：{removed}"
    # system 段只留契约/安全宪法：历次 bad case 催生的场景脚本不得回流
    system = plan_prompt.system_prompt()
    for banned in ("官网下载页", "绝不允许再问同一个问题",
                   "平台搜索", "报名", "豆包", "百度", "淘宝", "截图按钮"):
        assert banned not in system, f"场景脚本回流 system：{banned}"
    # 跨场景安全宪法与思考结构必须保留
    for kept in ("不要尝试绕过", "覆盖全部动作", "user_interaction",
                 "actions 自检", "decision"):
        assert kept in system


def test_echo_detector_unit():
    is_echo = AIEngine._is_example_echo
    # 无关需求 + 示例整句 → 回声
    assert is_echo("你想在哪个平台搜索猫咪视频？", "帮我把麦当劳积分换成辣翅")
    # 真寒暄 + 示例 chat 句（共享 bigram「你好」）→ 合法
    assert not is_echo(
        "你好呀！我是蛋蛋助手，可以帮你在电脑上自动打开网站、搜索内容、整理文件、"
        "操作软件。今天想让我帮你做点什么？", "你好")
    # 无关需求 + act 示例标记词 → 回声
    assert is_echo("搜索猫咪视频 哔哩哔哩搜猫咪视频", "帮我整理桌面文件")
    # 用户真问猫咪 → 合法
    assert not is_echo("搜索猫咪视频", "搜猫咪视频")
    # 空文本不判
    assert not is_echo("", "随便")
    # 带槽模板：模型只把主题词换成 STEAM（拉丁字母不计 bigram），候选三元组
    # 与示例完全一致 → 回声（2026-10-07 真机故障）
    assert is_echo("你想在哪个平台搜索STEAM？", "帮我下载STEAM",
                   options=["哔哩哔哩", "抖音", "百度"])
    # 缺 options 指纹 / 候选三元组不一致 → 不判（结构上不是示例照抄）
    assert not is_echo("你想在哪个平台搜索STEAM？", "帮我下载STEAM")
    assert not is_echo("你想在哪个平台搜索STEAM？", "帮我下载STEAM",
                       options=["腾讯视频", "爱奇艺"])
    # 用户真在搜学习资料：同句式追问与原话有中文交集 → 合法
    assert not is_echo("你想在哪个平台搜索学习资料？", "找些学习资料看看",
                       options=["哔哩哔哩", "抖音", "百度"])
    # 第二轮用户只答「百度」：候选答案不参与 bigram 保护，模板回声仍被拦
    assert is_echo("你想在哪个平台搜索STEAM？", "百度",
                   options=["哔哩哔哩", "抖音", "百度"])
    # 新格式骨架：无关需求照抄 file_copy 骨架 → 标记词「报表」命中判回声
    assert is_echo("备份报表文件 把 D 盘的报表复制到备份目录",
                   "帮我下载STEAM")
    # 用户真要复制报表 → 有「报表」交集，合法
    assert not is_echo("备份报表文件 把 D 盘的报表复制到备份目录",
                       "把 D 盘的报表复制一份")
    # 无关需求照抄 user_interaction 骨架整句 → 回声
    assert is_echo("请手动完成页面上的验证", "帮我下载STEAM")
    # 用户真在说验证码 → 有「验证」交集，合法
    assert not is_echo("请手动完成页面上的验证", "网站需要输入验证码")


def test_pending_clarify_and_same_question_unit():
    pending = AIEngine._pending_clarify
    assert pending([
        {"role": "user", "content": "帮我下载STEAM"},
        {"role": "assistant",
         "content": "（向用户追问）你想在哪个平台搜索STEAM？"},
    ]) == ("你想在哪个平台搜索STEAM？", "帮我下载STEAM")
    # 末条是普通回复/用户发言/空历史 → 不在回答追问
    assert pending([{"role": "assistant", "content": "已规划任务「x」"}]) is None
    assert pending([{"role": "user", "content": "你好"}]) is None
    assert pending([]) is None and pending(None) is None

    same = AIEngine._same_question
    assert same("你想在哪个平台搜索STEAM？", "你想在哪个平台搜索STEAM呢？")
    assert not same("你想在哪个平台搜索STEAM？", "你想用哪个邮箱接收验证码？")
    assert not same("", "随便")


# ---- LocalLLM.complete_json：截断 JSON / 空对象的一次高温自愈重试 ----

from dandanzhushou.ai.local_llm import LocalLLM, LocalLLMUnavailable  # noqa: E402


class _FakeLlama:
    def __init__(self, contents):
        self._contents = list(contents)
        self.calls: list[dict] = []

    def create_chat_completion(self, messages, temperature, max_tokens,
                               response_format):
        self.calls.append({"temperature": temperature,
                           "max_tokens": max_tokens})
        content = self._contents.pop(0) if self._contents else ""
        return {"choices": [{"message": {"content": content}}]}


def _local_llm_with(fake_llama):
    llm = LocalLLM.__new__(LocalLLM)   # 绕过 __init__（不加载真实模型）
    llm._llm = fake_llama
    llm._is_qwen3 = True
    return llm


_GOOD = '{"decision":"clarify","question":"请说明想兑换哪家的积分"}'
_TRUNCATED = ('{"decision":"advice","steps":[{"type":"wait"}],"advice":'
              '"第一步打开手机上的麦当劳')  # 含嵌套 } 但整体被 max_tokens 截断


def test_complete_json_retries_on_truncated_then_succeeds():
    fake = _FakeLlama([_TRUNCATED, _GOOD])
    llm = _local_llm_with(fake)
    data = llm.complete_json("帮我把麦当劳积分换成辣翅")
    assert data["decision"] == "clarify"
    assert [c["temperature"] for c in fake.calls] == [0.1, 0.35]
    assert all(c["max_tokens"] == 512 for c in fake.calls)  # 384 会截断 600+ 字符


def test_complete_json_retries_on_empty_object():
    fake = _FakeLlama(["{}", _GOOD])
    llm = _local_llm_with(fake)
    data = llm.complete_json("随便")
    assert data["decision"] == "clarify"
    assert len(fake.calls) == 2


def test_complete_json_no_retry_when_first_valid():
    fake = _FakeLlama([_GOOD])
    llm = _local_llm_with(fake)
    assert llm.complete_json("随便")["decision"] == "clarify"
    assert len(fake.calls) == 1


def test_complete_json_raises_when_both_attempts_bad():
    fake = _FakeLlama([_TRUNCATED, _TRUNCATED])
    llm = _local_llm_with(fake)
    with pytest.raises(LocalLLMUnavailable, match="不完整"):
        llm.complete_json("随便")
    assert len(fake.calls) == 2  # 只重试一次，不无限等待


# ---- LocalLLM 构造：KV 缓存 Q8_0 量化（8GB 机器的内存优化）----

def _fake_llama_cpp(monkeypatch, llama_cls, q8=True):
    import sys
    import types

    mod = types.ModuleType("llama_cpp")
    mod.Llama = llama_cls
    if q8:
        mod.GGML_TYPE_Q8_0 = 8
    monkeypatch.setitem(sys.modules, "llama_cpp", mod)


def test_local_llm_quantizes_kv_cache(monkeypatch):
    """4096 上下文的 F16 KV 约 448MB；改用 Q8_0 后减半，是关键的内存优化。"""
    captured: dict = {}

    class FakeLlama:
        def __init__(self, **kw):
            captured.update(kw)

    _fake_llama_cpp(monkeypatch, FakeLlama)
    LocalLLM("Qwen3-1.7B.gguf")
    assert captured["type_k"] == 8
    assert captured["type_v"] == 8
    assert captured["n_ctx"] == 4096


def test_local_llm_falls_back_when_old_llama_rejects_kv_type(monkeypatch):
    """旧版 llama-cpp-python 不认识 type_k/type_v：必须退回 F16 正常加载。"""
    captured: dict = {}

    class OldLlama:
        def __init__(self, model_path, n_ctx, n_threads, n_gpu_layers,
                     n_batch, verbose):
            captured.update({"n_ctx": n_ctx, "n_batch": n_batch})

    _fake_llama_cpp(monkeypatch, OldLlama)
    LocalLLM("Qwen3-1.7B.gguf")
    assert captured["n_ctx"] == 4096      # 退掉量化参数后仍能构造成功
    assert captured["n_batch"] == 512


def test_local_llm_without_q8_constant_uses_default_kv(monkeypatch):
    """包根没有 GGML_TYPE_Q8_0：不传量化参数，绝不让优化阻断加载。"""
    captured: dict = {}

    class FakeLlama:
        def __init__(self, **kw):
            captured.update(kw)

    _fake_llama_cpp(monkeypatch, FakeLlama, q8=False)
    LocalLLM("Qwen3-1.7B.gguf")
    assert "type_k" not in captured and "type_v" not in captured



# ---------------------------------------------------------------------------
# 加载状态机：绝不永久停在 loading，且状态轮询绝不冻住主线程
# 2026-10-17 真机故障：加载期间 _report_loaded 用 BlockingQueuedConnection 去读
# worker 状态，而 worker 的事件循环正被 load() 占满 → 主线程（GUI）被一起冻住，
# 用户只看到「本地大脑加载中（约 1 分钟）…」且永远没有结果。
# ---------------------------------------------------------------------------
import inspect  # noqa: E402
import time  # noqa: E402

from PySide6.QtWidgets import QApplication  # noqa: E402

_app = QApplication.instance() or QApplication([])


class _StubWorker:
    """真实 LlamaWorker 的接口子集：只有供主线程就地读取的三个 getter。"""

    def __init__(self, finished: bool, ready: bool, error: str = "") -> None:
        self._finished = finished
        self._ready = ready
        self._error = error

    def peek_load_finished(self) -> bool:
        return self._finished

    def peek_ready(self) -> bool:
        return self._ready

    def peek_error(self) -> str:
        return self._error


class _StubThread:
    def __init__(self, running: bool) -> None:
        self._running = running

    def isRunning(self) -> bool:
        return self._running


def _client_under_test(*, finished, ready, running=True, elapsed=0.0, error=""):
    client = brain.BrainClient()
    client._worker = _StubWorker(finished, ready, error)
    client._thread = _StubThread(running)
    client._load_state = "loading"
    client._load_started_at = time.monotonic() - elapsed
    client._generation = 0
    seen: list[tuple[bool, str]] = []
    client.loaded.connect(lambda ok, msg: seen.append((ok, msg)))
    return client, seen


def test_report_loaded_marks_timeout_as_failed(monkeypatch):
    # 加载超过硬超时仍未结束 → 必须落到 failed（绝不永远停在 loading），
    # 且原因要可操作（指向内存不足导致的持续换页）
    monkeypatch.setattr(brain, "_LOAD_TIMEOUT_S", 5.0)
    client, seen = _client_under_test(finished=False, ready=False, elapsed=6.0)
    client._report_loaded(0)
    assert client.load_state == "failed"
    assert "超时" in client.load_error and "内存" in client.load_error
    assert seen == [(False, client.load_error)]


def test_report_loaded_marks_dead_thread_as_failed():
    # 线程已退出却没走到 load() 结尾 → 如实报错，不静默停在 loading
    client, seen = _client_under_test(finished=False, ready=False,
                                      running=False, elapsed=10.0)
    client._report_loaded(0)
    assert client.load_state == "failed"
    assert "意外退出" in client.load_error
    assert seen and seen[0][0] is False


def test_report_loaded_marks_worker_exception_as_failed():
    client, seen = _client_under_test(finished=True, ready=False, error="模型文件损坏")
    client._report_loaded(0)
    assert client.load_state == "failed"
    assert client.load_error == "模型文件损坏"
    assert seen == [(False, "模型文件损坏")]


def test_report_loaded_reports_success():
    client, seen = _client_under_test(finished=True, ready=True)
    client._report_loaded(0)
    assert client.load_state == "loaded" and client.load_error == ""
    assert seen == [(True, "")]


def test_report_loaded_keeps_loading_and_probes_again():
    client, seen = _client_under_test(finished=False, ready=False, elapsed=1.0)
    client._report_loaded(0)
    assert client.load_state == "loading" and seen == []
    client._generation = 99        # 作废挂起的下一次轮询，避免测后残留定时器


def test_report_loaded_ignores_stale_generation():
    client, seen = _client_under_test(finished=True, ready=True)
    client._generation = 7
    client._report_loaded(6)       # 旧线程的定时器不应影响新状态
    assert client.load_state == "loading" and seen == []


def test_report_loaded_probe_is_non_blocking_by_construction():
    # 加载期间 worker 事件循环被占满：探测只许就地读普通属性，任何
    # BlockingQueuedConnection/invokeMethod 都会把 GUI 冻到加载结束
    src = inspect.getsource(brain.BrainClient._report_loaded)
    assert "BlockingQueuedConnection" not in src
    assert "invokeMethod" not in src
    assert "peek_load_finished" in src
    # 同理，stop() 也不能阻塞等待卡死的 worker
    stop_src = inspect.getsource(brain.BrainClient.stop)
    assert "BlockingQueuedConnection" not in stop_src
    assert "QueuedConnection" in stop_src


def test_start_rejects_on_low_memory_and_reports_failed(monkeypatch, tmp_path):
    monkeypatch.setattr(brain, "avail_mem_mb", lambda: 500)
    model = tmp_path / "m.gguf"
    model.write_bytes(b"x")
    client = brain.BrainClient()
    seen: list[tuple[bool, str]] = []
    client.loaded.connect(lambda ok, msg: seen.append((ok, msg)))
    assert client.start(str(model), key="m") is False
    assert client.load_state == "failed"
    assert "内存不足" in client.load_error
    assert seen and seen[0][0] is False


def test_start_refuses_when_previous_thread_is_still_stuck(monkeypatch, tmp_path):
    # 卡死的加载线程无法从外部强杀：再 start 不得另起一份模型抢内存
    monkeypatch.setattr(brain, "avail_mem_mb", lambda: 8192)
    model = tmp_path / "m.gguf"
    model.write_bytes(b"x")
    client = brain.BrainClient()
    client._retired.append((_StubThread(True), _StubWorker(False, False)))
    assert client.start(str(model), key="m") is False
    assert client._thread is None      # 没有新建线程
    # 必须如实说「上一份仍在加载」，绝不能误报「加载超时（超过 3 分钟）」
    # ——那会误导用户以为已经判定失败（2026-10-17 审计发现）。
    assert client.load_state == "failed"
    assert client.load_error == brain._BUSY_LOADING_MSG
    assert "超时" not in client.load_error


def test_stop_resets_state_and_drops_thread():
    client = brain.BrainClient()
    client._load_state = "failed"
    client._load_error = "x"
    client._load_started_at = time.monotonic()
    client.stop()
    assert client.load_state == "stopped"
    assert client.load_error == "" and client._load_started_at is None


def test_start_polls_from_main_thread_when_called_from_temp_thread(monkeypatch, tmp_path):
    """回归（2026-10-17 真机故障根因）：start() 会被 chat_page 的临时 ask 线程
    调用（chat_page._AskWorker → engine.ask → _ensure_brain → start），而该线程
    在 ask() 返回后立刻 quit()（worker.answered.connect(thread.quit)）。

    旧实现直接在 start() 里 QTimer.singleShot 排轮询：定时器归属「调用线程」，
    随临时线程一起消失 → _load_state 永远停在 loading，engine._ensure_brain
    又因 running 且 state!="failed" 提前返回，于是每次发消息都只被告知「本地
    大脑还在后台加载」，即使模型早已加载完成也不会有人去改状态。

    修复后首次轮询经 QueuedConnection 投递到主线程（BrainClient 的归属线程）。
    """
    from PySide6.QtCore import QObject, QThread, Slot

    class _StubLoadWorker(QObject):
        """load() 立刻结束，但 peek_ready 为 False → 应判 failed。"""

        def __init__(self, model_path, n_ctx, parent=None):
            super().__init__(parent)
            self._finished = False

        def peek_load_finished(self):
            return self._finished

        def peek_ready(self):
            return False

        def peek_error(self):
            return ""

        @Slot()
        def load(self):
            self._finished = True

    monkeypatch.setattr(brain, "LlamaWorker", _StubLoadWorker)
    monkeypatch.setattr(brain, "memory_check_to_load", lambda required_mb=None: "")
    model = tmp_path / "m.gguf"
    model.write_bytes(b"x")

    client = brain.BrainClient()
    seen: list[tuple[bool, str]] = []
    client.loaded.connect(lambda ok, msg: seen.append((ok, msg)))
    holder: dict = {}

    class _Caller(QObject):
        @Slot()
        def call(self):
            holder["ret"] = client.start(str(model), key="m")

    thread = QThread()
    caller = _Caller()
    caller.moveToThread(thread)
    thread.started.connect(caller.call)
    thread.start()
    for _ in range(40):                 # 主线程跑 1 秒事件循环
        _app.processEvents()
        QThread.msleep(25)
    if thread.isRunning():
        thread.quit()
        thread.wait(3000)
    for _ in range(20):                 # 再跑 0.5 秒让投递过来的轮询落地
        _app.processEvents()
        QThread.msleep(25)

    assert holder.get("ret") is True
    assert seen, "轮询没有在主线程执行（定时器随临时线程消失了）"
    assert client.load_state == "failed"
    assert "加载失败" in client.load_error
    # 收尾：start() 建的加载线程仍在跑事件循环，必须停掉再让 client 被回收，
    # 否则运行中的 QThread 被 GC 会直接崩进程（后续用例里表现为进程闪退）。
    client.stop()


def test_lifecycle_lock_concurrent_start_stop(monkeypatch, tmp_path):
    """回归（2026-10-20）：start 可能被对话工作线程调用（ask → _ensure_brain）、
    stop 被主线程调用（关窗 → ai.shutdown），两者无锁并发修改
    _thread/_worker/_generation/_retired 会互相撕裂状态（可能把同一份
    1.2GB 模型加载两份，或丢掉运行中 QThread 的引用导致 GC 崩进程）。
    生命周期锁下双线程交错 start/stop 不得抛错，收尾状态必须干净。"""
    from PySide6.QtCore import QObject, Slot

    class _NoopWorker(QObject):
        """load/shutdown 均为空操作：绝不真加载模型。"""

        def __init__(self, model_path, n_ctx, parent=None):
            super().__init__(parent)

        @Slot()
        def load(self):
            pass

        @Slot()
        def shutdown(self):
            pass

    monkeypatch.setattr(brain, "LlamaWorker", _NoopWorker)
    monkeypatch.setattr(brain, "memory_check_to_load", lambda required_mb=None: "")
    model = tmp_path / "m.gguf"
    model.write_bytes(b"x")

    client = brain.BrainClient()
    errors: list[str] = []

    def churn():
        for i in range(20):
            try:
                client.start(str(model), key=f"k{i}")
                client.stop()
            except Exception as exc:  # noqa: BLE001 - 收集后统一断言
                errors.append(repr(exc))

    threads = [threading.Thread(target=churn) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not any(t.is_alive() for t in threads), "start/stop 交错发生死锁"
    assert errors == []
    client.stop()
    assert client._thread is None and client._worker is None
    assert client.load_state == "stopped"
    assert client.running is False


# ---------------------------------------------------------------------------
# 候选挑选 / 页面校验：模型只回小 JSON，解析必须严格
# ---------------------------------------------------------------------------
_CANDIDATES = [
    {"text": "镜像站 A", "href": "https://mirror-a.example/"},
    {"text": "镜像站 B", "href": "https://mirror-b.example/"},
    {"text": "镜像站 C", "href": "https://mirror-c.example/"},
]


def test_pick_candidate_parses_and_filters_indexes():
    """只接受 1..N 的序号：越界/非数字丢弃、重复去重（不截断条数）。"""
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": {
        "order": [3, "1", 3, 9, 0, "x", 2], "reason": "挑镜像"}})
    assert engine.pick_candidate(
        "https://target.example", _CANDIDATES) == [3, 1, 2]
    # 提示里必须带真实候选网址与目标，而不是让模型凭空猜
    prompt = engine._brain.prompts[0]
    assert "https://target.example" in prompt
    assert "https://mirror-a.example/" in prompt


def test_pick_candidate_keeps_all_ranked_indexes():
    """模型排了 5 条就必须保留 5 条：调用方要逐条真实打开、读整页判断。"""
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": {
        "order": [5, 3, 3, 1, 9, 4, 2], "reason": "全部候选"}})
    cands = [{"text": f"镜像 {i}", "href": f"https://m{i}.example/"}
             for i in range(1, 6)]
    assert engine.pick_candidate("t", cands) == [5, 3, 1, 4, 2]


def test_pick_candidate_rejects_bad_payload():
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": {"order": "1,2"}})
    assert engine.pick_candidate("t", _CANDIDATES) is None
    engine._brain = _FakeBrain({"ok": False, "error": "未就绪"})
    assert engine.pick_candidate("t", _CANDIDATES) is None


def test_plan_search_lets_model_decide_query_and_engine():
    """「搜什么词、在哪个搜索站」由模型自己决定，程序不拼固定词模板。"""
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": {
        "queries": [" GitHub 国内加速 ", "github 镜像", "第三条"],
        "engine": "BING", "reason": "中文镜像页更多"}})

    plan = engine.plan_search("https://github.com", "用镜像站访问 GitHub")
    assert plan == {"queries": ["GitHub 国内加速", "github 镜像"],
                    "engine": "bing"}
    prompt = engine._brain.prompts[0]
    assert "https://github.com" in prompt
    assert "用镜像站访问 GitHub" in prompt
    assert "搜索词" in prompt
    # 不预先拼好「站点 + 镜像」这类词模板交给模型抄
    assert "github.com 镜像" not in prompt


def test_page_judge_prompt_includes_trust_as_reference():
    """可信度评分要进校验提示，但明确是「参考不是结论」。"""
    prompt = plan_prompt.build_page_judge_prompt(
        "https://github.com", "https://article.example/post/1",
        "2026 最新镜像收集", "github 镜像介绍",
        trust="低（45/100）；页面未提及目标站点或查询关键词，内容不符")
    assert "离线可信度评估（启发式参考，不是结论）" in prompt
    assert "低（45/100）" in prompt
    assert "内容不符" in prompt
    assert "不能代替你对内容的判断" in prompt
    # 不传评分时不得出现空的「可信度」段落
    plain = plan_prompt.build_page_judge_prompt(
        "https://github.com", "https://x.example/", "t", "x")
    assert "离线可信度评估" not in plain
    # 镜像导航/引导站算可用（实测 PixivIndex 这类站点曾被误判为"不算入口"），
    # 但「文章里顺带提到镜像网址」不算：实测 YouTube 任务被带到一篇 Piped
    # 介绍文（开发者导航站），用户点进来还得再点一次，等于没到入口。
    assert "入口页、导航页" in plain
    assert "还得再点一次才能用" in plain
    assert "拿不准时判 false" in plain


def test_judge_page_passes_trust_into_prompt():
    """judge_page 的 trust 参数必须真的进入模型提示（不是只存在签名里）。"""
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": {"usable": False}})
    verdict = engine.judge_page(
        "https://github.com", "https://a.example/", "教程", "收集镜像",
        trust="低（45/100）；页面未提及目标站点或查询关键词，内容不符")
    assert verdict is False
    prompt = engine._brain.prompts[0]
    assert "低（45/100）" in prompt
    assert "内容不符" in prompt


def test_plan_search_includes_failure_reason():
    """失败原因要进搜索策略提示：证书域名不匹配=域名已失效，应找别的入口。"""
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": {"queries": ["github 镜像"]}})
    engine.plan_search("https://kkgithub.com/", "打开镜像",
                       failure="网站证书与域名不匹配——该域名可能已过期、被停放")
    prompt = engine._brain.prompts[0]
    assert "网站证书与域名不匹配" in prompt
    assert "域名本身已经不可用" in prompt
    assert "优先 bing" in prompt


def test_plan_search_rejects_bad_payload():
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": {"queries": []}})
    assert engine.plan_search("https://x.com") is None
    engine._brain = _FakeBrain({"ok": True, "data": {"queries": "github"}})
    assert engine.plan_search("https://x.com") is None
    engine._brain = _FakeBrain({"ok": False, "error": "未就绪"})
    assert engine.plan_search("https://x.com") is None


def test_plan_search_dedups_truncates_and_sanitizes():
    """搜索词清洗：去重、超长截断、空词丢弃、非法搜索引擎归空。"""
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": {
        "queries": ["github 镜像", "github 镜像", "   ", "x" * 100, "第三条"],
        "engine": "google"}})

    plan = engine.plan_search("https://github.com")
    assert plan is not None
    assert plan["queries"][0] == "github 镜像"
    assert plan["queries"][1] == "x" * 60          # 截断到 60 字
    assert len(plan["queries"]) == 2                # 最多 2 条、重复/空词被丢
    assert plan["engine"] == ""                     # 只接受 baidu/bing


def test_judge_page_accepts_bool_and_string_verdicts():
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": {"usable": True}})
    assert engine.judge_page("t", "https://a.example", "标题", "正文") is True
    engine._brain = _FakeBrain({"ok": True, "data": {"usable": "false"}})
    assert engine.judge_page("t", "https://a.example", "标题", "正文") is False
    engine._brain = _FakeBrain({"ok": True, "data": {"usable": "可用"}})
    assert engine.judge_page("t", "https://a.example", "标题", "正文") is True
    engine._brain = _FakeBrain({"ok": True, "data": {"reason": "没有结论"}})
    assert engine.judge_page("t", "https://a.example", "标题", "正文") is None


def test_entry_judge_prompt_lists_links_and_follow_rule():
    """整页判断提示必须带完整正文、页内链接清单、按域名判断的方法与 follow。"""
    prompt = plan_prompt.build_entry_judge_prompt(
        "https://github.com", "https://blog.example/post/1", "镜像介绍",
        "本文推荐一个镜像", [{"text": "真实镜像", "href": "https://m.example/"},
                             {"text": "广告", "href": "https://ad.example/"},
                             {"text": "镜像地址", "href": "https://m2.example/",
                              "kind": "text_url"}],
        trust="高（95/100）")
    assert "1. 【可点击】 真实镜像 | https://m.example/" in prompt
    assert "2. 【可点击】 广告 | https://ad.example/" in prompt
    # 纯文本网址（复制粘贴型入口）必须标注类型，AI 才知道它也可选
    assert "3. 【文本网址】 镜像地址 | https://m2.example/" in prompt
    assert "复制粘贴" in prompt
    assert "整篇文章的语义" in prompt
    assert "域名" in prompt
    assert '"follow"' in prompt
    assert "高（95/100）" in prompt
    # 只写通用判断，不写任何站点特例
    for brand in ("GitHub", "Steam", "Sci-Hub"):
        assert brand not in prompt


def test_judge_entry_page_parses_and_clamps_follow():
    """入口判断：follow 越界/页面已可用时都收敛为 0，绝不猜别的链接。"""
    links = [{"text": "a", "href": "https://m1.example/"},
             {"text": "b", "href": "https://m2.example/"}]
    engine = AIEngine(_brain_settings())
    engine._brain = _FakeBrain({"ok": True, "data": {
        "usable": False, "follow": 2, "reason": "本文只是介绍"}})
    r = engine.judge_entry_page("t", "https://a.example", "标题", "正文", links)
    assert r == {"usable": False, "follow": 2, "reason": "本文只是介绍"}

    engine._brain = _FakeBrain({"ok": True, "data": {
        "usable": False, "follow": 9, "reason": "越界"}})
    assert engine.judge_entry_page(
        "t", "https://a.example", "标题", "正文", links)["follow"] == 0

    engine._brain = _FakeBrain({"ok": True, "data": {
        "usable": True, "follow": 1, "reason": "本身可用"}})
    assert engine.judge_entry_page(
        "t", "https://a.example", "标题", "正文", links)["follow"] == 0

    engine._brain = _FakeBrain({"ok": True, "data": {"reason": "无结论"}})
    r = engine.judge_entry_page("t", "https://a.example", "标题", "正文", links)
    assert r["usable"] is None and r["follow"] == 0


def test_mirror_prompts_are_site_agnostic():
    """候选挑选/页面校验提示只写通用判定，不含任何站点品牌特例。"""
    pick = plan_prompt.build_candidate_pick_prompt(
        "https://target.example", _CANDIDATES)
    judge = plan_prompt.build_page_judge_prompt(
        "https://target.example", "https://mirror-a.example/",
        "镜像站 A", "这里提供镜像源与配置命令")
    for demo in ("GitHub", "Steam", "arXiv", "Sci-Hub", "维基百科"):
        assert demo not in pick and demo not in judge
    assert "本页" in judge or "页面" in judge


def test_candidate_pick_prompt_marks_promoted_entries_for_ai():
    """推广信息作为「给模型判断的线索」，由模型自己决定，而不是程序预排。"""
    prompt = plan_prompt.build_candidate_pick_prompt("https://target.example", [
        {"text": "广告页", "href": "https://ad.example/", "promoted": True},
        {"text": "镜像页", "href": "https://mirror.example/", "promoted": False},
    ])
    assert "广告页（推广位）" in prompt
    assert "镜像页（推广位）" not in prompt
    assert "不要选" in prompt

