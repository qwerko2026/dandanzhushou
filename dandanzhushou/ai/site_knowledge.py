# -*- coding: utf-8 -*-
"""站点知识护栏：常见中文网站名 → 官方域名的确定性映射。

规则引擎移除后本表保留——它不是"意图理解"，而是给规划器（本地大脑/外部
AI）的输出做事实校验：模型把「淘宝」编成 https://t.ao/ 时纠正为官方域名，
把「豆包官网」误判成启动本地程序时拒绝整份计划。只收确定性高的站点，
匹配不到时宁可不猜。
"""
from __future__ import annotations

KNOWN_SITES: tuple[tuple[str, str], ...] = (
    ("微信网页版", "https://wx.qq.com"),
    ("stackoverflow", "https://stackoverflow.com"),
    ("steam", "https://store.steampowered.com/about/"),
    ("哔哩哔哩", "https://www.bilibili.com"),
    ("小红书", "https://www.xiaohongshu.com"),
    ("大众点评", "https://www.dianping.com"),
    ("高德地图", "https://www.amap.com"),
    ("百度网盘", "https://pan.baidu.com"),
    ("网易云音乐", "https://music.163.com"),
    ("百度贴吧", "https://tieba.baidu.com"),
    ("拼多多", "https://www.pinduoduo.com"),
    ("饿了么", "https://www.ele.me"),
    ("豆包", "https://www.doubao.com"),
    ("知乎", "https://www.zhihu.com"),
    ("支付宝", "https://www.alipay.com"),
    ("淘宝", "https://www.taobao.com"),
    ("天猫", "https://www.tmall.com"),
    ("京东", "https://www.jd.com"),
    ("抖音", "https://www.douyin.com"),
    ("快手", "https://www.kuaishou.com"),
    ("微博", "https://weibo.com"),
    ("美团", "https://www.meituan.com"),
    ("搜狐", "https://www.sohu.com"),
    ("新浪", "https://www.sina.com.cn"),
    ("腾讯网", "https://www.qq.com"),
    ("qq邮箱", "https://mail.qq.com"),
    ("b站", "https://www.bilibili.com"),
    ("百度", "https://www.baidu.com"),
    ("网易", "https://www.163.com"),
    ("必应", "https://cn.bing.com"),
    ("谷歌", "https://www.google.com"),
    ("youtube", "https://www.youtube.com"),
    ("github", "https://github.com"),
    ("csdn", "https://www.csdn.net"),
    ("掘金", "https://juejin.cn"),
    ("博客园", "https://www.cnblogs.com"),
)


def match_known_site(text: str) -> str:
    """按名称长度优先匹配，避免「百度」抢匹配「百度网盘」；未命中返回空串。"""
    low = text.lower()
    for name, url in sorted(KNOWN_SITES, key=lambda kv: -len(kv[0])):
        if name.lower() in low:
            return url
    return ""


# ---------------------------------------------------------------------------
# 站内搜索：确定性的「搜索结果页 URL」模板。
#
# 让小模型/外部 AI 用 web_open+web_fill+web_click 模拟搜索有两个硬伤：
# ①要臆造搜索框选择器（各站 DOM 不同，极易点空）；②步骤多、CPU 推理慢。
# 故模型只需决定「搜什么词 + 在哪个站」，由这里拼出正确的结果页 URL，
# web_search 一步直开。模板只收真实可用的端点，未命中的站点名回退通用搜索。
# 每项：(规范键, URL 前缀, 接受的中英文别名…)；{q} 由调用方做 URL 编码。
# ---------------------------------------------------------------------------
SEARCH_ENGINES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("bilibili", "https://search.bilibili.com/all?keyword=",
     ("bilibili", "b站", "哔哩哔哩", "哔哩")),
    ("douyin", "https://www.douyin.com/search/",
     ("douyin", "抖音")),
    ("xiaohongshu", "https://www.xiaohongshu.com/search_result?keyword=",
     ("xiaohongshu", "小红书", "xhs")),
    ("zhihu", "https://www.zhihu.com/search?type=content&q=",
     ("zhihu", "知乎")),
    ("weibo", "https://s.weibo.com/weibo?q=",
     ("weibo", "微博")),
    ("taobao", "https://s.taobao.com/search?q=",
     ("taobao", "淘宝")),
    ("tmall", "https://list.tmall.com/search_product.htm?q=",
     ("tmall", "天猫")),
    ("jd", "https://search.jd.com/Search?keyword=",
     ("jd", "京东", "jingdong")),
    ("baidu", "https://www.baidu.com/s?wd=",
     ("baidu", "百度")),
    ("bing", "https://cn.bing.com/search?q=",
     ("bing", "必应")),
)

# 未指定站点 / 站点名无法识别时的通用兜底：
# 统一走微软 Edge 内置搜索引擎（Bing），避免百度结果页大量推广/虚假信息。
DEFAULT_SEARCH_KEY = "bing"


def normalize_search_site(site: str) -> str:
    """把模型给的站点名（英文键或中文别名）归一为规范键；无法识别返回默认键。"""
    raw = (site or "").strip().lower()
    if not raw:
        return DEFAULT_SEARCH_KEY
    for key, _prefix, aliases in SEARCH_ENGINES:
        if raw == key or raw in aliases:
            return key
    # 容错：模型可能写了完整别名的一部分（如「B站视频」），做一次包含匹配
    for key, _prefix, aliases in SEARCH_ENGINES:
        for alias in aliases:
            if len(alias) >= 2 and alias in raw:
                return key
    return DEFAULT_SEARCH_KEY


def explicit_search_site(site: str) -> str:
    """与 normalize 不同：只在模型显式给出可识别平台时返回规范键，
    留空或乱写一律返回空串（由调用方决定是否按「显式选择」纠偏）。"""
    raw = (site or "").strip().lower()
    if not raw:
        return ""
    for key, _prefix, aliases in SEARCH_ENGINES:
        if raw == key or raw in aliases:
            return key
        for alias in aliases:
            if len(alias) >= 2 and alias in raw:
                return key
    return ""


def find_search_sites_in_text(text: str) -> set[str]:
    """话术中明确提到的站内搜索平台（规范键集合）。

    用于护栏判定「用户说 A 平台、模型却搜 B 平台」；只做完整别名包含匹配
    （别名均 ≥2 字符），命中多个平台时说明话术本身有歧义，调用方不应纠偏。
    """
    low = (text or "").lower()
    hits: set[str] = set()
    for key, _prefix, aliases in SEARCH_ENGINES:
        if any(key in low or (len(a) >= 2 and a in low) for a in aliases):
            hits.add(key)
    return hits


def matched_site_urls(text: str) -> set[str]:
    """话术中明确提到的全部已知站点的**去重官网 URL**集合。

    长名优先：短名若只是已命中长名的子串（如「百度网盘」中的「百度」、
    「网易云音乐」中的「网易」）不算独立提及。规划器空决策兜底只在集合
    恰有 1 个 URL 时行动，零个/多个（真歧义）都不猜。
    """
    low = (text or "").lower()
    names = [name for name, _ in sorted(KNOWN_SITES, key=lambda kv: -len(kv[0]))
             if name.lower() in low]
    chosen: list[str] = []
    for name in names:
        if not any(name in longer for longer in chosen):
            chosen.append(name)
    return {dict(KNOWN_SITES)[name] for name in chosen}


def build_search_url(query: str, site: str = "") -> str:
    """根据搜索词与站点构造搜索结果页 URL（query 做百分号编码）。"""
    from urllib.parse import quote
    key = normalize_search_site(site)
    prefix = next(p for k, p, _a in SEARCH_ENGINES if k == key)
    return prefix + quote((query or "").strip(), safe="")
