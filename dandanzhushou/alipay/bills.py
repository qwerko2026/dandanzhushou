# -*- coding: utf-8 -*-
"""支付宝账单解析与统计。

支付宝账单文件是 ZIP（内含 GBK/GB18030 编码的 CSV），首部若干行是说明文字，
真正的表头在中间。本模块按表头关键字定位列，兼容两类账单：

- 个人/资金变动账单：交易时间、交易分类、交易对方、商品说明、收/支、金额
- 商家收单账单：创建时间、商品说明、对方账户、订单金额、商家实收、退款金额

只做本地解析与汇总，不发起任何网络请求。
"""
from __future__ import annotations

import csv
import io
import zipfile
from dataclasses import dataclass, field

# 列名候选（按优先级从左到右）
_COL_TIME = ("交易时间", "创建时间", "入账时间", "完成时间")
_COL_CATEGORY = ("交易分类", "业务类型", "交易类型")
_COL_PARTY = ("交易对方", "对方账户", "对方")
_COL_DESC = ("商品说明", "商品名称", "商品")
_COL_DIRECTION = ("收/支", "收支", "资金方向")
_COL_AMOUNT = ("金额", "金额(元)", "订单金额", "订单金额(元)")
_COL_NET = ("商家实收", "商家实收(元)", "结算金额", "结算金额(元)")
_COL_REFUND = ("退款金额", "退款金额(元)")
_COL_STATUS = ("交易状态", "状态")

_SUCCESS_BLOCKLIST = ("关闭", "失败", "撤销", "已退款", "退款成功")

# 自动分类关键词（本地导入与 API 同步共用同一套规则）
_CATEGORY_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("收入", ("工资", "薪资", "奖金", "报销", "退款", "收款", "转入", "分红",
              "salary", "payroll", "bonus", "refund")),
    ("餐饮", ("餐饮", "外卖", "美团", "饿了么", "肯德基", "麦当劳", "星巴克", "咖啡",
              "奶茶", "餐厅", "饭店", "食堂", "小吃", "火锅", "烧烤", "瑞幸",
              "meituan", "starbucks", "coffee", "restaurant", "lunch",
              "mcdonald", "kfc")),
    ("交通出行", ("滴滴", "地铁", "公交", "出租", "高铁", "铁路", "12306", "加油",
                  "停车", "单车", "打车", "航空", "机票", "车票",
                  "didi", "uber", "taxi", "metro", "subway", "fuel", "parking")),
    ("购物", ("淘宝", "天猫", "京东", "拼多多", "超市", "商场", "唯品会", "服饰",
              "数码", "便利店", "盒马", "山姆", "沃尔玛",
              "amazon", "supermarket", "grocery")),
    ("居住", ("房租", "租金", "房贷", "物业", "公寓", "住房")),
    ("生活缴费", ("水费", "电费", "燃气", "供暖", "缴费", "水电")),
    ("通讯", ("话费", "宽带", "流量", "中国移动", "中国联通", "中国电信",
              "phone", "mobile", "internet", "telecom", "broadband")),
    ("医疗健康", ("医院", "药房", "药店", "医疗", "挂号", "体检", "诊所", "疫苗")),
    ("教育", ("学费", "培训", "课程", "书店", "教育", "考试", "报名")),
    ("娱乐", ("电影", "游戏", "steam", "会员", "视频", "音乐", "演出", "ktv",
              "爱奇艺", "腾讯视频", "哔哩哔哩", "网易云")),
    ("旅行", ("酒店", "携程", "飞猪", "民宿", "旅游", "景区", "门票")),
    ("金融理财", ("还款", "信用卡", "花呗", "借呗", "理财", "基金", "保险",
                  "手续费", "年费", "利息", "贷款", "白条")),
    ("转账", ("转账", "红包", "亲属卡", "转出", "代付")),
)

_SUBSCRIPTION_WORDS = ("会员", "订阅", "续费", "包月", "包年", "vip")
_CREDIT_WORDS = ("还款", "信用卡", "花呗", "借呗", "白条", "贷款", "分期")
_TRANSFER_WORDS = ("转账", "红包", "亲属卡", "代付")
_CROSS_BORDER_WORDS = ("美元", "usd", "港币", "hkd", "欧元", "eur", "日元",
                       "jpy", "境外", "跨境", "海外")


def auto_category(text: str, direction: str) -> str:
    """依据交易对方/摘要自动归类；无法判断时返回「其他」。"""
    lower = (text or "").lower()
    if direction == "收入":
        return "收入" if any(w in lower for w in ("工资", "薪资", "奖金", "salary")) else "其他收入"
    for name, words in _CATEGORY_RULES:
        if name == "收入":
            continue
        if any(word.lower() in lower for word in words):
            return name
    return "其他"


def _tags_of(record: BillRecord, freq: int, duplicated: bool) -> list[str]:
    tags: list[str] = []
    if record.direction != "支出":
        return tags
    text = f"{record.counterparty} {record.description}".lower()
    if record.amount >= 500:
        tags.append("大额")
    if record.amount <= 30:
        tags.append("小额")
    hour = -1
    if ":" in record.time:
        try:
            hour = int(record.time.split(":", 1)[0][-2:])
        except ValueError:
            hour = -1
    if hour >= 23 or 0 <= hour < 6:
        tags.append("深夜消费")
    if any(w in text for w in _SUBSCRIPTION_WORDS):
        tags.append("会员订阅")
    if any(w in text for w in _CREDIT_WORDS):
        tags.append("信贷还款")
    if any(w in text for w in _TRANSFER_WORDS):
        tags.append("转账红包")
    if any(w in text for w in _CROSS_BORDER_WORDS):
        tags.append("跨境消费")
    if freq >= 3:
        tags.append("高频商户")
    if duplicated:
        tags.append("疑似重复")
    if record.category in ("餐饮", "交通出行", "居住", "生活缴费", "通讯",
                           "医疗健康", "教育"):
        tags.append("刚需消费")
    elif record.category in ("购物", "娱乐", "旅行"):
        tags.append("可选消费")
    return tags


def enrich_records(records: list[BillRecord], channel: str,
                   source: str = "") -> list[BillRecord]:
    """统一后处理：补分类、打标签、标记来源；文件与 API 走同一函数。"""
    freq: dict[str, int] = {}
    dup: dict[str, int] = {}
    for record in records:
        party = record.counterparty.strip()
        if party:
            freq[party] = freq.get(party, 0) + 1
        key = f"{record.time[:10]}|{party}|{record.amount}"
        dup[key] = dup.get(key, 0) + 1
    out: list[BillRecord] = []
    for record in records:
        text = f"{record.counterparty} {record.description}".strip()
        if not record.category or record.category in ("未分类", "其他"):
            record.category = auto_category(text, record.direction)
        party = record.counterparty.strip()
        key = f"{record.time[:10]}|{party}|{record.amount}"
        record.tags = _tags_of(record, freq.get(party, 0), dup.get(key, 0) >= 2)
        record.channel = channel
        record.source = source
        out.append(record)
    return out



@dataclass
class BillRecord:
    time: str = ""
    category: str = "未分类"
    direction: str = ""          # 收入 / 支出
    amount: float = 0.0
    counterparty: str = ""
    description: str = ""
    status: str = ""
    tags: list[str] = field(default_factory=list)
    channel: str = "file"        # file = 本地上传，api = 第三方授权同步
    source: str = ""             # 文件名或 API 名称


@dataclass
class MonthlyReport:
    month: str = ""
    total_expense: float = 0.0
    total_income: float = 0.0
    count: int = 0
    by_category: list[tuple[str, float]] = field(default_factory=list)
    top_expenses: list[BillRecord] = field(default_factory=list)
    days: list[str] = field(default_factory=list)
    records: list[BillRecord] = field(default_factory=list)

    @property
    def net(self) -> float:
        return round(self.total_income - self.total_expense, 2)

    def to_dict(self) -> dict:
        return {
            "month": self.month,
            "total_expense": self.total_expense,
            "total_income": self.total_income,
            "net": self.net,
            "count": self.count,
            "by_category": [{"name": n, "amount": a} for n, a in self.by_category],
            "top_expenses": [
                {"time": r.time, "amount": r.amount, "category": r.category,
                 "counterparty": r.counterparty, "description": r.description}
                for r in self.top_expenses
            ],
            "records": [
                {"time": r.time, "category": r.category, "direction": r.direction,
                 "amount": r.amount, "counterparty": r.counterparty,
                 "description": r.description, "status": r.status,
                 "tags": list(r.tags), "channel": r.channel}
                for r in self.records
            ],
        }


def decode_bill(data: bytes) -> str:
    """账单可能是 ZIP，也可能是纯 CSV；统一取出文本。"""
    if data[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                name = next((n for n in zf.namelist() if n.lower().endswith(".csv")),
                            zf.namelist()[0] if zf.namelist() else "")
                if not name:
                    raise ValueError("账单压缩包为空")
                data = zf.read(name)
        except (zipfile.BadZipFile, IndexError) as exc:
            raise ValueError(f"账单压缩包损坏：{exc}") from exc
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "ignore")


def _clean_amount(text: str) -> float:
    raw = (text or "").replace("¥", "").replace("￥", "").replace(",", "")
    raw = raw.replace("元", "").replace(" ", "").strip()
    if not raw:
        return 0.0
    try:
        return abs(round(float(raw), 2))
    except ValueError:
        return 0.0


def _pick(header: list[str], candidates: tuple[str, ...]) -> int | None:
    for name in candidates:
        for i, col in enumerate(header):
            if col.strip() == name:
                return i
    for name in candidates:
        for i, col in enumerate(header):
            if name in col:
                return i
    return None


def _find_header(rows: list[list[str]]) -> int | None:
    for i, row in enumerate(rows[:30]):
        joined = "".join(row)
        if ("交易时间" in joined or "创建时间" in joined) and "金额" in joined:
            return i
    return None


def parse_bill_text(text: str) -> list[BillRecord]:
    """把 CSV 文本解析成交易记录；无法识别的行直接跳过。"""
    rows = list(csv.reader(io.StringIO(text)))
    idx = _find_header(rows)
    if idx is None:
        return []
    header = [c.strip() for c in rows[idx]]
    i_time = _pick(header, _COL_TIME)
    i_cat = _pick(header, _COL_CATEGORY)
    i_party = _pick(header, _COL_PARTY)
    i_desc = _pick(header, _COL_DESC)
    i_dir = _pick(header, _COL_DIRECTION)
    i_amt = _pick(header, _COL_AMOUNT)
    i_net = _pick(header, _COL_NET)
    i_refund = _pick(header, _COL_REFUND)
    i_status = _pick(header, _COL_STATUS)

    out: list[BillRecord] = []
    for row in rows[idx + 1:]:
        if len(row) < 2:
            continue
        get = lambda i: row[i].strip() if i is not None and i < len(row) else ""  # noqa: E731
        time_text = get(i_time)
        if not time_text:
            continue  # 合计/空行
        status = get(i_status)
        if any(k in status for k in _SUCCESS_BLOCKLIST):
            continue

        refund = _clean_amount(get(i_refund))
        amount = _clean_amount(get(i_amt))
        if i_net is not None or i_refund is not None:
            # 商家账单：实收为收入，退款为支出
            if refund > 0:
                direction, amount = "支出", refund
            else:
                direction, amount = "收入", _clean_amount(get(i_net)) or amount
        else:
            direction = get(i_dir)
            if direction not in ("收入", "支出"):
                direction = "支出" if amount else ""
        if not amount:
            continue
        out.append(BillRecord(
            time=time_text,
            category=get(i_cat) or "未分类",
            direction=direction or "支出",
            amount=amount,
            counterparty=get(i_party),
            description=get(i_desc),
            status=status,
        ))
    return out


def parse_bill_bytes(data: bytes) -> list[BillRecord]:
    return parse_bill_text(decode_bill(data))


def report_from_records(records: list[BillRecord], month: str = "") -> MonthlyReport:
    """按「支出」汇总分类明细，并按金额倒序列出前 5 笔大额支出。"""
    report = MonthlyReport(month=month)
    expense_cats: dict[str, float] = {}
    expense_records: list[BillRecord] = []
    for r in records:
        if r.direction == "收入":
            report.total_income += r.amount
        else:
            report.total_expense += r.amount
            expense_cats[r.category] = expense_cats.get(r.category, 0.0) + r.amount
            expense_records.append(r)
    report.total_expense = round(report.total_expense, 2)
    report.total_income = round(report.total_income, 2)
    report.count = len(records)
    report.records = list(records)
    report.by_category = sorted(
        ((k, round(v, 2)) for k, v in expense_cats.items()),
        key=lambda kv: kv[1], reverse=True)
    report.top_expenses = sorted(expense_records, key=lambda r: r.amount,
                                 reverse=True)[:5]
    return report


def merge_reports(reports: list[MonthlyReport], month: str = "") -> MonthlyReport:
    """合并多张日账单（当月账单只能按日拉取，需累加）。"""
    merged = MonthlyReport(month=month)
    cats: dict[str, float] = {}
    tops: list[BillRecord] = []
    for rep in reports:
        merged.total_expense += rep.total_expense
        merged.total_income += rep.total_income
        merged.count += rep.count
        merged.days.extend(rep.days)
        merged.records.extend(rep.records)
        for name, amount in rep.by_category:
            cats[name] = cats.get(name, 0.0) + amount
        tops.extend(rep.top_expenses)
    merged.total_expense = round(merged.total_expense, 2)
    merged.total_income = round(merged.total_income, 2)
    merged.by_category = sorted(((k, round(v, 2)) for k, v in cats.items()),
                                key=lambda kv: kv[1], reverse=True)
    merged.top_expenses = sorted(tops, key=lambda r: r.amount, reverse=True)[:5]
    return merged
