# -*- coding: utf-8 -*-
"""生成参赛提交包。

产物：
- submission/web/index.html       可直接部署/发布得到公网 URL 的演示页
- submission/dist/蛋蛋助手-参赛提交包.zip  标准提交包（含说明、脚本、安装包）
- submission/dist/manifest.json   文件清单与 SHA-256

演示页里的账单全部是本地生成的合成数据，不含任何真实账户信息；
真实接入在桌面版完成（OAuth 授权 + 加密密钥）。
"""
from __future__ import annotations

import hashlib
import json
import shutil
import zipfile
from datetime import date
from pathlib import Path

from dandanzhushou.alipay import BillRecord, build_advice, report_from_records

ROOT = Path(__file__).resolve().parent
SUB = ROOT / "submission"
WEB = SUB / "web"
DIST = SUB / "dist"

_INSTALLER = ROOT / "installer_output" / "蛋蛋助手-Setup-x64.exe"

_SAMPLE = {
    "餐饮美食": [("午餐", 35), ("晚餐", 120), ("咖啡", 28), ("外卖", 42), ("聚餐", 168)],
    "交通出行": [("打车", 18.5), ("地铁", 6), ("高铁", 128), ("加油", 260)],
    "购物消费": [("日用品", 89), ("数码配件", 299), ("服装", 399)],
    "生活缴费": [("话费", 100), ("水电", 86), ("物业", 240)],
    "休闲娱乐": [("电影", 60), ("会员订阅", 25), ("演出票", 380)],
}


def _last_months(count: int = 3) -> list[str]:
    today = date.today()
    total = today.year * 12 + today.month - 1
    return [f"{(total - i) // 12:04d}-{(total - i) % 12 + 1:02d}"
            for i in range(1, count + 1)]


def _demo_records(month: str, scale: float, income: float) -> list[BillRecord]:
    records: list[BillRecord] = []
    for cat, rows in _SAMPLE.items():
        for i, (desc, amount) in enumerate(rows):
            records.append(BillRecord(
                time=f"{month}-{3 + i * 4:02d} 12:30:00",
                category=cat, direction="支出",
                amount=round(amount * scale, 2),
                counterparty="演示商家", description=desc,
                status="交易成功"))
    records.append(BillRecord(time=f"{month}-05 09:00:00", category="收入",
                              direction="收入", amount=income,
                              counterparty="演示收入", description="月度收入"))
    return records


def build_web() -> Path:
    months = _last_months(3)
    scale = 1.0
    income = 6800.0
    demo = {}
    previous = None
    balance = {"available_amount": 12860.50, "freeze_amount": 200.00}
    for idx, month in enumerate(months):
        records = _demo_records(month, scale, income)
        report = report_from_records(records, month)
        advices = build_advice(report, balance, previous)
        demo[month] = {
            "total_expense": report.total_expense,
            "total_income": report.total_income,
            "net": report.net,
            "count": report.count,
            "by_category": [[n, a] for n, a in report.by_category],
            "balance": balance,
            "advices": [
                {"kind": a.kind, "level": a.level, "title": a.title,
                 "detail": a.detail} for a in advices],
        }
        previous = report
        scale *= 1.12          # 让月度之间呈现上升趋势，直观展示环比建议
        income *= 1.0

    template = (WEB / "template.html").read_text(encoding="utf-8")
    payload = json.dumps(demo, ensure_ascii=False, indent=2)
    html = template.replace("/*__DEMO_DATA__*/ {}", payload)
    out = WEB / "index.html"
    out.write_text(html, encoding="utf-8")
    return out


_DOC_ITEMS = ("作品说明.md", "演示视频脚本.md", "提交清单.md",
              "参赛交付与提交指南.md", "支付宝授权接入教程.md")


def build_package() -> Path:
    DIST.mkdir(parents=True, exist_ok=True)
    index = build_web()

    staged = DIST / "蛋蛋助手-参赛提交"
    if staged.exists():
        shutil.rmtree(staged)
    staged.mkdir()

    shutil.copy2(index, staged / "index.html")
    for name in _DOC_ITEMS:
        src = ROOT / name if name in ("参赛交付与提交指南.md", "支付宝授权接入教程.md") else SUB / name
        if src.exists():
            shutil.copy2(src, staged / name)
    if _INSTALLER.exists():
        shutil.copy2(_INSTALLER, staged / _INSTALLER.name)
    qmuse_zip = DIST / "蛋蛋助手-QMuse-项目.zip"
    if qmuse_zip.exists():
        shutil.copy2(qmuse_zip, staged / qmuse_zip.name)

    manifest = []
    for path in sorted(staged.iterdir()):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        manifest.append({"file": path.name, "size": path.stat().st_size,
                         "sha256": digest})
    (DIST / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    zip_path = DIST / "蛋蛋助手-参赛提交包.zip"
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for path in sorted(staged.iterdir()):
            zf.write(path, arcname=path.name)

    # 轻量版：只含演示页与文字材料，避免平台 100/200MB 附件上限拦掉
    lite_path = DIST / "蛋蛋助手-参赛提交包-轻量版.zip"
    if lite_path.exists():
        lite_path.unlink()
    with zipfile.ZipFile(lite_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(staged.iterdir()):
            if path.suffix.lower() == ".exe":
                continue
            zf.write(path, arcname=path.name)
    return zip_path


if __name__ == "__main__":
    result = build_package()
    print(f"[ok] 提交包：{result}")
    print(f"[ok] 演示页：{DIST / '蛋蛋助手-参赛提交' / 'index.html'}")
