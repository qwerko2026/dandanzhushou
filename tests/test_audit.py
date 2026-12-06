# -*- coding: utf-8 -*-
"""审计日志 clear_all 回归：内存 deque 与磁盘文件必须同时清空。"""
from dandanzhushou.security import audit
from dandanzhushou.security.audit import AUDIT_FILE


def test_clear_all_removes_memory_and_disk_records():
    audit.record("SETTINGS_CHANGE", category="clear_all_regression")
    assert any(e.get("category") == "clear_all_regression"
               for e in audit.read_tail())
    assert AUDIT_FILE.exists() and AUDIT_FILE.stat().st_size > 0

    audit.clear_all()

    # 只清文件不清内存时，本进程内 read_tail 仍会返回旧记录
    assert audit.read_tail() == []
    assert AUDIT_FILE.exists()  # 文件保留但被截断
    assert AUDIT_FILE.read_text(encoding="utf-8") == ""

    # 清空后新记录仍可正常写入
    audit.record("SETTINGS_CHANGE", category="after_clear")
    tail = audit.read_tail()
    assert len(tail) == 1 and tail[0]["category"] == "after_clear"
    audit.clear_all()
