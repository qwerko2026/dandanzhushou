# -*- coding: utf-8 -*-
"""站点知识护栏测试（从旧规则引擎中保留下来的事实映射）。"""
from dandanzhushou.ai import site_knowledge as sk


def test_chinese_names_map_to_official_sites():
    assert sk.match_known_site("启动 豆包官网") == "https://www.doubao.com"
    assert sk.match_known_site("打开知乎网站") == "https://www.zhihu.com"
    assert sk.match_known_site("帮我打开哔哩哔哩") == "https://www.bilibili.com"
    assert sk.match_known_site("去b站看视频") == "https://www.bilibili.com"
    assert sk.match_known_site("打开支付宝") == "https://www.alipay.com"


def test_longer_name_wins_over_prefix():
    # 「百度网盘」不能被「百度」抢匹配成百度首页
    assert sk.match_known_site("打开百度网盘") == "https://pan.baidu.com"
    assert sk.match_known_site("百度一下") == "https://www.baidu.com"


def test_unknown_site_not_guessed():
    assert sk.match_known_site("打开一个稀奇古怪的火星生活官网") == ""
    assert sk.match_known_site("") == ""


def test_case_insensitive_ascii():
    assert sk.match_known_site("打开 GITHUB") == "https://github.com"
    assert sk.match_known_site("youtube 视频") == "https://www.youtube.com"


def test_steam_download_maps_to_official_about_page():
    # 2026-10-07「帮我下载STEAM」故障：下载软件场景直接给官网下载页，
    # 避免第三方下载站；大小写不敏感
    assert sk.match_known_site("帮我下载 STEAM") == (
        "https://store.steampowered.com/about/")
    assert sk.matched_site_urls("帮我下载steam") == {
        "https://store.steampowered.com/about/"}
    # 不得误抢 stackoverflow（同 s-t 开头的另一条记录）
    assert sk.match_known_site("打开 stackoverflow") == (
        "https://stackoverflow.com")


def test_site_table_is_deterministic():
    sites = {name for name, _ in sk.KNOWN_SITES}
    assert len(sites) == len(sk.KNOWN_SITES)  # 名称无重复
    assert all(url.startswith("https://") for _, url in sk.KNOWN_SITES)


# ---------------------------------------------------------------------------
# web_search：站内搜索结果页 URL 的确定性构造
# ---------------------------------------------------------------------------
def test_search_site_aliases_normalize():
    assert sk.normalize_search_site("bilibili") == "bilibili"
    assert sk.normalize_search_site("B站") == "bilibili"
    assert sk.normalize_search_site("哔哩哔哩") == "bilibili"
    assert sk.normalize_search_site("知乎") == "zhihu"
    assert sk.normalize_search_site("JD") == "jd"


def test_search_site_default_when_blank_or_unknown():
    assert sk.normalize_search_site("") == sk.DEFAULT_SEARCH_KEY
    assert sk.normalize_search_site("某个不存在的站") == sk.DEFAULT_SEARCH_KEY


def test_build_search_url_uses_real_endpoints():
    url = sk.build_search_url("猫咪视频", "bilibili")
    assert url.startswith("https://search.bilibili.com/all?keyword=")
    assert "%E7%8C%AB" in url  # 「猫」的 UTF-8 百分号编码
    assert sk.build_search_url("python", "zhihu").startswith(
        "https://www.zhihu.com/search?type=content&q=")
    assert sk.build_search_url("耳机", "jd").startswith(
        "https://search.jd.com/Search?keyword=")


def test_build_search_url_blank_site_falls_back_to_default():
    url = sk.build_search_url("今天天气", "")
    assert url.startswith("https://cn.bing.com/search?q=")
    assert "今天天气" not in url  # 中文必须被编码，不能裸放在 URL 里


def test_build_search_url_keeps_ascii_query():
    assert sk.build_search_url("rust async", "bing") == \
        "https://cn.bing.com/search?q=rust%20async"


# ---------------------------------------------------------------------------
# 平台归属事实护栏辅助函数
# ---------------------------------------------------------------------------
def test_explicit_search_site_blank_vs_recognized():
    assert sk.explicit_search_site("") == ""
    assert sk.explicit_search_site("某个乱写的站名") == ""
    assert sk.explicit_search_site("B站") == "bilibili"
    assert sk.explicit_search_site("淘宝") == "taobao"


def test_find_search_sites_in_text():
    # 唯一命中：可确定性纠偏
    assert sk.find_search_sites_in_text("在哔哩哔哩搜猫片") == {"bilibili"}
    # 支付宝没有站内搜索模板：不命中（由 KNOWN_SITES 层走通用搜索纠偏）
    assert sk.find_search_sites_in_text("搜支付宝的活动") == set()
    # 同时提到两个平台=歧义，不参与纠偏
    assert sk.find_search_sites_in_text("京东和淘宝哪个好") == {"jd", "taobao"}
    assert sk.find_search_sites_in_text("") == set()


def test_matched_site_urls_single_and_empty():
    # 唯一明确提到一个已知站点：给该官网 URL（空决策兜底据此行动）
    urls = sk.matched_site_urls("帮我打开支付宝网站报名智能体涌现奖")
    assert urls == {"https://www.alipay.com"}
    # 没提到任何已知站点：空集合（兜底不猜，维持 clarify）
    assert sk.matched_site_urls("帮我新建一个文件夹") == set()
    assert sk.matched_site_urls("") == set()


def test_matched_site_urls_multiple_sites_is_ambiguous():
    # 一次提到多个不同站点：集合大小 >1，兜底必须放弃（宁可不做也不瞎选）
    urls = sk.matched_site_urls("对比一下淘宝京东拼多多")
    assert len(urls) >= 2
    assert "https://www.taobao.com" in urls
    # 长名吞短名：「百度网盘」中的「百度」不算独立站点
    assert sk.matched_site_urls("打开百度网盘网站") == {
        "https://pan.baidu.com"}
    assert sk.matched_site_urls("用网易云音乐放歌") == {
        "https://music.163.com"}
    # 同 URL 别名（哔哩哔哩/b站）去重
    assert sk.matched_site_urls("打开哔哩哔哩也就是b站") == {
        "https://www.bilibili.com"}
