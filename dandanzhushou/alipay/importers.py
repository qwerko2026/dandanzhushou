# -*- coding: utf-8 -*-
"""多格式账单导入：CSV / TSV / TXT / OFX / QFX / QIF / PDF / ZIP，以及
主流银行与支付平台导出的专有 CSV（表头别名自动识别）。

所有格式最终归一为 BillRecord，并调用 bills.enrich_records 统一补分类、
打标签、标记来源；与支付宝 API 授权同步共用同一套建议与健康评估逻辑。
"""
from __future__ import annotations

import csv
import io
import re
import zipfile
from pathlib import Path

from dandanzhushou.alipay.bills import BillRecord, enrich_records

_TIME_ALIASES = (
    "交易时间", "交易日期", "交易日期时间", "创建时间", "创建日期", "入账时间",
    "入账日期", "完成时间", "记账日期", "发生日期", "消费日期", "付款时间", "日期",
    "时间", "date", "transaction date", "posting date", "trans date", "time",
)
_AMOUNT_ALIASES = (
    "金额", "金额(元)", "金额（元）", "交易金额", "交易金额(元)", "交易金额（元）",
    "发生额", "订单金额", "订单金额(元)", "消费金额", "本次金额", "人民币金额",
    "amount", "transaction amount",
)
_DEBIT_ALIASES = (
    "支出金额", "支出", "借方发生额", "借方金额", "转出金额", "付款金额",
    "debit", "debit amount", "money out", "withdrawal",
)
_CREDIT_ALIASES = (
    "收入金额", "收入", "贷方发生额", "贷方金额", "转入金额", "收款金额",
    "credit", "credit amount", "money in", "deposit",
)
_DIRECTION_ALIASES = ("收/支", "收支", "资金方向", "借贷标志", "借/贷", "借贷",
                      "收支类型", "direction")
_PARTY_ALIASES = ("交易对方", "对方账户", "对方", "商户名称", "商户", "收款方",
                  "付款方", "对方户名", "交易对手", "payee", "merchant",
                  "counterparty", "sender", "recipient")
_DESC_ALIASES = ("商品说明", "商品名称", "商品", "交易摘要", "摘要", "备注", "用途",
                 "附言", "交易备注", "交易说明", "description", "memo", "details",
                 "remark", "narrative")
_CATEGORY_ALIASES = ("交易分类", "业务类型", "交易类型", "消费类型", "分类", "类型",
                     "category", "type")
_STATUS_ALIASES = ("交易状态", "状态", "status")

_SKIP_STATUS = ("关闭", "失败", "撤销", "已退款", "退款成功", "未入账", "处理中", "已取消")


def _clean(text: str) -> str:
    return (text or "").replace("\ufeff", "").replace(" ", "").strip().lower()


def _find_column(header: list[str], aliases: tuple[str, ...]) -> int | None:
    normalized = [_clean(cell) for cell in header]
    for alias in aliases:
        key = _clean(alias)
        for index, col in enumerate(normalized):
            if col == key:
                return index
    for alias in aliases:
        key = _clean(alias)
        for index, col in enumerate(normalized):
            if key and key in col:
                return index
    return None


def _parse_money(raw: str) -> tuple[float, bool]:
    text = (raw or "").strip()
    if not text:
        return 0.0, False
    negative = text.startswith("-") or (text.startswith("(") and text.endswith(")"))
    text = text.replace("(", "").replace(")", "")
    for token in ("¥", "￥", "$", ",", " ", "元"):
        text = text.replace(token, "")
    text = text.lstrip("+-")
    try:
        value = abs(float(text))
    except ValueError:
        return 0.0, negative
    return round(value, 2), negative


def _map_direction(text: str, fallback: str = "支出") -> str:
    value = (text or "").lower()
    if any(word in value for word in ("收入", "收款", "入账", "存入", "转入", "贷",
                                      "credit", "deposit", "money in", "income",
                                      "salary", "refund")):
        return "收入"
    if any(word in value for word in ("支出", "付款", "出账", "转出", "借",
                                      "debit", "withdrawal", "money out",
                                      "expense", "payment", "purchase")):
        return "支出"
    return fallback


def normalize_time(raw: str) -> str:
    """日期归一为 YYYY-MM-DD [HH:mm:ss]。"""
    text = (raw or "").strip()
    for token in ("年", "月"):
        text = text.replace(token, "-")
    text = text.replace("日", "").replace(".", "-").replace("/", "-").strip()
    if not text:
        return ""
    compact = text.replace(" ", "")
    if compact.isdigit() and len(compact) == 8:
        return f"{compact[:4]}-{compact[4:6]}-{compact[6:8]}"
    if compact.isdigit() and len(compact) == 14:
        return (f"{compact[:4]}-{compact[4:6]}-{compact[6:8]} "
                f"{compact[8:10]}:{compact[10:12]}:{compact[12:14]}")
    parts = text.replace("T", " ").split(" ", 1)
    date_part = parts[0]
    time_part = parts[1] if len(parts) > 1 else ""
    seg = date_part.split("-")
    if len(seg) != 3:
        return text
    first, second, third = seg
    if len(first) == 4:
        year, month, day = first, second, third
    elif len(third) == 4:
        year, month, day = third, first, second
    else:
        year, month, day = f"20{third}", first, second
        if int(first or 0) > 12:
            month, day = second, first
    if len(first) == 4 and int(month or 0) > 12:
        month, day = day, month
    elif len(third) == 4 and int(month or 0) > 12:
        month, day = day, month
    result = f"{year.zfill(4)}-{month.zfill(2)}-{day.zfill(2)}"
    return f"{result} {time_part}".strip() if time_part else result


def _detect_delimiter(text: str) -> str:
    sample = "\n".join(text.splitlines()[:40])
    counts = {"\t": sample.count("\t"), ",": sample.count(","), ";": sample.count(";")}
    return max(counts, key=counts.get) if max(counts.values()) else ","


def _split_rows(text: str) -> list[list[str]]:
    delimiter = _detect_delimiter(text)
    try:
        rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    except csv.Error:
        return []
    return [[cell.strip() for cell in row] for row in rows]


def _header_map(header: list[str]) -> dict[str, int | None]:
    return {
        "time": _find_column(header, _TIME_ALIASES),
        "amount": _find_column(header, _AMOUNT_ALIASES),
        "debit": _find_column(header, _DEBIT_ALIASES),
        "credit": _find_column(header, _CREDIT_ALIASES),
        "direction": _find_column(header, _DIRECTION_ALIASES),
        "party": _find_column(header, _PARTY_ALIASES),
        "desc": _find_column(header, _DESC_ALIASES),
        "category": _find_column(header, _CATEGORY_ALIASES),
        "status": _find_column(header, _STATUS_ALIASES),
    }


def _header_score(header: list[str]) -> int:
    mapped = _header_map(header)
    score = 0
    if mapped["time"] is not None:
        score += 2
    if any(mapped[key] is not None for key in ("amount", "debit", "credit")):
        score += 2
    if mapped["party"] is not None:
        score += 1
    if mapped["desc"] is not None:
        score += 1
    if mapped["category"] is not None:
        score += 1
    return score


def _cell(row: list[str], index: int | None) -> str:
    if index is None or index >= len(row):
        return ""
    return row[index].strip()


def _records_from_rows(rows: list[list[str]]) -> list[BillRecord]:
    header_index = -1
    best = 0
    for index, row in enumerate(rows[:40]):
        score = _header_score(row)
        if score > best:
            best, header_index = score, index
    if header_index < 0 or best < 4:
        return []
    mapped = _header_map(rows[header_index])
    out: list[BillRecord] = []
    for row in rows[header_index + 1:]:
        if len(row) < 2:
            continue
        time_text = normalize_time(_cell(row, mapped["time"]))
        if not time_text:
            continue
        status = _cell(row, mapped["status"])
        if any(word in status for word in _SKIP_STATUS):
            continue
        debit, _ = _parse_money(_cell(row, mapped["debit"]))
        credit, _ = _parse_money(_cell(row, mapped["credit"]))
        if mapped["debit"] is not None or mapped["credit"] is not None:
            if debit > 0:
                amount, direction = debit, "支出"
            elif credit > 0:
                amount, direction = credit, "收入"
            else:
                continue
        else:
            amount, negative = _parse_money(_cell(row, mapped["amount"]))
            if amount <= 0:
                continue
            dir_text = _cell(row, mapped["direction"])
            direction = "支出" if negative else _map_direction(dir_text, "支出")
        party = _cell(row, mapped["party"])
        desc = _cell(row, mapped["desc"])
        category = _cell(row, mapped["category"])
        out.append(BillRecord(
            time=time_text,
            category=category or "未分类",
            direction=direction,
            amount=amount,
            counterparty=party,
            description=desc or category,
            status=status,
        ))
    return out


def _parse_loose_text(text: str) -> list[BillRecord]:
    import re
    date_pattern = re.compile(
        r"((?:19|20)\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?"
        r"(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4})")
    amount_pattern = re.compile(
        r"(?<![\d.])[-+]?[¥￥$]?\s?\d+(?:,\d{3})*(?:\.\d{1,2})?(?!\d)")
    out: list[BillRecord] = []
    for raw_line in text.splitlines():
        line = " ".join(raw_line.split())
        if len(line) < 8:
            continue
        if re.match(r"^(合计|总计|小计|本期|上期|期初|期末|余额|账户|账单|说明)", line):
            continue
        match = date_pattern.search(line)
        if not match:
            continue
        time_text = normalize_time(match.group(1))
        rest = line.replace(match.group(1), " ", 1)
        candidates = []
        for item in amount_pattern.finditer(rest):
            digits = re.sub(r"[^\d.]", "", item.group(0))
            if not digits:
                continue
            try:
                value = float(digits)
            except ValueError:
                continue
            if value > 0 and ("." in item.group(0) or len(digits) > 2):
                candidates.append(item)
        if not candidates:
            continue
        picked = candidates[-1]
        amount, negative = _parse_money(picked.group(0))
        if amount <= 0:
            continue
        label = (rest[:picked.start()] + " " + rest[picked.end():]).strip()
        direction = _map_direction(label, "支出" if negative else "支出")
        out.append(BillRecord(
            time=time_text,
            category="未分类",
            direction=direction,
            amount=amount,
            counterparty="",
            description=re.sub(r"^[\s|,;、-]+|[\s|,;、-]+$", "", label)[:120],
        ))
    return out


def parse_ofx(text: str) -> list[BillRecord]:
    import re
    out: list[BillRecord] = []
    blocks = re.findall(r"<STMTTRN>[\s\S]*?(?=</STMTTRN>|<STMTTRN>|</BANKTRANLIST>|$)",
                        text, flags=re.I)
    for block in blocks:
        def get(tag: str) -> str:
            found = re.search(rf"<{tag}>([^<\r\n]*)", block, flags=re.I)
            return found.group(1).strip() if found else ""

        try:
            amount = float(get("TRNAMT").replace(",", ""))
        except ValueError:
            continue
        if not amount:
            continue
        time_text = normalize_time(get("DTPOSTED") or get("DTUSER") or get("DTAVAIL"))
        if not time_text:
            continue
        name, memo = get("NAME"), get("MEMO")
        out.append(BillRecord(
            time=time_text,
            category="未分类",
            direction="支出" if amount < 0 else "收入",
            amount=abs(round(amount, 2)),
            counterparty=name,
            description=memo or name,
        ))
    return out


def parse_qif(text: str) -> list[BillRecord]:
    out: list[BillRecord] = []
    for chunk in text.replace("\r\n", "\n").split("^"):
        fields: dict[str, str] = {}
        for line in chunk.split("\n"):
            if not line:
                continue
            tag, value = line[0], line[1:].strip()
            if tag in "DTMPLN":
                fields[tag] = value
        if not fields.get("D") or not fields.get("T"):
            continue
        try:
            amount = float(fields["T"].replace(",", "").replace(" ", ""))
        except ValueError:
            continue
        if not amount:
            continue
        time_text = normalize_time(fields["D"])
        if not time_text:
            continue
        category = fields.get("L", "").strip("[]").split("/")[0].strip()
        out.append(BillRecord(
            time=time_text,
            category=category or "未分类",
            direction="支出" if amount < 0 else "收入",
            amount=abs(round(amount, 2)),
            counterparty=fields.get("P", ""),
            description=fields.get("M", "") or fields.get("P", ""),
        ))
    return out


def _extract_pdf_text(data: bytes) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover - 依赖缺失时给出可执行提示
        raise ValueError("未安装 PDF 解析组件 pypdf，请先执行 pip install pypdf") from exc
    reader = PdfReader(io.BytesIO(data))
    return "\n".join((page.extract_text() or "") for page in reader.pages)


def _decode_bytes(data: bytes) -> str:
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "ignore")


def _parse_content(text: str, filename: str) -> list[BillRecord]:
    lower = filename.lower()
    head = text[:4000]
    if lower.endswith((".ofx", ".qfx")) or "<OFX>" in head.upper() \
            or "OFXHEADER" in head.upper() or "<STMTTRN>" in head.upper():
        return parse_ofx(text)
    if lower.endswith(".qif") or head.lstrip().lower().startswith("!type:"):
        return parse_qif(text)
    records = _records_from_rows(_split_rows(text))
    return records or _parse_loose_text(text)


def parse_bill_content(text: str, filename: str = "") -> list[BillRecord]:
    """解析一段账单文本（可直接用于用户粘贴的账单）。"""
    return enrich_records(_parse_content(text, filename), "file", filename or "粘贴文本")


def parse_bill_file(data: bytes, filename: str = "") -> list[BillRecord]:
    """解析账单文件：ZIP 内多文件、PDF、OFX、QIF、CSV、TXT 均可。"""
    collected: list[BillRecord] = []
    if data[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                for name in archive.namelist():
                    if name.endswith("/") or name.startswith("__MACOSX"):
                        continue
                    inner = archive.read(name)
                    if name.lower().endswith(".pdf"):
                        collected.extend(_parse_loose_text(_extract_pdf_text(inner)))
                    else:
                        collected.extend(_parse_content(_decode_bytes(inner), name))
        except zipfile.BadZipFile as exc:
            raise ValueError(f"账单压缩包损坏：{exc}") from exc
    elif data[:4] == b"%PDF":
        collected.extend(_parse_loose_text(_extract_pdf_text(data)))
    else:
        collected.extend(_parse_content(_decode_bytes(data), filename))
    return enrich_records(collected, "file", Path(filename).name or "本地导入")


def available_months(records: list[BillRecord]) -> list[str]:
    months = set()
    for record in records:
        match = re.search(r"(\d{4})[-/](\d{1,2})", record.time)
        if match:
            months.add(f"{match.group(1)}-{match.group(2).zfill(2)}")
    return sorted(months, reverse=True)
