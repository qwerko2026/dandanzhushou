# -*- coding: utf-8 -*-
"""支付宝开放平台接入：授权、余额、账单统计与消费建议。"""
from __future__ import annotations

from dandanzhushou.alipay.advisor import Advice, advice_text, build_advice
from dandanzhushou.alipay.bills import (BillRecord, MonthlyReport,
                                        merge_reports, parse_bill_bytes,
                                        parse_bill_text, report_from_records)
from dandanzhushou.alipay.client import AlipayClient, AlipayConfig, AlipayError
from dandanzhushou.alipay.service import AlipayService

__all__ = [
    "Advice", "advice_text", "build_advice", "BillRecord", "MonthlyReport",
    "merge_reports", "parse_bill_bytes", "parse_bill_text",
    "report_from_records", "AlipayClient", "AlipayConfig", "AlipayError",
    "AlipayService",
]
