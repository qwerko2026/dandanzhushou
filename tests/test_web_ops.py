# -*- coding: utf-8 -*-
"""网页自动化回归测试（内置浏览器内核：Microsoft Edge WebView2）。

浏览器层已从 Qt WebEngine 换成 WebView2（Qt 版不含 H.264/AAC，视频页放不出来）。
这些用例锁定的是**上层行为**：打开成功/失败/超时、填表点击、候选提取、
搜索结果跟进、外链提示页自动通过、下载只留一个等；涉及真实页面渲染的用例
用 data: URL，不联网。
"""
import os
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from urllib.parse import quote  # noqa: E402

from PySide6.QtWidgets import QApplication  # noqa: E402

from dandanzhushou.core.automation import web_ops, wv2_browser  # noqa: E402
from dandanzhushou.core.automation.web_ops import WebAutomation  # noqa: E402

app = QApplication.instance() or QApplication([])


def _data_url(html: str) -> str:
    return "data:text/html;charset=utf-8," + quote(html)


@pytest.fixture()
def web():
    w = WebAutomation()
    yield w
    w.close()


class _FakeBrowser:
    """_click_result / _wait_load 所需的最小浏览器替身（不碰真实浏览器）。"""

    def __init__(self, url: str, title: str = "", loading: bool = False) -> None:
        self._url, self._title, self._loading = url, title, loading

    def current_url(self) -> str:
        return self._url

    def title(self) -> str:
        return self._title

    def is_loading(self) -> bool:
        return self._loading

    def wait_idle(self, timeout_ms: int = 8000) -> None:
        return None

    def close(self) -> None:
        return None


# ---------------------------------------------------------------------------
# 打开网页：成功 / 超时 / 加载失败 / 超时后可恢复
# ---------------------------------------------------------------------------
def test_open_success_not_misreported_as_timeout(web):
    """加载成功必须正常返回，绝不误报「页面加载超时」。"""
    msg = web._open(
        "data:text/html;charset=utf-8,<title>T1</title><h1>hello</h1>")
    assert "已打开" in msg
    assert "T1" in msg  # title() 已可用，说明加载确实完成


def test_open_real_timeout_raises(web, monkeypatch):
    """导航永不完成时，到时必须报「页面加载超时」。"""
    monkeypatch.setattr(web_ops, "_LOAD_TIMEOUT_MS", 200)
    # 失败后的链路探测会真的联网，这里替换掉，保持测试快速且可离线
    monkeypatch.setattr(WebAutomation, "_diagnose", lambda self, url: ("", ""))
    monkeypatch.setattr(wv2_browser.WebView2Browser, "open",
                        lambda self, url, timeout_ms: (False, True))
    with pytest.raises(web_ops.WebAccessError, match="页面加载超时") as ei:
        web._open("https://example.com")
    # 失败提示必须同时给出原因、手动打开指引与替代入口说明
    assert "本机浏览器" in str(ei.value)
    assert "替代入口" in str(ei.value)


def test_open_load_failure_raises_runtime_error(web, monkeypatch):
    """导航完成但 IsSuccess=False（DNS/证书/拦截）必须报「页面加载失败」。"""
    monkeypatch.setattr(web_ops, "_LOAD_TIMEOUT_MS", 5000)
    monkeypatch.setattr(WebAutomation, "_diagnose", lambda self, url: ("", ""))
    monkeypatch.setattr(wv2_browser.WebView2Browser, "open",
                        lambda self, url, timeout_ms: (False, False))
    with pytest.raises(web_ops.WebAccessError, match="页面加载失败") as ei:
        web._open("https://example.invalid")
    assert "本机浏览器" in str(ei.value)


def test_timeout_recovery_reopens_next_page(web, monkeypatch):
    """发生一次加载超时后，下一次打开必须照常成功（不能一步失败步步失败）。"""
    monkeypatch.setattr(web_ops, "_LOAD_TIMEOUT_MS", 200)
    monkeypatch.setattr(WebAutomation, "_diagnose", lambda self, url: ("", ""))
    monkeypatch.setattr(wv2_browser.WebView2Browser, "open",
                        lambda self, url, timeout_ms: (False, True))
    with pytest.raises(web_ops.WebAccessError, match="页面加载超时"):
        web._open("https://example.com")

    monkeypatch.undo()
    monkeypatch.setattr(web_ops, "_LOAD_TIMEOUT_MS", 20000)
    web._open(_data_url("<title>AFTER</title>"))
    assert web._browser.title() == "AFTER"


def test_run_js_timeout_stops_navigation(web, monkeypatch):
    """JS 执行超时后必须停掉当前导航，让页面回到可用状态。"""
    monkeypatch.setattr(web_ops, "_JS_TIMEOUT_MS", 150)
    web._open(_data_url("<title>T</title>"))
    calls = {"stop": 0}
    monkeypatch.setattr(web._browser, "stop",
                        lambda: calls.__setitem__("stop", calls["stop"] + 1))
    monkeypatch.setattr(web._browser, "run_js",
                        lambda script, timeout_ms: (_ for _ in ()).throw(
                            TimeoutError("JavaScript 执行超时")))
    with pytest.raises(TimeoutError, match="JavaScript 执行超时"):
        web._run_js("1+1")
    assert calls["stop"] == 1


# ---------------------------------------------------------------------------
# 网络访问失败诊断：原因说明 + 手动打开指引 + 联网自查替代入口
# ---------------------------------------------------------------------------
def test_failure_message_has_reason_manual_and_alternative_channels():
    from dandanzhushou.core.automation import net_diag
    msg = net_diag.build_failure_message(
        "https://store.steampowered.com/about/", "connect_timeout",
        "（目标：store.steampowered.com:443）")
    assert "无法打开目标网站" in msg
    assert "连接目标服务器超时" in msg                 # 具体原因
    assert "本机浏览器" in msg                         # 手动打开指引
    assert "镜像" in msg and "替代入口" in msg         # 交由 AI 联网搜索替代
    assert "再发我一次" in msg                         # 重试指引
    assert "Target" not in msg and "Error" not in msg  # 面向用户，非技术黑话


def test_failure_message_has_no_hardcoded_channel_table():
    """替代入口必须由 AI 自行联网搜索，绝不内置「站点→渠道」清单。"""
    from dandanzhushou.core.automation import net_diag
    from dandanzhushou.ai import site_knowledge as sk
    assert not hasattr(sk, "alternative_channels")
    assert not hasattr(sk, "DISTRICT_ALTERNATIVE_CHANNELS")
    assert not hasattr(net_diag, "_alt_channels")
    msg = net_diag.build_failure_message(
        "https://store.steampowered.com/about/", "connect_timeout")
    for hardcoded in ("store.steamchina.com", "蒸汽平台", "gitee.com",
                      "cn.bing.com", "bilibili.com"):
        assert hardcoded not in msg


def test_describe_covers_all_codes_and_falls_back():
    from dandanzhushou.core.automation import net_diag
    for code in net_diag.REASON_TEXT:
        assert net_diag.describe(code)
    assert net_diag.describe("unknown_code") == net_diag.REASON_TEXT["load_failed"]


def test_diagnose_network_skips_non_http_and_ip_literal():
    from dandanzhushou.core.automation import net_diag
    assert net_diag.diagnose_network("data:text/html,<h1>x</h1>") == ""
    assert net_diag.resolve_host("127.0.0.1") == ""
    scheme, host, port = net_diag.split_url("store.steampowered.com/about/")
    assert (scheme, host, port) == ("https", "store.steampowered.com", 443)
    assert net_diag.split_url("data:text/html;charset=utf-8,x")[0] == "data"
    assert net_diag.split_url("https://[bad") == ("https", "", 443)


def test_dns_enum_contract():
    """回归：PySide6 6.x 的枚举名是 QDnsLookup.Type（不是 RecordType）。"""
    from dandanzhushou.core.automation import net_diag
    assert hasattr(net_diag.QDnsLookup, "Type")
    assert hasattr(net_diag.QDnsLookup.Type, "A")
    assert hasattr(net_diag.QDnsLookup.Error, "TimeoutError")


def test_net_diag_qt_symbols_all_imported():
    """模块里用到的每个 Qt 类名都必须真的 import 过（否则运行时 NameError）。"""
    import ast
    import re as _re
    from dandanzhushou.core.automation import net_diag

    src = Path(net_diag.__file__).read_text(encoding="utf-8")
    used = {n.id for n in ast.walk(ast.parse(src))
            if isinstance(n, ast.Name) and _re.fullmatch(r"Q[A-Z]\w+", n.id)}
    missing = sorted(n for n in used if getattr(net_diag, n, None) is None)
    assert not missing, f"未导入的 Qt 类名：{missing}"
    assert "QTcpSocket" in used


def test_probe_tcp_really_runs_without_nameerror():
    from dandanzhushou.core.automation import net_diag
    code = net_diag.probe_tcp("127.0.0.1", 1, timeout_ms=1500)
    assert code == "" or code in net_diag.REASON_TEXT, code


def test_ssl_error_classification_for_expired_domains():
    from dandanzhushou.core.automation import net_diag
    assert net_diag.classify_ssl_error_texts(
        ["The certificate is not valid for the requested host name"]
    ) == "cert_hostname_mismatch"
    assert net_diag.classify_ssl_error_texts(
        ["The certificate has expired"]) == "cert_expired"
    assert net_diag.classify_ssl_error_texts(
        ["The certificate is self-signed"]) == "cert_self_signed"
    assert net_diag.classify_ssl_error_texts(
        ["The issuer certificate could not be found"]) == "cert_untrusted"
    assert net_diag.classify_ssl_error_texts(
        ["certificate has expired", "hostname mismatch"]
    ) == "cert_hostname_mismatch"


def test_cert_reason_codes_are_user_readable():
    from dandanzhushou.core.automation import net_diag
    mismatch = net_diag.describe("cert_hostname_mismatch")
    assert "证书" in mismatch and "过期" in mismatch
    for code in ("cert_expired", "cert_self_signed", "cert_untrusted"):
        assert "证书" in net_diag.describe(code)


def test_diagnose_network_maps_each_probe_stage(monkeypatch):
    from dandanzhushou.core.automation import net_diag
    monkeypatch.setattr(net_diag, "resolve_host", lambda host, timeout_ms=0: "dns_fail")
    assert net_diag.diagnose_network("https://a.com") == "dns_fail"

    monkeypatch.setattr(net_diag, "resolve_host", lambda host, timeout_ms=0: "")
    monkeypatch.setattr(net_diag, "probe_tcp", lambda h, p, timeout_ms=0: "connect_refused")
    assert net_diag.diagnose_network("https://a.com") == "connect_refused"

    monkeypatch.setattr(net_diag, "probe_tcp", lambda h, p, timeout_ms=0: "")
    monkeypatch.setattr(net_diag, "probe_tls", lambda h, p, timeout_ms=0: "tls_fail")
    assert net_diag.diagnose_network("https://a.com") == "tls_fail"

    monkeypatch.setattr(net_diag, "probe_tls", lambda h, p, timeout_ms=0: "")
    assert net_diag.diagnose_network("https://a.com") == ""
    monkeypatch.setattr(net_diag, "probe_tls",
                        lambda *a, **k: pytest.fail("http 不应探测 TLS"))
    assert net_diag.diagnose_network("http://a.com") == ""


def test_diagnose_network_reports_probe_error_not_false_ok(monkeypatch):
    from dandanzhushou.core.automation import net_diag

    def _boom(*_a, **_k):
        raise AttributeError("QDnsLookup 枚举名写错")

    monkeypatch.setattr(net_diag, "resolve_host", _boom)
    assert net_diag.diagnose_network("https://a.com") == "probe_error"
    assert "未能自动判断" in net_diag.describe("probe_error")


def test_bridge_timeout_message_has_url_and_guidance():
    from dandanzhushou.core.automation import net_diag
    msg = net_diag.bridge_timeout_message("https://store.steampowered.com/about/")
    assert "网页操作超时" in msg
    assert "store.steampowered.com" in msg
    assert "本机浏览器" in msg


# ---------------------------------------------------------------------------
# 填表 / 点击 / 提取 / 截图
# ---------------------------------------------------------------------------
_FORM_HTML = (
    '<!doctype html><html><head><meta charset="utf-8"></head><body>'
    '<input id="kw">'
    '<button id="go" onclick="document.title=\'CLICKED\'">go</button>'
    '<p id="out">初始文本</p>'
    '<a id="link" href="https://example.com/x">链接</a>'
    '</body></html>'
)


def test_fill_sets_input_value(web):
    web._open(_data_url(_FORM_HTML))
    assert "已填写" in web._fill("#kw", "笔记本电脑")
    assert web._run_js("document.querySelector('#kw').value") == "笔记本电脑"


def test_fill_missing_selector_raises(web):
    web._open(_data_url(_FORM_HTML))
    with pytest.raises(RuntimeError, match="元素未找到"):
        web._fill("#nope", "x")


def test_click_invokes_handler(web):
    web._open(_data_url(_FORM_HTML))
    assert "已点击" in web._click("#go")
    assert web._run_js("document.title") == "CLICKED"


def test_click_reports_final_url_after_navigation(web):
    """点击会跳转的链接后，结果必须带上最终网址。"""
    html = (
        '<!doctype html><html><head><meta charset="utf-8"></head><body>'
        '<a id="jump" href="#jumped">jump</a>'
        '</body></html>'
    )
    web._open(_data_url(html))
    msg = web._click("#jump")
    assert "已点击 #jump" in msg
    assert "已跳转" in msg and "#jumped" in msg


def test_click_without_navigation_reports_current_url(web):
    """不跳转的普通按钮也必须回报当前网址（用户随时知道所处页面）。"""
    web._open(_data_url(_FORM_HTML))
    msg = web._click("#go")
    assert "已点击 #go" in msg
    assert "当前网址：data:text/html" in msg


def test_click_missing_selector_raises(web):
    web._open(_data_url(_FORM_HTML))
    with pytest.raises(RuntimeError, match="未找到可点击元素"):
        web._click("#nope")


def test_extract_text_and_attr(web):
    web._open(_data_url(_FORM_HTML))
    assert "初始文本" in web._extract("#out", "", "")
    assert "https://example.com/x" in web._extract("#link", "href", "")


def test_screenshot_writes_png(web, tmp_path):
    web._open(_data_url("<title>图</title><h1>截图</h1>"))
    out = tmp_path / "shot.png"
    msg = web._screenshot(str(out))
    assert out.is_file() and out.stat().st_size > 1000
    assert "截图已保存" in msg


# ---------------------------------------------------------------------------
# web_search：一步直开搜索结果页（URL 由站点事实表构造，不联网实测）
# ---------------------------------------------------------------------------
def test_web_search_opens_bilibili_results(web, monkeypatch):
    opened = {}
    monkeypatch.setattr(web, "_open", lambda url: opened.setdefault("u", url) or "已打开")
    msg = web._search("猫咪视频", "bilibili")
    assert opened["u"] == ("https://search.bilibili.com/all"
                           "?keyword=%E7%8C%AB%E5%92%AA%E8%A7%86%E9%A2%91")
    assert "bilibili" in msg and "猫咪视频" in msg


def test_web_search_chinese_alias_and_default(web, monkeypatch):
    opened = []
    monkeypatch.setattr(web, "_open", lambda url: opened.append(url) or "ok")
    web._search("测试", "B站")          # 中文别名归一
    assert opened[-1].startswith("https://search.bilibili.com/")
    web._search("测试", "")             # 留空走默认（必应 · Edge 内置）
    assert opened[-1].startswith("https://cn.bing.com/search?q=")


def test_web_search_empty_query_raises(web):
    with pytest.raises(ValueError, match="关键词不能为空"):
        web._search("   ", "baidu")


def test_web_search_via_execute_step(web, monkeypatch):
    from dandanzhushou.core import Step
    opened = {}
    monkeypatch.setattr(web, "_open", lambda url: opened.setdefault("u", url) or "ok")
    web.execute(Step("web_search", {"query": "rust", "site": "bing"}))
    assert opened["u"] == "https://cn.bing.com/search?q=rust"


def test_search_open_result_rejects_non_number(web, monkeypatch):
    monkeypatch.setattr(web, "_open", lambda url: "ok")
    with pytest.raises(ValueError, match="必须是数字或 ai"):
        web._search("q", "bing", "abc")


def test_search_open_ai_defers_to_exec_engine(web, monkeypatch):
    monkeypatch.setattr(web, "_open", lambda url: "ok")
    with pytest.raises(RuntimeError, match="候选选择"):
        web._search("q", "bing", "ai")


# ---------------------------------------------------------------------------
# 结果链接提取：按「标题标签里的可见链接」结构判定，不依赖站点关键词
# ---------------------------------------------------------------------------
def test_result_links_extracts_title_links_generically(web):
    html = (
        '<!doctype html><html><head><meta charset="utf-8"></head><body>'
        '<h2><a href="https://mirror.example/a">镜像 A</a></h2>'
        '<h3><a href="https://mirror.example/a">镜像 A（重复）</a></h3>'
        '<h3><a href="javascript:void(0)">不是真链接</a></h3>'
        '<p><a href="https://nav.example/x">普通正文链接</a></p>'
        '</body></html>'
    )
    web._open(_data_url(html))
    assert web._result_links(timeout_ms=200, min_links=1) == [
        {"text": "镜像 A", "href": "https://mirror.example/a",
         "promoted": False}]


def test_result_links_marks_promoted_entries(web):
    html = (
        '<!doctype html><html><head><meta charset="utf-8"></head><body>'
        '<div><span>广告</span>'
        '<h3><a href="https://ad.example/x">目标站 - 官方推荐</a></h3></div>'
        '<div><h3><a href="https://mirror.example/real">目标站 镜像</a></h3></div>'
        '</body></html>'
    )
    web._open(_data_url(html))
    links = web._result_links(timeout_ms=300, min_links=2)
    flags = {l["href"]: l["promoted"] for l in links}
    assert flags["https://ad.example/x"] is True
    assert flags["https://mirror.example/real"] is False


def test_promoted_mark_does_not_leak_from_page_body(web):
    html = (
        '<!doctype html><html><head><meta charset="utf-8"></head><body>'
        '<p>本页面接受广告投放，商务合作请联系我们。</p>'
        '<div><h3><a href="https://mirror.example/a">结果 A</a></h3></div>'
        '<div><h3><a href="https://mirror.example/b">结果 B</a></h3></div>'
        '</body></html>'
    )
    web._open(_data_url(html))
    links = web._result_links(timeout_ms=300, min_links=2)
    assert links and all(not l["promoted"] for l in links)


def test_result_links_waits_for_async_results(web):
    """结果页多是异步渲染：刚加载完时抽不到链接，必须轮询等待。"""
    html = (
        '<!doctype html><html><head><meta charset="utf-8"></head><body>'
        '<div id="box"></div>'
        '<script>setTimeout(function(){'
        'document.getElementById("box").innerHTML ='
        '"<h2><a href=\\"https://mirror.example/async1\\">镜像一</a></h2>"'
        ' + "<h3><a href=\\"https://mirror.example/async2\\">镜像二</a></h3>";'
        '},700);</script></body></html>'
    )
    web._open(_data_url(html))
    links = web._result_links(timeout_ms=4000, min_links=2)
    assert [l["href"] for l in links] == [
        "https://mirror.example/async1", "https://mirror.example/async2"]


def test_result_links_skips_invisible_and_honors_limit(web):
    html = (
        '<!doctype html><html><head><meta charset="utf-8"></head><body>'
        '<h2><a href="https://mirror.example/1">一</a></h2>'
        '<h2 style="display:none"><a href="https://mirror.example/hidden">隐藏</a></h2>'
        '<h2><a href="https://mirror.example/2">二</a></h2>'
        '<h2><a href="https://mirror.example/3">三</a></h2>'
        '</body></html>'
    )
    web._open(_data_url(html))
    links = web._result_links(limit=2, timeout_ms=200, min_links=2)
    assert [l["href"] for l in links] == [
        "https://mirror.example/1", "https://mirror.example/2"]


# ---------------------------------------------------------------------------
# execute_dict 内部步骤
# ---------------------------------------------------------------------------
def test_execute_dict_collect_returns_candidates(web, monkeypatch):
    opened = []
    monkeypatch.setattr(web, "_open",
                        lambda url: opened.append(url) or "搜索页已打开")
    monkeypatch.setattr(web, "_result_links", lambda limit=10: [
        {"text": "镜像 A", "href": "https://mirror.example/a"}][:limit])
    result = web.execute_dict({"type": "web_search",
                               "params": {"query": "q", "site": "bing",
                                          "collect": "3"}})
    assert result["ok"] is True
    assert result["candidates"] == [
        {"text": "镜像 A", "href": "https://mirror.example/a"}]
    assert "搜索「q」" in result["message"]
    assert len(opened) == 1 and opened[0].startswith("https://cn.bing.com/")


def test_execute_dict_collect_without_query_fails(web):
    result = web.execute_dict({"type": "web_search",
                               "params": {"query": "", "collect": "3"}})
    assert result["ok"] is False
    assert "关键词不能为空" in result["message"]


def test_execute_dict_result_click_uses_real_link(web, monkeypatch):
    """web_result_click：按序号在结果页里点击真实链接元素。"""
    web._browser = _FakeBrowser("https://search.example/s?q=x", "结果页")
    scripts: list[str] = []

    def _run(script):
        scripts.append(script)
        if "cand.push" in script:
            return {"ok": False}       # 页面上没有「继续访问」按钮
        return {"ok": True, "count": 3,
                "href": "https://mirror.example/b"}

    monkeypatch.setattr(web, "_run_js_object", _run)
    monkeypatch.setattr(web, "_settle_url",
                        lambda before, timeout_ms=1500: before)
    opened = []
    monkeypatch.setattr(web, "_open",
                        lambda url: opened.append(url) or "已打开")
    result = web.execute_dict({"type": "web_result_click",
                               "params": {"index": "2"}})
    assert result["ok"] is True, result["message"]
    assert opened == ["https://mirror.example/b"]
    assert "第 2 条" in result["message"]
    assert "const i=2-1;" in scripts[0]
    assert "h1 a[href],h2 a[href],h3 a[href]" in scripts[0]


def test_execute_dict_result_click_out_of_range_fails(web, monkeypatch):
    web._browser = _FakeBrowser("https://search.example/s?q=x", "结果页")
    monkeypatch.setattr(web, "_run_js_object",
                        lambda script: {"ok": False, "count": 1})
    result = web.execute_dict({"type": "web_result_click",
                               "params": {"index": "9"}})
    assert result["ok"] is False
    assert "没有第 9 条" in result["message"]


def _stub_result_click(web, monkeypatch, *, href="https://mirror.example/",
                       count=3, browser=None):
    """把 _click_result 的页面/脚本依赖全部替身化，返回记录容器。"""
    rec = {"scripts": [], "waited": [], "opened": [], "settled": []}
    monkeypatch.setattr(web, "_require_page", lambda: None)
    web._browser = browser or _FakeBrowser("https://search.example/s?q=x", "结果页")

    def _run(script):
        rec["scripts"].append(script)
        if "cand.push" in script:
            return {"ok": False}       # 页面上没有「继续访问」按钮
        return {"ok": True, "count": count, "href": href}

    monkeypatch.setattr(web, "_run_js_object", _run)
    monkeypatch.setattr(
        web, "_settle_url",
        lambda before, timeout_ms=1500: rec["settled"].append(before) or before)
    monkeypatch.setattr(web, "_wait_load",
                        lambda timeout_ms=8000: rec["waited"].append(timeout_ms))
    monkeypatch.setattr(web, "_open",
                        lambda url: rec["opened"].append(url) or "已打开")
    return rec


def test_click_result_follows_navigation_and_reports_landed_page(web,
                                                                 monkeypatch):
    """点击后主视图跳转：有界等待加载完成，回报落地网址与页面标题。"""
    rec = _stub_result_click(
        web, monkeypatch,
        browser=_FakeBrowser("https://search.example/s", "镜像站首页"))
    monkeypatch.setattr(web, "_settle_url",
                        lambda before, timeout_ms=1500:
                        "https://mirror.example/")

    msg = web._click_result(1)

    assert "已点击第 1 条搜索结果并跳转到：https://mirror.example/" in msg
    assert "镜像站首页" in msg
    assert rec["waited"] == [8000]          # 跳转后有界等加载
    assert rec["opened"] == []              # 主视图已跳转，不走兜底导航


def test_click_result_new_tab_falls_back_to_same_window_open(web, monkeypatch):
    """target=_blank 等主视图不跟随：退回同窗口打开该链接，且不等加载。"""
    rec = _stub_result_click(web, monkeypatch,
                             href="https://mirror.example/b")
    msg = web._click_result(2)

    assert rec["opened"] == ["https://mirror.example/b"]
    assert rec["waited"] == []              # 未跳转，不触发 _wait_load
    assert "主窗口未跟随跳转" in msg
    assert "同一窗口打开" in msg
    assert rec["settled"] == ["https://search.example/s?q=x"]


def test_click_result_index_zero_clamped_to_first(web, monkeypatch):
    rec = _stub_result_click(web, monkeypatch)
    result = web.execute_dict({"type": "web_result_click",
                               "params": {"index": "0"}})
    assert result["ok"] is True
    assert "const i=1-1;" in rec["scripts"][0]


def test_click_result_returns_to_results_page_before_next_candidate(web, monkeypatch):
    """点开上一条候选后页面已离开结果页：点下一条前必须先回到结果页。"""
    rec = _stub_result_click(
        web, monkeypatch,
        browser=_FakeBrowser("https://mirror-a.example/", "已打开的镜像"))
    web._search_page_url = "https://search.example/s?q=x"

    def _open(url):
        rec["opened"].append(url)
        web._browser = _FakeBrowser(url, "结果页")     # 模拟回到结果页
        return "已打开"

    monkeypatch.setattr(web, "_open", _open)

    web._click_result(2)

    assert rec["opened"][0] == "https://search.example/s?q=x"
    assert rec["settled"] == ["https://search.example/s?q=x"]
    assert "const i=2-1;" in rec["scripts"][0]


def test_click_result_does_not_reopen_when_still_on_results(web, monkeypatch):
    """已经在结果页时不重复导航，避免每次点击都多等一次加载。"""
    rec = _stub_result_click(
        web, monkeypatch,
        browser=_FakeBrowser("https://search.example/s?q=x", "结果页"))
    web._search_page_url = "https://search.example/s?q=x"
    web._click_result(1)

    assert rec["opened"] == ["https://mirror.example/"]
    assert rec["settled"] == ["https://search.example/s?q=x"]


def test_click_result_recovers_browser_after_previous_open_failed(web, monkeypatch):
    """上一条候选打开失败（浏览器被停/重建）后，剩余候选必须先回结果页。"""
    web._search_page_url = "https://search.example/s?q=x"
    web._browser = None
    rec = {"scripts": [], "opened": [], "settled": []}
    monkeypatch.setattr(web, "_require_page", lambda: None)

    def _open(url):
        rec["opened"].append(url)
        web._browser = _FakeBrowser(url, "结果页")
        return "已打开"

    monkeypatch.setattr(web, "_open", _open)
    monkeypatch.setattr(
        web, "_run_js_object",
        lambda script: rec["scripts"].append(script) or
        {"ok": True, "count": 3, "href": "https://mirror.example/"})
    monkeypatch.setattr(
        web, "_settle_url",
        lambda before, timeout_ms=1500: rec["settled"].append(before) or before)
    monkeypatch.setattr(web, "_wait_load", lambda timeout_ms=8000: None)

    web._click_result(1)

    assert rec["opened"][0] == "https://search.example/s?q=x"
    assert "const i=1-1;" in rec["scripts"][0]


def test_click_result_without_page_reports_error(web):
    """尚未打开任何页面时点结果链接：如实失败，绝不静默成功。"""
    result = web.execute_dict({"type": "web_result_click",
                               "params": {"index": "1"}})
    assert result["ok"] is False
    assert result["message"]


def test_click_result_uses_same_selector_rules_as_result_links(web, monkeypatch):
    rec = _stub_result_click(web, monkeypatch)
    web._click_result(1)
    script = rec["scripts"][0]
    assert "h1 a[href],h2 a[href],h3 a[href]" in script
    assert "getBoundingClientRect" in script      # 可见性
    assert "seen.has(h)" in script                # 按 href 去重
    assert "scrollIntoView" in script             # 点击前先滚动到可见
    assert "setTimeout(function(){try{el.click();" in script


def test_wait_load_returns_immediately_when_not_loading(web):
    web._browser = _FakeBrowser("https://x.example/", loading=False)
    assert web._wait_load(50) is None


def test_wait_load_without_page_is_noop(web):
    assert web._wait_load(10) is None


def test_click_result_real_dom_clicks_intended_element(web, monkeypatch):
    """真 DOM：脚本必须点到第 N 个真实链接元素（用 onclick 标记验证）。"""
    web._open(_data_url(
        '<title>结果页</title><body>'
        '<h3><a href="http://127.0.0.1:9/a" '
        "onclick=\"document.title='c1'\">条目一</a></h3>"
        '<h3><a href="http://127.0.0.1:9/b" '
        "onclick=\"document.title='c2'\">条目二</a></h3>"
        "</body>"))
    monkeypatch.setattr(web, "_settle_url",
                        lambda before, timeout_ms=1500: before)
    monkeypatch.setattr(web, "_open", lambda url: "已打开")
    monkeypatch.setattr(web, "_wait_load", lambda timeout_ms=8000: None)
    result = web.execute_dict({"type": "web_result_click",
                               "params": {"index": "2"}})
    assert result["ok"] is True, result["message"]
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and web._browser.title() != "c2":
        web._wait_ms(100)
    assert web._browser.title() == "c2"
    web._wait_ms(700)  # 等点击触发的回环导航失败完，避免影响后续用例


# ---------------------------------------------------------------------------
# 页面摘要 / 滚动阅读 / 页内链接跟进
# ---------------------------------------------------------------------------
def test_execute_dict_page_digest_returns_title_and_text(web):
    """内部步骤 page_digest：结构化解析——标题层级、正文、表单/密码框计数。"""
    web._open(_data_url(
        "<title>镜像首页</title><body><h1>镜像服务</h1>"
        "<h2>配置方法</h2>"
        "<p>这里是镜像源与配置命令说明</p>"
        "<form><input name='u'><input type='password' name='p'></form>"
        "</body>"))
    result = web.execute_dict({"type": "web_page_digest",
                               "params": {"chars": "500"}})
    assert result["ok"] is True
    assert result["title"] == "镜像首页"
    assert "配置命令" in result["text"]
    assert result["heads"][:2] == ["镜像服务", "配置方法"]
    assert result["forms"] == 1
    assert result["passwords"] == 1
    assert result["iframes"] == 0


def test_page_digest_scrolls_and_returns_page_links(web):
    """滚到底再取正文，并回传页内可点击链接（供 AI 决定跟进入哪一条）。"""
    body = ("<h1>镜像汇总</h1>" +
            "".join(f"<p>第{i}段：镜像说明</p>" for i in range(120)) +
            "<a href='https://mirror.example/'>真实镜像入口</a>"
            "<a href='https://ad.example/'>广告</a>")
    web._open(_data_url(f"<title>汇总</title><body>{body}</body>"))
    result = web.execute_dict({"type": "web_page_digest",
                               "params": {"chars": "6000", "scroll": "1"}})
    assert result["ok"] is True
    assert result["scrolled"] >= 1              # 确实执行了向下滚动
    assert "第119段" in result["text"]          # 整篇正文都读到了
    hrefs = [x["href"] for x in result["links"]]
    assert "https://mirror.example/" in hrefs
    assert "https://ad.example/" in hrefs


def test_click_page_link_uses_same_visible_link_order(web, monkeypatch):
    """页内链接点击：不跟随跳转时同窗打开对应链接。"""
    web._open(_data_url(
        "<title>导航</title><body><a href='http://127.0.0.1:9/a'>A</a>"
        "<a href='http://127.0.0.1:9/b'>B</a></body>"))
    rec = {"opened": [], "settled": []}
    monkeypatch.setattr(web, "_settle_url",
                        lambda before: rec["settled"].append(before) or "")
    monkeypatch.setattr(web, "_open",
                        lambda url: rec["opened"].append(url) or "ok")
    msg = web._click_page_link(2)
    assert rec["opened"] == ["http://127.0.0.1:9/b"]
    assert "第 2 条" in msg
    web._wait_ms(700)  # 等延迟点击触发的回环导航失败完，避免影响后续用例


def test_click_page_link_opens_text_url_directly(web, monkeypatch):
    """镜像站常把入口写成纯文本网址：直接打开，不要求可点击。"""
    web._open(_data_url("<title>说明</title><body>入口：https://x.example/</body>"))
    rec = {"opened": []}
    monkeypatch.setattr(web, "_open",
                        lambda url: rec["opened"].append(url) or "ok")
    msg = web._click_page_link(1, "https://x.example/", "text_url")
    assert rec["opened"] == ["https://x.example/"]
    assert "直接打开" in msg


# ---------------------------------------------------------------------------
# 外链安全提示/中转页：自动取参数目标或点「继续访问」，不维护站点名单
# ---------------------------------------------------------------------------
def test_extract_redirect_target_variants():
    from dandanzhushou.core.automation.web_ops import (
        extract_redirect_target as f)
    assert f("https://link.example.cn/?target="
             "https%3A%2F%2Freal-mirror.example%2F"
             ) == "https://real-mirror.example/"
    assert f("https://link.example.cn/?target=" + quote(quote(
        "https://real-mirror.example/"))) == "https://real-mirror.example/"
    assert f("https://jump.example.cn/?url=https://x.example/"
             ) == "https://x.example/"
    assert f("https://jump.example.cn/?u=https%3A%2F%2Fx.example%2Fa"
             ) == "https://x.example/a"
    assert f("https://link.example.cn/?target=javascript:alert(1)") == ""
    assert f("https://link.example.cn/?a=1") == ""
    assert f("https://m.example/?target=https%3A%2F%2Fm.example%2Fx") == ""
    assert f("https://blog.example.com/post/1") == ""
    assert f("data:text/html,<h1>x</h1>") == ""


def test_pass_safety_interstitial_follows_redirect_param(web, monkeypatch):
    """落在带 target 参数的薄提示页：直接取出真实目标打开。"""
    web._open(_data_url(
        "<title>提示</title><body>你即将离开，前往外部网站</body>"))
    interstitial = ("https://link.example.cn/?target="
                    "https%3A%2F%2Freal-mirror.example%2F")
    monkeypatch.setattr(web._browser, "current_url", lambda: interstitial)
    rec = {"opened": []}
    monkeypatch.setattr(web, "_open",
                        lambda url: rec["opened"].append(url) or "ok")
    note = web._pass_safety_interstitial()
    assert rec["opened"] == ["https://real-mirror.example/"]
    assert "安全提示页" in note and "real-mirror.example" in note


def test_pass_safety_interstitial_clicks_single_continue_button(web,
                                                                monkeypatch):
    """提示页 URL 没有参数时，自动点击页面上唯一的「继续访问」按钮。"""
    web._open(_data_url(
        "<title>安全提示</title><body>你即将离开本站，请注意账号安全。"
        "<a href='http://127.0.0.1:9/real-mirror'>继续访问</a></body>"))
    rec = {"opened": []}
    monkeypatch.setattr(web, "_settle_url", lambda before: "")
    monkeypatch.setattr(web, "_open",
                        lambda url: rec["opened"].append(url) or "ok")
    note = web._pass_safety_interstitial()
    assert rec["opened"] == ["http://127.0.0.1:9/real-mirror"]
    assert "安全提示页" in note
    web._wait_ms(700)  # 等延迟点击的回环导航失败完


def test_pass_safety_interstitial_leaves_normal_pages_alone(web, monkeypatch):
    """正常页面（长正文/无「继续访问」单按钮）绝不动它，防止误点。"""
    web._open(_data_url(
        "<title>镜像站首页</title><body>" + "镜像服务介绍与使用说明 " * 60 +
        "<a href='https://a.example/'>继续阅读</a>"
        "<a href='https://b.example/'>下载客户端</a></body>"))

    def _forbidden(url):
        raise AssertionError(f"不应再导航：{url}")

    monkeypatch.setattr(web, "_open", _forbidden)
    assert web._pass_safety_interstitial() == ""


def test_pass_safety_interstitial_ignores_param_on_full_article(web,
                                                                monkeypatch):
    """正文充实的页面即使带同名参数也不误判（论坛帖 ?url= 之类）。"""
    web._open(_data_url(
        "<title>文章</title><body>" + "镜像站使用教程与评测 " * 60 + "</body>"))
    monkeypatch.setattr(
        web._browser, "current_url",
        lambda: "https://blog.example.com/post?url=https://x.example/")

    def _forbidden(url):
        raise AssertionError(f"不应再导航：{url}")

    monkeypatch.setattr(web, "_open", _forbidden)
    assert web._pass_safety_interstitial() == ""


def test_click_page_link_auto_passes_interstitial(web, monkeypatch):
    """跟进页内链接落在中转提示页时自动通过，步骤消息带「已自动通过」说明。"""
    web._open(_data_url(
        "<title>文章</title><body>"
        "<a href='http://127.0.0.1:9/?target="
        "https%3A%2F%2Freal-mirror.example%2F'>入口</a></body>"))
    interstitial = ("http://127.0.0.1:9/?target="
                    "https%3A%2F%2Freal-mirror.example%2F")
    real_url = web._browser.current_url()
    state = {"calls": 0}

    def _url():
        """第一次是点击前基准；之后页面「已落在提示页」。"""
        state["calls"] += 1
        return real_url if state["calls"] == 1 else interstitial

    monkeypatch.setattr(web._browser, "current_url", _url)
    rec = {"opened": []}
    monkeypatch.setattr(web, "_settle_url", lambda before: interstitial)
    monkeypatch.setattr(web, "_open",
                        lambda url: rec["opened"].append(url) or "ok")
    msg = web._click_page_link(1)
    assert rec["opened"] == ["https://real-mirror.example/"], msg
    assert "安全提示页" in msg
    web._wait_ms(700)  # 等延迟点击的回环导航失败完


# ---------------------------------------------------------------------------
# 窗口行为：首次打开才显示、静默模式不弹窗
# ---------------------------------------------------------------------------
def test_first_open_shows_window_and_later_navigation_does_not(web, monkeypatch):
    calls = {"show": 0}

    def _show(_self):
        calls["show"] += 1
        _self._visible = True

    monkeypatch.setattr(wv2_browser.WebView2Browser, "show", _show)
    web._open(_data_url("<title>A</title><h1>a</h1>"))
    assert calls["show"] == 1
    web._open(_data_url("<title>B</title><h1>b</h1>"))
    assert calls["show"] == 1  # 二次导航不再抢焦点


def test_silent_mode_hides_window(web, monkeypatch):
    hidden = {"n": 0}
    monkeypatch.setattr(wv2_browser.WebView2Browser, "hide",
                        lambda _self: hidden.__setitem__("n", hidden["n"] + 1))
    web.execute_dict({"type": "web_set_silent", "params": {"silent": "1"}})
    web._open(_data_url("<title>A</title>"))
    assert web._silent is True
    assert hidden["n"] == 1


def test_interpret_address_url_vs_search():
    assert wv2_browser.interpret_address("https://a.example/x") == \
        "https://a.example/x"
    assert wv2_browser.interpret_address("a.example/x") == "https://a.example/x"
    assert wv2_browser.interpret_address("猫咪 视频").startswith(
        "https://cn.bing.com/search?q=")
    assert wv2_browser.interpret_address("   ") == ""


# ---------------------------------------------------------------------------
# 下载：同一页面会话只接受第一个
# ---------------------------------------------------------------------------
class _FakeDownloadOp:
    def __init__(self, uri: str) -> None:
        self.Uri = uri
        self.StateChanged = None


class _FakeDownloadArgs:
    def __init__(self, uri: str) -> None:
        self.DownloadOperation = _FakeDownloadOp(uri)
        self.Cancel = False
        self.ResultFilePath = ""
        self.Handled = False


def _fake_download_state():
    from types import SimpleNamespace
    return SimpleNamespace(Completed=2, Interrupted=3)


def test_download_guard_accepts_first_then_cancels_second(tmp_path, monkeypatch):
    """同一页面会话只接受第一个下载，后续自动取消（用户明确要求）。"""
    b = wv2_browser.WebView2Browser(tmp_path / "profile")
    b._ns = {"DownloadState": _fake_download_state()}
    notices: list[str] = []
    b._notice = lambda text: notices.append(text)
    monkeypatch.setattr(wv2_browser, "default_download_dir",
                        lambda: str(tmp_path))

    first = _FakeDownloadArgs("https://example.com/files/a.zip?x=1")
    b._on_download(None, first)
    assert first.Cancel is False
    assert first.ResultFilePath.endswith("a.zip")
    assert Path(first.ResultFilePath).parent == tmp_path

    second = _FakeDownloadArgs("https://example.com/files/b.zip")
    b._on_download(None, second)
    assert second.Cancel is True
    assert any("不再下载" in n for n in notices)


def test_download_guard_resets_on_new_page_session(tmp_path, monkeypatch):
    b = wv2_browser.WebView2Browser(tmp_path / "profile")
    b._ns = {"DownloadState": _fake_download_state()}
    b._notice = lambda text: None
    monkeypatch.setattr(wv2_browser, "default_download_dir",
                        lambda: str(tmp_path))
    first = _FakeDownloadArgs("https://example.com/a.zip")
    b._on_download(None, first)
    b.reset_download_guard()
    second = _FakeDownloadArgs("https://example.com/b.zip")
    b._on_download(None, second)
    assert second.Cancel is False


def test_safe_filename_strips_query_and_illegal_chars():
    assert wv2_browser._safe_filename(
        "https://x.example/f/a%20b.zip?token=1") == "a b.zip"
    assert wv2_browser._safe_filename(
        "https://x.example/f/a:b|.zip") == "a_b_.zip"
    assert wv2_browser._safe_filename("https://x.example/") == "download"
