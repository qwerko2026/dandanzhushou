# -*- coding: utf-8 -*-
"""多格式账单导入回归：CSV / OFX / QIF 归一化与统一分析。"""
from dandanzhushou.alipay.advisor import build_health, build_insight_text
from dandanzhushou.alipay.bills import report_from_records
from dandanzhushou.alipay.importers import (available_months, parse_bill_content,
                                            parse_bill_file)


def test_csv_aliases_and_auto_category():
    text = ("交易时间,交易对方,商品,收/支,金额(元),交易状态\n"
            "2026-01-03 12:20:00,美团外卖,午餐,支出,32.50,交易成功\n"
            "2026-01-05 09:00:00,某公司,工资,收入,12000.00,交易成功\n")
    records = parse_bill_content(text, "bank.csv")
    assert len(records) == 2
    assert records[0].category == "餐饮"
    assert records[0].channel == "file"
    assert "刚需消费" in records[0].tags
    assert records[1].direction == "收入"


def test_ofx_parsing():
    text = ("OFXHEADER:100\n<OFX><BANKTRANLIST>"
            "<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20260107<TRNAMT>-88.00"
            "<NAME>滴滴出行<MEMO>打车</STMTTRN>"
            "<STMTTRN><TRNTYPE>CREDIT<DTPOSTED>20260110<TRNAMT>500.00"
            "<NAME>退款</STMTTRN></BANKTRANLIST></OFX>")
    records = parse_bill_content(text, "bill.ofx")
    assert [(r.time, r.direction, r.amount) for r in records] == [
        ("2026-01-07", "支出", 88.0),
        ("2026-01-10", "收入", 500.0),
    ]


def test_qif_parsing_handles_us_and_eu_dates():
    text = ("!Type:Bank\nD01/12/2026\nT-45.00\nP星巴克\nM咖啡\n^\n"
            "D25/12/2026\nT2000.00\nP公司\nM报销\n^\n")
    records = parse_bill_content(text, "bill.qif")
    assert records[0].time == "2026-01-12"
    assert records[1].time == "2026-12-25"
    assert records[1].direction == "收入"


def test_zip_with_multiple_files(tmp_path):
    import zipfile
    path = tmp_path / "bills.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("a.csv", "日期,摘要,金额\n2026-02-01,咖啡,-18.00\n")
        archive.writestr("b.ofx", "<OFX><STMTTRN><DTPOSTED>20260202"
                                  "<TRNAMT>-30.00<NAME>地铁</STMTTRN></OFX>")
    records = parse_bill_file(path.read_bytes(), str(path))
    assert len(records) == 2
    assert available_months(records) == ["2026-02"]


def test_unified_analysis_health_and_tags():
    records = parse_bill_content(
        "日期,交易对方,摘要,收/支,金额\n"
        "2026-03-01,美团,外卖,支出,60\n"
        "2026-03-02,滴滴,打车,支出,90\n"
        "2026-03-03,公司,工资,收入,10000\n",
        "bank.csv",
    )
    report = report_from_records(records, "2026-03")
    health = build_health(report, {"available_amount": 3000})
    assert 0 <= health.score <= 100
    assert health.level in ("优秀", "良好", "一般", "风险")
    text = build_insight_text(report, {"available_amount": 3000})
    assert "【财务健康】" in text
    assert "【消费标签】" in text
    assert "【下月预算】" in text
