# -*- coding: utf-8 -*-
"""镜像可信度评估（ai.trust）测试：全部离线，证书握手用桩替代。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("APPDATA", str(Path.cwd() / ".testappdata"))

from dandanzhushou.ai import trust  # noqa: E402


def _good_cert(host, port=443, timeout=3.0):
    return {"ok": True, "days_left": 300}


def _digest(**kw):
    base = {"title": "镜像站首页", "text": "镜像源与配置说明 " * 30,
            "heads": ["镜像站"], "forms": 0, "passwords": 0, "iframes": 0}
    base.update(kw)
    return base


def test_clean_https_mirror_scores_high():
    r = trust.evaluate("https://mirrors.example.org/arch/",
                       _digest(text="archlinux 镜像源 " * 30,
                               title="archlinux 镜像"),
                       target="https://archlinux.org/",
                       cert_fetcher=_good_cert)
    assert r.level == "高" and not r.blocked and r.score >= 75


def test_plain_http_is_heavily_penalized():
    r = trust.evaluate("http://mirror.example.com/", _digest(),
                       target="https://example.com/",
                       cert_fetcher=_good_cert)
    assert any("未加密" in x for x in r.reasons)
    assert r.level in ("低", "中")  # 无证书分，达不到「高」
    assert r.level != "高"


def test_expired_cert_is_blocked():
    r = trust.evaluate("https://m.example.com/", _digest(),
                       cert_fetcher=lambda *a, **k: {"ok": False,
                                                     "reason": "证书已过期"})
    assert r.blocked and r.level == "风险"
    assert any("证书已过期" in x for x in r.reasons)


def test_hostname_mismatch_cert_is_blocked():
    r = trust.evaluate("https://m.example.com/", _digest(),
                       cert_fetcher=lambda *a, **k: {
                           "ok": False, "reason": "证书与域名不匹配"})
    assert r.blocked


def test_unreachable_cert_lowers_score_but_not_blocked():
    """握手失败（站点不可达/被 reset）：降分但不硬封——页面可能已被代理打开。"""
    r = trust.evaluate("https://mirrors.example.org/", _digest(),
                       target="https://example.org/",
                       cert_fetcher=lambda *a, **k: {
                           "ok": False, "reason": "无法完成证书校验（timeout）"})
    assert not r.blocked
    assert r.score < 75


def test_risky_tld_and_punycode_penalized():
    r = trust.evaluate("https://xn--mirror-8q4e.tk/", _digest(),
                       cert_fetcher=_good_cert)
    assert any("punycode" in x for x in r.reasons)
    assert any(".tk" in x for x in r.reasons)


def test_ip_literal_host_penalized():
    r = trust.evaluate("https://45.133.20.8/mirror/", _digest(),
                       cert_fetcher=_good_cert)
    assert any("裸 IP" in x for x in r.reasons)


def test_password_form_is_flagged_but_not_hard_blocked():
    """密码框只降权、不硬封，是否可信交给 AI 判断。

    实测两次误杀：①CSDN/腾讯云的镜像汇总文章都带站点登录框；②真正的
    GitHub 镜像 bgithub.xyz 也带登录框。一刀切「索要密码=高危」会把正常
    入口全部拦掉；传输层证书问题仍是不可绕过的安全底线。
    """
    r = trust.evaluate("https://mirror.example.com/login",
                       _digest(passwords=1), cert_fetcher=_good_cert)
    assert not r.blocked
    assert any("密码输入框" in x for x in r.reasons)
    assert r.level != "风险"            # 不会被当成高危入口，但原因里保留提醒


def test_password_box_on_article_page_only_lowers_score():
    """正文充实的页面上的密码框只是站点登录框，不能直接判高危。

    实测：CSDN / 腾讯云 的镜像汇总文章都带站点登录框，旧规则把它们全部
    按「索要密码」拦掉，GitHub 镜像任务因此在可信度环节全军覆没。
    """
    r = trust.evaluate("https://blog.example.com/post/1",
                       _digest(passwords=1,
                               text="GitHub 镜像站汇总与使用说明 " * 40),
                       target="GitHub 镜像站", cert_fetcher=_good_cert)
    assert not r.blocked
    assert any("密码输入框" in x for x in r.reasons)


def test_parked_domain_page_penalized():
    r = trust.evaluate("https://mirror.example.com/",
                       _digest(title="domain for sale",
                               text="buy this domain now"),
                       cert_fetcher=_good_cert)
    assert any("停放" in x for x in r.reasons)


def test_content_consistency_uses_target_url_token():
    """内容一致性看「页面是否提到目标站点」：目标名从失败 URL 动态提取。"""
    on_topic = trust.evaluate("https://mirrors.example.org/",
                              _digest(title="debian 镜像",
                                      text="debian 源配置 " * 30),
                              target="https://www.debian.org/",
                              cert_fetcher=_good_cert)
    off_topic = trust.evaluate("https://mirrors.example.org/",
                               _digest(title="八卦新闻",
                                       text="娱乐资讯 " * 50),
                               target="https://www.debian.org/",
                               cert_fetcher=_good_cert)
    assert on_topic.score > off_topic.score
    assert any("未提及目标站点" in x for x in off_topic.reasons)
    # 内容不符的页面不许当可用入口：其他维度再好也压到「低」档
    assert off_topic.level in trust.REJECT_LEVELS


def test_query_target_uses_keywords_for_content_consistency():
    """目标为搜索词时也要做一致性判断：完全无关的页面必须判内容不符。"""
    related = trust.evaluate("https://mirror.example.org/", _digest(
        title="GitHub 镜像站", text="GitHub 加速镜像 " * 30, heads=[]),
        target="GitHub 镜像站", cert_fetcher=_good_cert)
    unrelated = trust.evaluate("https://trae.example.com/", _digest(
        title="AI 编程助手", text="智能编程工具 " * 30, heads=[]),
        target="GitHub 镜像站", cert_fetcher=_good_cert)
    assert related.score > unrelated.score
    assert unrelated.level in trust.REJECT_LEVELS


def test_target_terms_from_url_query_and_empty():
    """关键词来源：网址取主域片段，搜索词按空白/标点拆词，空目标不判。"""
    assert trust._target_terms("https://www.archlinux.org/") == ["archlinux"]
    assert trust._target_terms("GitHub 镜像站") == ["github", "镜像站"]
    assert trust._target_terms("GitHub，镜像站/可用") == [
        "github", "镜像站", "可用"]        # 中英文标点都要能拆
    assert trust._target_terms("") == []
    assert trust._target_terms("   ") == []


def test_any_query_keyword_keeps_page_on_topic():
    """多个查询词命中任意一个即算相关，不要求全部出现。"""
    r = trust.evaluate("https://list.example/", _digest(
        title="国内镜像站合集", text="这里汇总了可用的镜像站地址 " * 20,
        heads=[]), target="GitHub 镜像站", cert_fetcher=_good_cert)
    assert r.level in ("高", "中")
    assert not any("内容不符" in x for x in r.reasons)


def test_offline_dimensions_are_honestly_marked_not_scored():
    """域名历史/用户反馈离线不可验证：必须如实标注，绝不伪造分数。"""
    r = trust.evaluate("https://mirrors.example.org/", _digest(),
                       cert_fetcher=_good_cert)
    assert any("离线环境未验证" in x for x in r.reasons)


def test_score_is_clamped_and_levels_are_ordered():
    r = trust.evaluate("https://a.b.c.d.e.example.com/",
                       _digest(forms=5, iframes=3), cert_fetcher=_good_cert)
    assert 0 <= r.score <= 100
    assert trust.REJECT_LEVELS == frozenset({"低", "风险"})


def test_fetch_cert_info_signature_and_error_path():
    """真实握手函数：连不上的主机必须返回结构化失败而不是抛异常。"""
    info = trust.fetch_cert_info("127.0.0.1", port=9, timeout=0.5)
    assert info["ok"] is False
    assert "无法完成证书校验" in info["reason"]


def test_url_shape_score_orders_candidates_without_network():
    """无模型时的候选预排序：HTTPS 正常域名 > 明文/高风险后缀/裸 IP。"""
    assert trust.url_shape_score("https://mirrors.example.org/") == 20
    assert trust.url_shape_score("http://mirrors.example.org/") < 20
    assert trust.url_shape_score("https://mirror.tk/") < 20
    assert trust.url_shape_score("https://xn--fiq228c.example/") < 20
    assert trust.url_shape_score("http://1.2.3.4/") < 5
    assert trust.url_shape_score("not-a-url") == 0
