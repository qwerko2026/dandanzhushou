# -*- coding: utf-8 -*-
"""消费分析建议：完全本地、规则可解释，不依赖任何 AI 服务。

输入只有两项：当月账单汇总与账户余额。输出分为消费优化、储蓄规划、
支出调整三类，每条都给出依据数字，便于评审复核。
"""
from __future__ import annotations

from dataclasses import dataclass

from dandanzhushou.alipay.bills import MonthlyReport


@dataclass
class Advice:
    kind: str        # 消费优化 / 储蓄规划 / 支出调整
    level: str       # info / warn / risk
    title: str
    detail: str


def _money(v: float) -> str:
    return f"¥{v:,.2f}"


def build_advice(report: MonthlyReport, balance: dict,
                 previous: MonthlyReport | None = None) -> list[Advice]:
    """按账单与余额生成个性化建议；数据不足时返回一条说明而不是空列表。"""
    items: list[Advice] = []
    available = float(balance.get("available_amount") or 0.0)
    freeze = float(balance.get("freeze_amount") or 0.0)
    total_assets = available + freeze

    if report.count == 0 or report.total_expense <= 0:
        return [Advice("消费优化", "info", "暂无可用账单数据",
                       "请先完成授权并拉取至少一天的账单，再生成分析建议。")]

    expense = report.total_expense
    income = report.total_income

    # ---- 收支结构 ----
    if income > 0:
        saving_rate = (income - expense) / income
        if saving_rate < 0:
            items.append(Advice(
                "储蓄规划", "risk", "本月支出已超过收入",
                f"支出 {_money(expense)}，收入 {_money(income)}，"
                f"净流出 {_money(expense - income)}。建议先冻结非必要订阅，"
                "把可变支出压到收入的 70% 以内。"))
        elif saving_rate < 0.2:
            items.append(Advice(
                "储蓄规划", "warn", "储蓄率偏低",
                f"结余率 {saving_rate:.1%}（建议 ≥20%）。"
                f"若本月再少花 {_money(max(0.0, income * 0.2 - (income - expense)))}，"
                "即可达到 20% 储蓄线。"))
        else:
            items.append(Advice(
                "储蓄规划", "info", "收支结构健康",
                f"结余率 {saving_rate:.1%}，本月可沉淀 {_money(income - expense)}。"
                "建议把这笔结余单独转出，避免被日常消费稀释。"))
    else:
        items.append(Advice(
            "消费优化", "info", "本期没有收入记录",
            f"只有支出 {_money(expense)}。若这是个人账户，建议补充收入流水后再看结余率。"))

    # ---- 分类占比 ----
    if report.by_category:
        name, amount = report.by_category[0]
        share = amount / expense
        if share >= 0.35:
            target = amount * 0.8
            items.append(Advice(
                "支出调整", "warn", f"「{name}」占比过高",
                f"该类支出 {_money(amount)}，占总支出的 {share:.1%}。"
                f"下月把预算设为 {_money(target)}（下调 20%），"
                f"可释放 {_money(amount - target)}。"))
        elif share >= 0.2:
            items.append(Advice(
                "消费优化", "info", f"「{name}」是主要支出项",
                f"{_money(amount)}，占 {share:.1%}。建议保留但要设月度上限，避免继续上浮。"))

    # ---- 大额单笔 ----
    if report.top_expenses:
        top = report.top_expenses[0]
        if top.amount >= expense * 0.25 and expense > 0:
            items.append(Advice(
                "消费优化", "info", "存在占比很高的大额支出",
                f"{top.time} 的一笔 {_money(top.amount)}"
                f"（{top.category}，{top.counterparty or '未知对方'}）。"
                "请确认是否为一次性必要支出；若可分期或延后，优先安排在低支出月。"))

    # ---- 环比 ----
    if previous is not None and previous.total_expense > 0:
        delta = expense - previous.total_expense
        rate = delta / previous.total_expense
        if rate >= 0.2:
            items.append(Advice(
                "支出调整", "warn", "支出环比明显上升",
                f"本月 {_money(expense)}，上月 {_money(previous.total_expense)}，"
                f"上涨 {rate:.1%}。建议对照上月账单定位新增项，先砍掉可有可无的部分。"))
        elif rate <= -0.1:
            items.append(Advice(
                "消费优化", "info", "支出环比下降",
                f"本月比上月少花 {_money(-delta)}（{abs(rate):.1%}）。"
                "可以把节省下来的部分固定转入储蓄。"))

    # ---- 流动性 ----
    if total_assets <= 0:
        items.append(Advice(
            "储蓄规划", "risk", "账户余额不足",
            "可用余额为 0 或无法读取。建议保留至少一个月支出的现金缓冲。"))
    elif available < expense * 0.2:
        items.append(Advice(
            "储蓄规划", "risk", "余额不足以覆盖短期支出",
            f"可用余额 {_money(available)}，低于本月支出的 20%。"
            "建议暂停可选消费，先补足至少一个月的支出缓冲。"))
    elif total_assets >= expense * 3:
        items.append(Advice(
            "储蓄规划", "info", "可以考虑分层储蓄",
            f"总资产 {_money(total_assets)}，相当于本月支出的 "
            f"{total_assets / expense:.1f} 倍。建议留出 3 个月支出作活期缓冲，"
            f"其余 {_money(max(0.0, total_assets - expense * 3))} 转定期或低风险理财。"))
    else:
        items.append(Advice(
            "储蓄规划", "info", "流动性处于合理区间",
            f"总资产 {_money(total_assets)}，约覆盖 {total_assets / expense:.1f} 个月支出。"
            "目标是逐步做到 3 个月。"))

    return items


def advice_text(items: list[Advice]) -> str:
    """把建议列表拼成可直接展示的文本。"""
    return "\n".join(f"【{a.kind}】{a.title}：{a.detail}" for a in items)


@dataclass
class Health:
    score: float
    level: str
    dimensions: list[tuple[str, float, float, str]]


def build_health(report: MonthlyReport, balance: dict,
                 budget: float = 0.0) -> Health:
    """财务健康评估：收支平衡 30 + 预算控制 25 + 消费结构 20 +
    流动性 15 + 异常控制 10，合计 100 分。"""
    expense = report.total_expense
    income = report.total_income
    available = float(balance.get("available_amount") or 0.0)
    freeze = float(balance.get("freeze_amount") or 0.0)
    total_assets = available + freeze
    dims: list[tuple[str, float, float, str]] = []

    if income <= 0:
        dims.append(("收支平衡", 15, 30, "本期没有收入记录，按中性分计入。"))
    else:
        rate = (income - expense) / income
        if rate >= 0.2:
            dims.append(("收支平衡", 30, 30, f"结余率 {rate:.1%}，达到 20% 健康线。"))
        elif rate >= 0:
            dims.append(("收支平衡", 20, 30, f"结余率 {rate:.1%}，低于 20% 建议线。"))
        else:
            dims.append(("收支平衡", 5, 30, f"支出超过收入 {abs(rate):.1%}，现金流为负。"))

    if budget > 0 and expense > 0:
        usage = expense / budget
        if usage <= 0.8:
            dims.append(("预算控制", 25, 25, f"预算已用 {usage:.0%}，处于安全区。"))
        elif usage <= 1:
            dims.append(("预算控制", 18, 25, f"预算已用 {usage:.0%}，接近上限。"))
        else:
            dims.append(("预算控制", 6, 25, f"超支 {_money(expense - budget)}。"))
    else:
        dims.append(("预算控制", 15, 25, "未设置月度预算，按中性分计入。"))

    top_share = (report.by_category[0][1] / expense) if report.by_category and expense else 0.0
    if top_share <= 0.35:
        dims.append(("消费结构", 20, 20, f"最大类目占比 {top_share:.1%}，结构分散。"))
    elif top_share <= 0.5:
        dims.append(("消费结构", 12, 20, f"最大类目占比 {top_share:.1%}，略集中。"))
    else:
        dims.append(("消费结构", 5, 20, f"最大类目占比 {top_share:.1%}，过度集中。"))

    if total_assets <= 0:
        dims.append(("流动性", 8, 15, "未读取到账户余额，按中性分计入。"))
    elif expense <= 0:
        dims.append(("流动性", 9, 15, "本期无支出，按中性分计入。"))
    else:
        coverage = total_assets / expense
        if coverage >= 3:
            dims.append(("流动性", 15, 15, f"资产可覆盖 {coverage:.1f} 个月支出。"))
        elif coverage >= 1:
            dims.append(("流动性", 9, 15, f"资产可覆盖 {coverage:.1f} 个月支出，目标 3 个月。"))
        else:
            dims.append(("流动性", 4, 15, f"资产仅覆盖 {coverage:.1f} 个月支出。"))

    anomalies = _anomalies(report)
    anomaly_score = max(0.0, 10.0 - len(anomalies) * 2)
    dims.append(("异常控制", anomaly_score, 10,
                 "未发现异常交易。" if not anomalies else f"发现 {len(anomalies)} 项异常需要关注。"))

    score = round(sum(item[1] for item in dims), 2)
    level = "优秀" if score >= 85 else "良好" if score >= 70 else "一般" if score >= 55 else "风险"
    return Health(score, level, dims)


def _anomalies(report: MonthlyReport) -> list[str]:
    items: list[str] = []
    expense = report.total_expense
    deep = [r for r in report.records if "深夜消费" in r.tags]
    if deep:
        items.append(f"{len(deep)} 笔深夜消费合计 {_money(sum(r.amount for r in deep))}，建议核对是否为冲动消费。")
    dup = [r for r in report.records if "疑似重复" in r.tags]
    if dup:
        items.append(f"发现 {len(dup)} 笔同日同商户同金额的疑似重复扣款，建议核对账单或联系商户。")
    subs = [r for r in report.records if "会员订阅" in r.tags]
    if len(subs) >= 3:
        items.append(f"本月有 {len(subs)} 笔会员/订阅类支出，合计 {_money(sum(r.amount for r in subs))}，建议清理不再使用的服务。")
    cross = [r for r in report.records if "跨境消费" in r.tags]
    if cross:
        items.append(f"存在 {len(cross)} 笔跨境/外币消费，请留意汇率与手续费。")
    credit = [r for r in report.records if "信贷还款" in r.tags]
    if credit and expense > 0 and sum(r.amount for r in credit) >= expense * 0.3:
        items.append("信贷还款占支出超过 30%，负债压力偏高，建议优先压降循环负债。")
    if report.total_income > 0 and report.net < 0:
        items.append(f"本月净流出 {_money(-report.net)}，支出已经超过收入。")
    return items


def build_insight_text(report: MonthlyReport, balance: dict,
                       budget: float = 0.0) -> str:
    """生成与网页端一致的标签、异常、健康评估与下月预算文本。"""
    if report.count == 0:
        return ""
    tag_count: dict[str, int] = {}
    tag_amount: dict[str, float] = {}
    for record in report.records:
        for tag in record.tags:
            tag_count[tag] = tag_count.get(tag, 0) + 1
            if record.direction == "支出":
                tag_amount[tag] = round(tag_amount.get(tag, 0.0) + record.amount, 2)
    health = build_health(report, balance, budget)
    lines = [f"【财务健康】{health.score:.0f} 分 / {health.level}"]
    for name, score, maximum, note in health.dimensions:
        lines.append(f"- {name} {score:.0f}/{maximum:.0f}：{note}")
    if tag_count:
        tags = sorted(tag_count.items(), key=lambda item: (-tag_amount.get(item[0], 0), -item[1]))
        summary = "；".join(f"{name} {count} 笔" +
                           (f"（{_money(tag_amount[name])}）" if tag_amount.get(name) else "")
                           for name, count in tags[:8])
        lines.append(f"【消费标签】{summary}")
    anomalies = _anomalies(report)
    lines.append("【异常提醒】" + ("；".join(anomalies) if anomalies else "未发现明显异常。"))
    target = round(report.total_expense * 0.9, 2)
    lines.append(f"【下月预算】建议 {_money(target)}（较本月下调 10%）")
    for name, amount in report.by_category[:5]:
        lines.append(f"- {name}：{_money(round(amount * 0.9, 2))}（本月 {_money(amount)}）")
    return "\n".join(lines)
