# -*- coding: utf-8 -*-
"""屏幕实时识别（视觉闭环）测试。

- 不真实截屏、不拉起 PowerShell、不发送任何真实键鼠事件；
- 识别进程、截屏缓冲、OCR 结果一律用内存替身；
- 覆盖：归一化/跨词匹配/坐标缩放、步骤注册、引擎双授权门控与
  「识别→点击」闭环、外部 AI 与本地 AI 拿到同一份屏幕文字上下文
  （图像不出本机）、API 409 拒绝。
"""
import json

import pytest

from dandanzhushou.ai import plan_prompt
from dandanzhushou.ai.engine import AIEngine
from dandanzhushou.config import Settings
from dandanzhushou.core import CATEGORY_ORDER, STEP_SCHEMAS, Step, Task
from dandanzhushou.core.automation import input_ops, screen_vision
from dandanzhushou.core.automation.screen_vision import (
    OcrLine, OcrWord, ScreenInfo, describe, find, find_lines,
    needs_screen_context, reset_cache, _key, _parse_ocr_json,
)
from dandanzhushou.core.engine import TaskEngine


# ---------------------------------------------------------------------------
# 测试夹具：构造假识别结果 / 替身环境
# ---------------------------------------------------------------------------
def _fake_info() -> ScreenInfo:
    """模拟一屏：标题栏「记事本」+ 一行「登 录」（中文逐字切词）。"""
    info = ScreenInfo(width=1920, height=1080, origin_x=0, origin_y=0,
                      lang="zh-Hans-CN")
    line0 = OcrLine(text="记 事 本", x=40, y=10, w=90, h=24, idx=0,
                    key=_key("记事本"))
    line1 = OcrLine(text="登 录", x=100, y=200, w=80, h=30, idx=1,
                    key=_key("登录"))
    info.lines = [line0, line1]
    info.words = [
        OcrWord("记", 40, 10, 30, 24, 0),
        OcrWord("事", 70, 10, 30, 24, 0),
        OcrWord("本", 100, 10, 30, 24, 0),
        OcrWord("登", 100, 200, 40, 30, 1),
        OcrWord("录", 140, 200, 40, 30, 1),
    ]
    return info


@pytest.fixture
def vision_ready(monkeypatch):
    """让引擎认为系统 OCR 可用，recognize 返回假帧；不碰真实屏幕。"""
    info = _fake_info()
    calls = {"ocr": 0}

    def _fake_recognize(force: bool = False):
        calls["ocr"] += 1
        return info

    monkeypatch.setattr(screen_vision, "is_available", lambda: True)
    monkeypatch.setattr(screen_vision, "recognize", _fake_recognize)
    return {"info": info, "calls": calls}


# ---------------------------------------------------------------------------
# 1) 归一化与跨词匹配
# ---------------------------------------------------------------------------
def test_key_normalization():
    assert _key("登 录") == "登录"
    assert _key("  Sign  In! ") == "signin"
    assert _key("ＡＢＣ") == "abc"          # 全角 NFKC
    assert _key("确定，。") == "确定"
    assert _key("") == ""


def test_find_chinese_cross_word():
    info = _fake_info()
    m = find(info, "登录")
    assert m is not None
    assert m.cx == 140 and m.cy == 215      # 两词合并包围框中心
    assert m.line_text == "登 录"


def test_find_english_cross_word_and_occurrence():
    info = ScreenInfo(width=800, height=600)
    info.lines = [OcrLine(text="Sign in now", x=0, y=5, w=200, h=20,
                          idx=0, key=_key("signinnow"))]
    info.words = [
        OcrWord("Sign", 0, 5, 60, 20, 0),
        OcrWord("in", 60, 5, 30, 20, 0),
        OcrWord("now", 90, 5, 60, 20, 0),
    ]
    m = find(info, "sign in")               # 大小写/跨词
    assert m is not None and m.x == 0 and m.w == 90
    assert find(info, "不存在") is None
    assert find_lines(info, "NOW")[0].idx == 0
    assert find_lines(info, "signinnow", contains=False)
    assert not find_lines(info, "sign", contains=False)


def test_find_fuzzy_tolerates_single_ocr_misread():
    """OCR 把「测试」误识成「涎试」时，高阈值模糊兜底应命中。"""
    info = ScreenInfo(width=800, height=600)
    info.lines = [OcrLine(text="点 我 涎 试 DDZS", x=10, y=10, w=120, h=24,
                          idx=0, key=_key("点我涎试DDZS"))]
    info.words = [
        OcrWord("点", 10, 10, 24, 24, 0),
        OcrWord("我", 34, 10, 24, 24, 0),
        OcrWord("涎", 58, 10, 24, 24, 0),
        OcrWord("试", 82, 10, 24, 24, 0),
        OcrWord("DDZS", 106, 10, 24, 24, 0),
    ]
    m = find(info, "点我测试DDZS")
    assert m is not None and m.cx == 70    # (10 + 130) / 2


def test_find_fuzzy_rejects_unrelated_text():
    info = ScreenInfo(width=800, height=600)
    info.lines = [OcrLine(text="完全不同的内容", x=0, y=0, w=120, h=20,
                          idx=0, key="完全不同的内容")]
    info.words = [OcrWord(ch, i * 20, 0, 20, 20, 0)
                  for i, ch in enumerate("完全不同的内容")]
    assert find(info, "登录") is None
    # 单字目标不做模糊（误点风险过高）
    info2 = ScreenInfo(width=800, height=600)
    info2.lines = [OcrLine(text="人", x=0, y=0, w=20, h=20, idx=0, key="人")]
    info2.words = [OcrWord("人", 0, 0, 20, 20, 0)]
    assert find(info2, "入") is None


def test_find_exact_mode_skips_substring_and_fuzzy():
    info = ScreenInfo(width=800, height=600)
    info.lines = [OcrLine(text="登录用户", x=0, y=0, w=80, h=20,
                          idx=0, key="登录用户")]
    info.words = [OcrWord(ch, i * 20, 0, 20, 20, 0)
                  for i, ch in enumerate("登录用户")]
    assert find(info, "登录", contains=False) is None
    info.lines[0].key = "登 录用户"  # 模糊也不放行完全一致模式
    assert find(info, "登录", contains=False) is None


def test_find_occurrence_ordering():
    info = ScreenInfo(width=800, height=600)
    for i, y in enumerate((500, 100)):      # 故意倒序，验证按 y 排序
        info.lines.append(OcrLine(text="确定", x=0, y=y, w=40, h=20,
                                  idx=i, key="确定"))
        info.words.append(OcrWord("确定", 0, y, 40, 20, i))
    assert find(info, "确定", 1).y == 100
    assert find(info, "确定", 2).y == 500
    assert find(info, "确定", 3) is None


# ---------------------------------------------------------------------------
# 2) 坐标缩放换算（缩图 OCR -> 原生物理像素，含多屏负坐标）
# ---------------------------------------------------------------------------
def test_parse_ocr_json_scales_to_native_pixels():
    raw = json.dumps([{"text": "OK", "words": [
        {"t": "OK", "x": 100, "y": 50, "w": 20, "h": 10}]}],
        ensure_ascii=False)
    info = _parse_ocr_json(raw, 400, 300, 800, 600, 0, 0, "en-US")
    w = info.words[0]
    assert (w.x, w.y, w.w, w.h) == (200, 100, 40, 20)   # sx=sy=2
    assert info.width == 800 and info.lang == "en-US"


def test_parse_ocr_json_negative_origin():
    raw = json.dumps([{"text": "副屏", "words": [
        {"t": "副", "x": 0, "y": 0, "w": 10, "h": 10},
        {"t": "屏", "x": 10, "y": 0, "w": 10, "h": 10}]}],
        ensure_ascii=False)
    info = _parse_ocr_json(raw, 200, 100, 200, 100, -1920, 0, "zh-Hans-CN")
    assert info.words[0].x == -1920
    assert info.words[1].x == -1910
    assert find(info, "副屏").cx == -1910   # -1920 + 20//2


def test_parse_ocr_json_collapses_cjk_gaps():
    # WinRT 中文识别把每个汉字当独立词，line.Text 形如「蛋 蛋 自 检 OK」
    raw = json.dumps([{"text": "蛋 蛋 自 检 OK", "words": [
        {"t": "蛋", "x": 0, "y": 0, "w": 10, "h": 10},
        {"t": "蛋", "x": 10, "y": 0, "w": 10, "h": 10},
        {"t": "自", "x": 20, "y": 0, "w": 10, "h": 10},
        {"t": "检", "x": 30, "y": 0, "w": 10, "h": 10},
        {"t": "OK", "x": 40, "y": 0, "w": 20, "h": 10}]}],
        ensure_ascii=False)
    info = _parse_ocr_json(raw, 200, 100, 200, 100, 0, 0, "zh-Hans-CN")
    assert info.lines[0].text == "蛋蛋自检 OK"


def test_parse_ocr_json_rejects_garbage():
    with pytest.raises(RuntimeError):
        _parse_ocr_json("no json here", 100, 100, 100, 100, 0, 0, "en")


# ---------------------------------------------------------------------------
# 3) 启发式与文字地图
# ---------------------------------------------------------------------------
def test_needs_screen_context():
    assert needs_screen_context("点击登录按钮")
    assert needs_screen_context("看看当前屏幕上有什么")
    assert needs_screen_context("把这个窗口里的复选框勾选上")
    assert not needs_screen_context("把 D:/a.txt 复制到 E:/备份")
    assert not needs_screen_context("你好")


def test_describe_is_text_only_and_directs_screen_steps():
    text = describe(_fake_info())
    # OCR 行文本保留原始空格（中文逐字切词），匹配时才归一化
    assert "记 事 本" in text and "登 录" in text
    assert "screen_click_text" in text
    assert "1920" in text                  # 含坐标信息
    # 纯文字地图，不含任何图像/Base64 痕迹
    assert "data:image" not in text and "base64" not in text.lower()


# ---------------------------------------------------------------------------
# 4) 步骤 Schema 注册
# ---------------------------------------------------------------------------
def test_screen_step_schemas_registered():
    for t in ("screen_wait_text", "screen_click_text", "screen_read"):
        assert t in STEP_SCHEMAS
        assert STEP_SCHEMAS[t]["category"] == "视觉"
    assert CATEGORY_ORDER.index("视觉") < CATEGORY_ORDER.index("键鼠")


# ---------------------------------------------------------------------------
# 5) TaskEngine 门控与「识别→点击」闭环
# ---------------------------------------------------------------------------
def test_engine_blocks_when_vision_disabled():
    engine = TaskEngine(allow_vision=False)
    with pytest.raises(RuntimeError, match="屏幕识别未启用"):
        engine._exec_screen("screen_read", {})


def test_engine_blocks_when_ocr_component_missing(monkeypatch):
    monkeypatch.setattr(screen_vision, "is_available", lambda: False)
    engine = TaskEngine(allow_vision=True, allow_input=True)
    with pytest.raises(RuntimeError, match="OCR"):
        engine._exec_screen("screen_read", {})


def test_screen_read_outputs_recognized_lines(vision_ready):
    engine = TaskEngine(allow_vision=True)
    msg = engine._exec_screen("screen_read", {"keyword": "登"})
    assert "登 录" in msg and "记事本" not in msg
    msg_all = engine._exec_screen("screen_read", {"keyword": ""})
    assert "记 事 本" in msg_all and "登 录" in msg_all


def test_screen_click_requires_dual_consent(vision_ready):
    engine = TaskEngine(allow_vision=True, allow_input=False)
    with pytest.raises(RuntimeError, match="键鼠控制"):
        engine._exec_screen("screen_click_text", {"text": "登录"})


def test_screen_click_closed_loop(vision_ready, monkeypatch):
    clicked = {}

    def _fake_click(x, y, button="left", clicks=1):
        clicked.update(x=x, y=y, button=button, clicks=clicks)
        return "已左键单击 1 次"

    monkeypatch.setattr(input_ops, "mouse_click", _fake_click)
    engine = TaskEngine(allow_vision=True, allow_input=True, allow_human=False)
    msg = engine._exec_screen("screen_click_text", {
        "text": "登录", "button": "left", "clicks": "1"})
    assert clicked["x"] == 140 and clicked["y"] == 215
    assert clicked["button"] == "left"
    assert "140" in msg and "215" in msg


def test_as_bool_none_honors_default():
    assert TaskEngine._as_bool(None, True) is True
    assert TaskEngine._as_bool(None, False) is False
    assert TaskEngine._as_bool("", True) is True
    assert TaskEngine._as_bool("false", True) is False
    assert TaskEngine._as_bool("是", False) is True


def test_screen_click_fuzzy_without_contains_param(monkeypatch):
    """回归：任务未给 contains 时默认 True（曾被 _as_bool(None) 误判为 False）。"""
    # 6 字目标错 1 字：相似度 5/6 ≈ 0.83，达到阈值（短目标宁漏勿错）
    chars = "确认提义申请"  # OCR 把「交」误识成「义」
    info = ScreenInfo(width=800, height=600)
    info.lines = [OcrLine(text=" ".join(chars), x=300, y=300, w=180, h=24,
                          idx=0, key=_key(chars))]
    info.words = [OcrWord(ch, 300 + i * 30, 300, 30, 24, 0)
                  for i, ch in enumerate(chars)]
    monkeypatch.setattr(screen_vision, "is_available", lambda: True)
    monkeypatch.setattr(screen_vision, "recognize", lambda force=False: info)
    clicked = {}
    monkeypatch.setattr(input_ops, "mouse_click",
                        lambda x, y, button="left", clicks=1:
                        clicked.update(x=x, y=y) or "ok")
    engine = TaskEngine(allow_vision=True, allow_input=True, allow_human=False)
    # 不含 contains 键（默认包含匹配 + 模糊兜底）
    engine._exec_screen("screen_click_text",
                        {"text": "确认提交申请", "timeout_s": "1"})
    assert clicked["x"] == 390 and clicked["y"] == 312


def test_screen_click_respects_button_and_clicks(vision_ready, monkeypatch):
    clicked = {}
    monkeypatch.setattr(input_ops, "mouse_click",
                        lambda x, y, button="left", clicks=1:
                        clicked.update(x=x, y=y, button=button,
                                       clicks=clicks) or "ok")
    engine = TaskEngine(allow_vision=True, allow_input=True, allow_human=False)
    engine._exec_screen("screen_click_text",
                        {"text": "登录", "button": "right", "clicks": "2"})
    assert clicked["button"] == "right" and clicked["clicks"] == 2


def test_screen_click_timeout_when_text_absent(monkeypatch):
    info = ScreenInfo(width=800, height=600)  # 空屏
    monkeypatch.setattr(screen_vision, "is_available", lambda: True)
    monkeypatch.setattr(screen_vision, "recognize",
                        lambda force=False: info)
    engine = TaskEngine(allow_vision=True, allow_input=True)
    with pytest.raises(RuntimeError, match="找不到"):
        engine._exec_screen("screen_click_text",
                            {"text": "确定", "timeout_s": "0"})


def test_screen_wait_text_hits_immediately(vision_ready):
    engine = TaskEngine(allow_vision=True)
    msg = engine._exec_screen("screen_wait_text",
                              {"text": "登录", "timeout_s": "1"})
    assert "140" in msg


def test_engine_dispatch_unknown_screen_step(vision_ready):
    engine = TaskEngine(allow_vision=True)
    with pytest.raises(ValueError):
        engine._exec_screen("screen_does_not_exist", {})


# ---------------------------------------------------------------------------
# 6) 外部 AI 与本地 AI 拿到同一份屏幕文字上下文（无图像）
# ---------------------------------------------------------------------------
_PLAN_JSON = json.dumps({
    "name": "视觉计划",
    "steps": [{"type": "screen_click_text",
               "params": {"text": "登录", "contains": True}}],
}, ensure_ascii=False)


class _FakeResp:
    def __init__(self):
        self.status_code = 200
        self.text = ""

    def json(self):
        return {"choices": [{"message": {"content": _PLAN_JSON}}]}


def _remote_settings() -> Settings:
    from dandanzhushou.security import apikey
    apikey.save_api_key("test-secret-key")
    return Settings(ai_backend="remote", ai_enabled=True,
                    remote_base_url="https://api.example.com",
                    remote_model="demo-model",
                    screen_vision_enabled=True)


def test_remote_ai_receives_screen_text_context(monkeypatch):
    import requests

    captured = {}
    monkeypatch.setattr(screen_vision, "recognize",
                        lambda force=False: _fake_info())
    monkeypatch.setattr(requests, "post",
                        lambda url, headers=None, json=None, timeout=None:
                        captured.update(url=url, payload=json) or _FakeResp())

    resp = AIEngine(_remote_settings()).ask("点击屏幕上的登录按钮")
    assert resp.backend == "remote"
    assert resp.task.steps[0].type == "screen_click_text"
    user_prompt = captured["payload"]["messages"][1]["content"]
    assert "登 录" in user_prompt            # 屏幕文字已注入
    assert "1920" in user_prompt             # 坐标已注入
    assert captured["url"].endswith("/chat/completions")


def test_screen_context_disabled_means_no_ocr(monkeypatch):
    import requests

    def _boom(force=False):
        raise AssertionError("未授权时不得识别屏幕")

    posted = {"n": 0}
    monkeypatch.setattr(screen_vision, "recognize", _boom)
    monkeypatch.setattr(requests, "post",
                        lambda url, headers=None, json=None, timeout=None:
                        posted.__setitem__("n", posted["n"] + 1) or _FakeResp())

    s = _remote_settings()
    s.screen_vision_enabled = False
    AIEngine(s).ask("点击屏幕上的登录按钮")
    # 远程调用照常发生（回退/计划由外部 AI 决定），但没有截屏
    assert posted["n"] == 1


def test_plan_prompt_screen_context_injection():
    with_ctx = plan_prompt.build_plan_prompt("点击登录", "屏幕文字：登 录")
    assert "屏幕文字：登 录" in with_ctx
    without_ctx = plan_prompt.build_plan_prompt("点击登录", None)
    assert "屏幕识别结果" not in without_ctx


# ---------------------------------------------------------------------------
# 9) 开放 API：屏幕步骤禁止远程触发（409）
# ---------------------------------------------------------------------------
def test_api_rejects_screen_steps_with_409():
    from fastapi import HTTPException

    from dandanzhushou.api_server import ApiServer
    from dandanzhushou.core import storage

    settings = Settings(api_token="unit-test-token")
    server = ApiServer.__new__(ApiServer)   # 不走 __init__（避免写盘/起服务）
    server.settings = settings
    server.ai = AIEngine(settings)
    server._jobs = {}
    server.app = ApiServer._build_app(server)

    def _run_endpoint(task_id: str):
        # 新版 Starlette 的 include_router 会把子路由嵌套在 _IncludedRouter
        # 中而非摊平进 app.routes，这里递归查找以兼容两种版本
        stack = list(server.app.routes)
        while stack:
            r = stack.pop()
            if getattr(r, "path", "").endswith("/run"):
                return r.endpoint(task_id)
            stack.extend(getattr(r, "routes", None) or [])
            original = getattr(r, "original_router", None)
            if original is not None:
                stack.extend(original.routes)
        raise RuntimeError("未找到 /run 路由")

    # 含屏幕步骤 -> 409（不真正起执行线程）
    task = Task(name="视觉任务", steps=[
        Step("screen_click_text", {"text": "确定"}),
    ])
    storage.save_task(task)
    with pytest.raises(HTTPException) as exc:
        _run_endpoint(task.id)
    assert exc.value.status_code == 409
    assert "屏幕识别" in exc.value.detail

    # 不存在的任务 -> 404，证明走到的是真实路由而非其他拦截
    with pytest.raises(HTTPException) as exc404:
        _run_endpoint("not-exist-id")
    assert exc404.value.status_code == 404


# ---------------------------------------------------------------------------
# 10) recognize 全链路（假截屏 + 假 OCR 进程）：节流、缩放、临时图即删
# ---------------------------------------------------------------------------
def test_recognize_throttle_scaling_and_tempfile_cleanup(monkeypatch):
    import glob
    import os
    import tempfile

    reset_cache()
    tmp = tempfile.gettempdir()
    leftover_before = set(glob.glob(os.path.join(tmp, "ddzs_ocr_*.bmp")))

    raw = json.dumps([{"text": "确定", "words": [
        {"t": "确", "x": 10, "y": 10, "w": 10, "h": 10},
        {"t": "定", "x": 20, "y": 10, "w": 10, "h": 10}]}], ensure_ascii=False)
    calls = {"n": 0}

    def fake_run(cmd, timeout):
        calls["n"] += 1
        # 脚本中只应引用临时 bmp 路径，且无内联图像
        assert "ddzs_ocr_" in cmd
        return raw

    bgra = b"\x20" * (400 * 300 * 4)
    monkeypatch.setattr(screen_vision, "_powershell_available", lambda: True)
    monkeypatch.setattr(screen_vision, "_run_powershell", fake_run)
    monkeypatch.setattr(screen_vision, "available_languages",
                        lambda: ["zh-Hans-CN"])
    monkeypatch.setattr(input_ops, "capture_bgra",
                        lambda max_width=0: (800, 600, 400, 300, bgra))
    monkeypatch.setattr(input_ops, "_metrics", lambda: (0, 0, 800, 600))

    info1 = screen_vision.recognize()
    info2 = screen_vision.recognize()          # 0.5s 内复用同一帧
    assert calls["n"] == 1 and info1 is info2
    # 缩图坐标换算回原生（sx=2）
    assert info1.words[0].x == 20
    assert find(info1, "确定") is not None
    # 临时 BMP 识别后已删除
    leftover_after = set(glob.glob(os.path.join(tmp, "ddzs_ocr_*.bmp")))
    assert leftover_after <= leftover_before
    reset_cache()


def test_recognize_raises_without_language(monkeypatch):
    reset_cache()
    monkeypatch.setattr(screen_vision, "available_languages", lambda: [])
    with pytest.raises(RuntimeError, match="OCR 语言组件"):
        screen_vision.recognize()
    reset_cache()


# ---------------------------------------------------------------------------
# 11) 配置默认值与重置缓存
# ---------------------------------------------------------------------------
def test_settings_defaults_opt_out():
    assert Settings().screen_vision_enabled is False


def test_reset_cache_clears_frame(monkeypatch):
    reset_cache()
    assert screen_vision._cache["info"] is None
    assert screen_vision._languages is None


# ---------------------------------------------------------------------------
# 12) 本轮回归修复：探测负缓存 / stderr 解码 / 临时 BMP 残留清理
# ---------------------------------------------------------------------------
def test_probe_failure_is_not_negative_cached(monkeypatch):
    """探测一次失败（进程启动失败/超时等临时故障）不得把「不可用」永久
    缓存到本次运行：下一次调用必须重试，否则系统恢复正常后仍永远报
    「未检测到 OCR 语言组件」。"""
    reset_cache()
    calls = {"n": 0}

    def _flaky(cmd, timeout):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("临时故障")
        return "zh-Hans-CN,en-US"

    monkeypatch.setattr(screen_vision, "_powershell_available", lambda: True)
    monkeypatch.setattr(screen_vision, "_run_powershell", _flaky)
    assert screen_vision.available_languages() == []    # 第一次失败不缓存
    assert screen_vision.available_languages() == ["zh-Hans-CN", "en-US"]
    assert calls["n"] == 2
    reset_cache()


def test_decode_console_text_handles_gbk_stderr():
    """中文 Windows 的 PowerShell 错误输出是 GBK：硬按 UTF-8 解出乱码。"""
    assert screen_vision._decode_console_text(
        "组件调用失败".encode("gbk")) == "组件调用失败"
    assert screen_vision._decode_console_text(b"ok") == "ok"
    # 非法字节也不得抛异常（宽松替换）
    assert screen_vision._decode_console_text(b"\xff\xfe\xfa")


def test_cleanup_stale_bmps_removes_only_old_files(tmp_path, monkeypatch):
    """只清理超过 1 小时的历史残留 BMP：不碰新文件与其他文件。"""
    import os
    import time as _time

    monkeypatch.setattr(screen_vision.tempfile, "gettempdir",
                        lambda: str(tmp_path))
    old = tmp_path / "ddzs_ocr_aaa.bmp"
    new = tmp_path / "ddzs_ocr_bbb.bmp"
    other = tmp_path / "unrelated.bmp"
    for p in (old, new, other):
        p.write_bytes(b"x")
    past = _time.time() - 7200
    os.utime(old, (past, past))
    screen_vision._cleanup_stale_bmps()
    assert not old.exists()
    assert new.exists() and other.exists()


# ---------------------------------------------------------------------------
# 13) 自窗口遮蔽（self-match 修复）
# ---------------------------------------------------------------------------
def test_visible_subrects_difference():
    """窗口矩形减去更高层窗口后只剩实际可见部分。

    曾致：按整窗矩形涂黑，蛋蛋被记事本盖住时把记事本的内容也涂黑，
    OCR 在蛋蛋进程内永远找不到记事本上的文字（外部进程却正常）。
    """
    sub = screen_vision._visible_subrects
    # 不相交：整块保留
    assert sub((0, 0, 100, 100), [(200, 200, 300, 300)]) == [(0, 0, 100, 100)]
    # 完全遮住：什么都不剩
    assert sub((0, 0, 100, 100), [(-10, -10, 200, 200)]) == []
    # 中央遮挡：四条带
    assert sorted(sub((0, 0, 100, 100), [(25, 25, 75, 75)])) == sorted([
        (0, 0, 100, 25), (0, 75, 100, 100), (0, 25, 25, 75), (75, 25, 100, 75)])
    # 左右两块遮挡（模拟记事本盖在蛋蛋中间）：剩两端
    assert sub((0, 0, 200, 100), [(50, 0, 150, 100)]) == [
        (0, 0, 50, 100), (150, 0, 200, 100)]
    # 两个遮挡叠加：并集扣除，无重复无遗漏面积
    pieces = sub((0, 0, 100, 100), [(0, 0, 100, 40), (0, 60, 100, 100)])
    assert pieces == [(0, 40, 100, 60)]


def test_mask_own_windows_scales_clamps_and_skips_offscreen():
    """窗口矩形按截图缩放换算并裁剪；最小化窗口(-32000)与越界部分不炸。"""
    bgra = b"\x20" * (400 * 300 * 4)          # 图像 400x300，原生 800x600
    rects = [
        (0, 0, 800, 300),                     # → 图像 (0,0,400,150)
        (-32000, -32000, -31840, -31900),     # 最小化窗口，应整体跳过
        (700, 500, 1200, 900),                # → 裁剪为图像 (350,250,400,300)
    ]
    out = screen_vision._mask_own_windows(bgra, 400, 300, 800, 600, 0, 0, rects)

    def px(x, y):
        i = (y * 400 + x) * 4
        return out[i:i + 4]

    assert px(0, 0) == b"\x00\x00\x00\xff"      # 遮蔽区内：不透明黑
    assert px(399, 149) == b"\x00\x00\x00\xff"
    assert px(0, 150) == b"\x20" * 4            # 半开区间：下一行不遮蔽
    assert px(0, 299) == b"\x20" * 4            # 最小化窗口未遮蔽此处
    assert px(349, 299) == b"\x20" * 4          # 越界窗口裁剪后左界 350
    assert px(399, 299) == b"\x00\x00\x00\xff"  # 裁剪到图像边界
    # 空矩形表原样返回（不复制缓冲）
    assert screen_vision._mask_own_windows(
        bgra, 400, 300, 800, 600, 0, 0, []) is bgra


def test_recognize_applies_self_window_mask(monkeypatch):
    """全链路：OCR 前必须把本进程窗口区域涂黑（self-match 根因修复）。

    曾致：日志/步骤列表回显任务文字，「识别屏幕文字并点击」点到蛋蛋
    自己的界面上，把蛋蛋带到前台盖住目标应用，后续等待步骤必然超时。
    """
    reset_cache()
    raw = json.dumps([{"text": "确定", "words": [
        {"t": "确", "x": 10, "y": 10, "w": 10, "h": 10},
        {"t": "定", "x": 20, "y": 10, "w": 10, "h": 10}]}], ensure_ascii=False)
    seen = {}

    def fake_write_bmp(path, width, height, bgra):
        seen.update(w=width, h=height, bgra=bytes(bgra))

    bgra = b"\x20" * (400 * 300 * 4)
    monkeypatch.setattr(screen_vision, "_powershell_available", lambda: True)
    monkeypatch.setattr(screen_vision, "_run_powershell",
                        lambda cmd, timeout: raw)
    monkeypatch.setattr(screen_vision, "_write_bmp", fake_write_bmp)
    monkeypatch.setattr(screen_vision, "available_languages",
                        lambda: ["zh-Hans-CN"])
    monkeypatch.setattr(input_ops, "capture_bgra",
                        lambda max_width=0: (800, 600, 400, 300, bgra))
    monkeypatch.setattr(input_ops, "_metrics", lambda: (0, 0, 800, 600))
    monkeypatch.setattr(screen_vision, "_own_window_rects",
                        lambda: [(0, 0, 800, 300)])   # 原生坐标：屏幕上半

    info = screen_vision.recognize()
    assert find(info, "确定") is not None            # OCR 解析不受遮蔽影响
    assert seen["bgra"][0:4] == b"\x00\x00\x00\xff"  # 写给 OCR 的图已涂黑
    row150 = (150 * 400) * 4
    assert seen["bgra"][row150:row150 + 4] == b"\x20" * 4
    reset_cache()


def test_own_window_rects_returns_native_rects():
    """真实 Win32 枚举：返回本进程可见窗口矩形列表（允许为空）。"""
    rects = screen_vision._own_window_rects()
    assert isinstance(rects, list)
    for r in rects:
        assert len(r) == 4 and all(isinstance(v, int) for v in r)
        assert r[2] - r[0] >= 1 and r[3] - r[1] >= 1


def test_occluder_decision_matrix():
    """遮挡者判定矩阵：占矩形不画内容的窗口不得扣掉蛋蛋的可见差集。

    曾致：computer-use 的全屏点击穿透遮罩窗（LAYERED|TRANSPARENT，
    DirectComposition 绘制、属性读不到）与 UWP 挂起的 cloaked 幽灵壳
    都被当成遮挡者，把蛋蛋的差集错扣成空 -> 遮蔽全盘失效 -> OCR 命中
    蛋蛋自己的步骤列表，点击把自己带到前台（self-match 复发）。
    """
    d = screen_vision._occluder_decision
    LAYERED, TRANSPARENT = 0x80000, 0x20

    # 普通应用窗口（记事本/蛋蛋/Trae 主窗）：遮挡
    assert d(0, 0x100, None)
    assert d(0, 0x110, None)
    # cloaked 幽灵壳（UWP 挂起，DWM 不渲染）：不遮挡
    assert not d(1, 0x100, None)
    assert not d(2, 0x00200100, None)
    # 全屏点击穿透遮罩窗（LAYERED|TRANSPARENT，属性读不到）：不遮挡
    # 0x82800a8 = 实测 TraeComputerUseMaskWindow 的 exstyle
    assert not d(0, 0x82800a8, None)
    # 普通分层窗口但 alpha=0（完全隐形）：不遮挡；alpha>0：遮挡
    assert not d(0, LAYERED, (0x1, 0))
    assert d(0, LAYERED, (0x1, 128))
    assert d(0, LAYERED, (0x1, 255))
    # 仅颜色键的分层窗口（像素不透明）：遮挡
    assert d(0, LAYERED, (0x2, 255))
    # 分层窗口属性读不到、但可响应鼠标（真overlay如HUD）：保守遮挡
    assert d(0, LAYERED, None)
    # 鼠标穿透但非合成表面（视觉不透明）：遮挡
    assert d(0, TRANSPARENT, None)
