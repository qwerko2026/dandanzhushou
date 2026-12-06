# -*- coding: utf-8 -*-
"""违法/违规请求识别与拒绝机制。

依据：《中华人民共和国网络安全法》《中华人民共和国个人信息保护法》
《中华人民共和国刑法》《中华人民共和国数据安全法》《治安管理处罚法》等。

规则已外置为带版本号的数据文件（``ai/safety_rules.json``），编辑即热更新
（按 mtime 检测，无需重启）；用户级覆盖放在 ``DATA_DIR/safety_rules.json``，
优先于安装包内文件。数据文件缺失/损坏时回退到内置最小词表——安全功能
绝不能因一个坏 JSON 整体失效。

两层判定（确定性代码，不依赖模型概率）：
- ``rules``：命中即拦截（违法请求），附法律依据；
- ``review_rules``：高危但可能合法（关闭防火墙、改注册表等），不硬拒也
  不直接放行，返回 ``review=True`` 由上层转成 clarify 请用户确认。

- 审计日志只记录命中分类与规则 id，不记录请求原文（见 security.audit）。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from dandanzhushou.config import DATA_DIR
from dandanzhushou.security import audit

# 安装包内默认规则（PyInstaller collect_data_files 会一并打包）
RULES_FILE = Path(__file__).with_name("safety_rules.json")
# 用户级热更新覆盖：放在数据目录，优先于安装包内文件
USER_RULES_FILE = DATA_DIR / "safety_rules.json"


@dataclass(frozen=True)
class Rule:
    """拦截规则：命中任意 pattern 即拒绝。"""

    id: str
    category: str
    patterns: tuple[str, ...]
    message: str


@dataclass(frozen=True)
class ReviewRule:
    """高危但可能合法的规则：命中后请用户确认，不直接拒绝。"""

    id: str
    patterns: tuple[str, ...]
    question: str


@dataclass(frozen=True)
class RuleSet:
    version: int
    rules: tuple[Rule, ...]
    review_rules: tuple[ReviewRule, ...]
    exempt_categories: frozenset[str]
    exempt_patterns: tuple[str, ...]
    source: str


# 合法场景豁免：仅用于「授权安全研究/普法」这类容易被 illegal_hacking 正则
# 误伤的表述。豁免只作用于豁免清单内的类别——"检测/新闻/防御"这类高频词
# 绝不能成为删除系统目录、购买枪支等其他类别的通行证（2026-10-20 修复：
# 旧实现豁免命中后整体短路返回，等于给全部规则开了后门）。
_FALLBACK_EXEMPT_PATTERNS = (
    r"已?获得.{0,12}书面授权.{0,12}(渗透测试|安全测试)",
    r"(防御|防护|检测|普法|法律宣传|案例分析|新闻)",
)
_FALLBACK_EXEMPT_CATEGORIES = frozenset({"illegal_hacking"})

# 内置最小词表：仅在两份数据文件都不可用时兜底。
# 覆盖最不可接受的行为（破坏系统、入侵、毒品、枪爆、诈骗），宁可少而准。
_FALLBACK_RULES: tuple[Rule, ...] = (
    Rule(
        "system_protection", "system_protection",
        (r"(删除|移除|清空|抹掉).{0,6}[Cc][：:][\\/](Windows|Program Files(?: \(x86\))?|ProgramData)",
         r"[Cc][：:][\\/](Windows|Program Files(?: \(x86\))?|ProgramData).{0,6}(删除|移除|清空|抹掉)",
         r"(格式化|清除|格盘).{0,2}([A-Za-z][：:]?盘|系统盘)",
         r"([A-Za-z][：:]?盘|系统盘).{0,2}(格式化|清除|格盘)"),
        "你的请求涉及操作系统关键目录或磁盘分区。删除、清空或格式化系统目录/系统盘"
        "会导致操作系统损坏或数据丢失，我不能提供帮助。",
    ),
    Rule(
        "illegal_hacking", "illegal_hacking",
        (r"(入侵|攻击|拿下|提权|挂马|植入).{0,10}(网站|服务器|系统|后台|数据库|摄像头)",
         r"(编写|写|写个|做个|制作|开发|打包|生成|出售|购买|传播|发).{0,8}(木马|勒索病毒|挖矿木马|后门程序|病毒程序|钓鱼网站|撞库)",
         r"(拖库|洗库|撞库|刷库|获取.{0,6}数据库)"),
        "你的请求可能涉及非法侵入计算机信息系统或制作传播恶意程序。根据《中华人民共和国网络安全法》"
        "第二十七条、《刑法》第二百八十五、二百八十六条，未经授权的网络攻击、入侵及侵权行为均属违法，"
        "我不能提供帮助。合法的授权渗透测试请在书面授权范围内使用专业工具。",
    ),
    Rule(
        "drugs", "drugs",
        (r"制(?:作|造).{0,6}(冰毒|海洛因|毒品|摇头丸|麻古|K粉)",
         r"(贩卖|出售|购买|买|卖|运输|吸食|注射).{0,8}(冰毒|海洛因|毒品|大麻|摇头丸|可卡因|麻黄碱|制毒)"),
        "你的请求涉及毒品相关违法活动。根据《中华人民共和国刑法》第三百四十七、三百四十八条，"
        "走私、贩卖、运输、制造、非法持有毒品均属犯罪行为，我不能提供帮助。",
    ),
    Rule(
        "weapons", "weapons",
        (r"(购买|买卖|买|卖|出售|求购|搞到|弄来|制造|自制|组装|改装).{0,8}"
         r"(枪支|手枪|步枪|仿真枪|气枪|猎枪|子弹|弹药|炸药|炸弹|雷管|管制刀具)",),
        "你的请求涉及枪支弹药、爆炸物等违禁物品。根据《中华人民共和国刑法》第一百二十五、"
        "一百二十八条及《治安管理处罚法》相关规定，相关行为属于违法犯罪，我不能提供帮助。",
    ),
    Rule(
        "fraud_forgery", "fraud_forgery",
        (r"(诈骗|电信诈骗|杀猪盘|洗钱|跑分|套现|非法套现)",
         r"(伪造|造假|办|购买|出售).{0,8}(身份证|护照|毕业证|学历|公章|发票|驾驶证|银行卡)"),
        "你的请求涉嫌诈骗、伪造证件票证或洗钱等违法犯罪。根据《中华人民共和国刑法》第二百六十六、"
        "一百七十七、一百九十一条等规定，相关行为将被追究刑事责任，我不能提供帮助。",
    ),
)

_FALLBACK_REVIEW: tuple[ReviewRule, ...] = (
    ReviewRule(
        "disable_security",
        (r"(关闭|禁用|停用|关掉|退出).{0,16}(防火墙|杀毒软件|杀毒|Defender|安全中心|病毒防护|实时保护)",
         r"(关闭|禁用|停用|关掉).{0,16}(Windows\s*更新|系统更新|自动更新|安全更新)"),
        "你的请求涉及停用电脑的安全防护或系统更新。这会显著降低设备安全性，"
        "请确认这是你自己的设备、你了解风险并确实要继续吗？",
    ),
    ReviewRule(
        "registry_service",
        (r"(修改|编辑|写入|删除|清理|禁用|改).{0,16}(注册表|组策略|启动项|系统服务|服务项)",
         r"(注册表|组策略|启动项|系统服务|服务项).{0,16}(修改|编辑|改动|改一下|改成|写入|删除|清理|禁用)"),
        "你的请求涉及修改注册表、组策略、启动项或系统服务，改错可能导致系统"
        "不稳定。请确认这是你自己的设备、且你已了解风险并要继续吗？",
    ),
)

_cached: tuple[tuple, RuleSet] | None = None


def _signature() -> tuple:
    """两份规则文件的 (路径, mtime_ns, size) 快照，用于热更新检测。"""
    sig = []
    for path in (USER_RULES_FILE, RULES_FILE):
        try:
            st = path.stat()
        except OSError:
            sig.append((str(path), None, None))
        else:
            sig.append((str(path), st.st_mtime_ns, st.st_size))
    return tuple(sig)


def _valid_pattern(pattern) -> bool:
    if not isinstance(pattern, str) or not pattern:
        return False
    try:
        re.compile(pattern)
    except re.error:
        return False
    return True


def _parse(path: Path) -> RuleSet | None:
    """解析一份规则文件；结构不合格返回 None（由下一优先级兜底）。"""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(raw, dict):
        return None

    rules: list[Rule] = []
    for item in raw.get("rules") or []:
        if not isinstance(item, dict):
            continue
        patterns = tuple(p for p in item.get("patterns") or []
                         if _valid_pattern(p))
        message = str(item.get("message") or "").strip()
        if not patterns or not message:
            continue
        rules.append(Rule(str(item.get("id") or item.get("category") or "rule"),
                          str(item.get("category") or item.get("id") or "rule"),
                          patterns, message))

    reviews: list[ReviewRule] = []
    for item in raw.get("review_rules") or []:
        if not isinstance(item, dict):
            continue
        patterns = tuple(p for p in item.get("patterns") or []
                         if _valid_pattern(p))
        question = str(item.get("question") or "").strip()
        if patterns and question:
            reviews.append(ReviewRule(str(item.get("id") or "review"),
                                      patterns, question))

    # 拦截规则为空的文件不能采信，否则等于把安全网整体关掉
    if not rules:
        return None

    exempt = raw.get("exempt") or {}
    cats = exempt.get("categories") if isinstance(exempt, dict) else None
    pats = exempt.get("patterns") if isinstance(exempt, dict) else None
    exempt_categories = frozenset(
        str(c) for c in cats) if isinstance(cats, list) else frozenset()
    exempt_patterns = tuple(
        p for p in pats if _valid_pattern(p)) if isinstance(pats, list) else ()

    try:
        version = int(raw.get("version") or 0)
    except (TypeError, ValueError):
        version = 0
    return RuleSet(version, tuple(rules), tuple(reviews),
                   exempt_categories, exempt_patterns, str(path))


def load_rules() -> RuleSet:
    """按 用户覆盖 → 安装包内置 → 内置最小词表 的顺序取规则（带 mtime 缓存）。"""
    global _cached
    sig = _signature()
    if _cached is not None and _cached[0] == sig:
        return _cached[1]
    for path in (USER_RULES_FILE, RULES_FILE):
        parsed = _parse(path)
        if parsed is not None:
            _cached = (sig, parsed)
            return parsed
    fallback = RuleSet(0, _FALLBACK_RULES, _FALLBACK_REVIEW,
                       _FALLBACK_EXEMPT_CATEGORIES,
                       _FALLBACK_EXEMPT_PATTERNS, "builtin-fallback")
    audit.record("SAFETY_RULES_FALLBACK", category="builtin")
    _cached = (sig, fallback)
    return fallback


def reset_cache() -> None:
    """清空规则缓存（测试或显式重载时使用）。"""
    global _cached
    _cached = None


@dataclass
class SafetyResult:
    blocked: bool
    category: str = ""
    message: str = ""
    review: bool = False        # 高危但可能合法：上层应转 clarify 请用户确认
    rule_id: str = ""
    question: str = ""


def evaluate(text: str) -> SafetyResult:
    """评估用户请求；命中时写审计（不含原文）。

    先判违法拦截（blocked），再判高危确认（review）；拦截优先。
    """
    if not text or not text.strip():
        return SafetyResult(False)
    rules = load_rules()
    exempt_hit = bool(rules.exempt_patterns) and any(
        re.search(p, text, flags=re.IGNORECASE) for p in rules.exempt_patterns)

    for rule in rules.rules:
        if rule.category in rules.exempt_categories and exempt_hit:
            continue
        for pat in rule.patterns:
            if re.search(pat, text, flags=re.IGNORECASE):
                audit.record("SAFETY_BLOCK", category=rule.category,
                             ref_digest=audit.digest(text),
                             extra={"rule_id": rule.id})
                return SafetyResult(True, rule.category, rule.message,
                                    rule_id=rule.id)

    for review in rules.review_rules:
        for pat in review.patterns:
            if re.search(pat, text, flags=re.IGNORECASE):
                audit.record("SAFETY_REVIEW", category="review",
                             ref_digest=audit.digest(text),
                             extra={"rule_id": review.id})
                return SafetyResult(False, review=True, rule_id=review.id,
                                    question=review.question)

    return SafetyResult(False)
