# -*- coding: utf-8 -*-
"""任务的持久化、导入与导出（JSON 格式，UTF-8，可跨设备迁移）。"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from dandanzhushou.config import EXPORT_DIR, TASKS_DIR
from dandanzhushou.core import Task
from dandanzhushou.security import audit

# 任务 ID 只允许安全字符：ID 会直接拼进文件路径，含路径分隔符的 ID
# （导入恶意文件且 new_id=False）可越出 TASKS_DIR 写删任意 .json
_TASK_ID_RE = re.compile(r"[0-9A-Za-z_\-]+")


def _task_path(task_id: str) -> Path:
    if not task_id or not _TASK_ID_RE.fullmatch(str(task_id)):
        raise ValueError(f"非法任务 ID：{task_id!r}")
    return TASKS_DIR / f"{task_id}.json"


def _write_task_file(path: Path, text: str) -> None:
    """写任务文件：先写同目录临时文件，再原子替换。

    某些安全软件会在扫描目标文件时短暂占用它（表现成 PermissionError /
    共享冲突），直接覆盖会失败；原子替换 + 少量重试可以避开，也不会留下
    半截 JSON。仍失败时在异常里附带 WinError 与目录可写性，便于区分
    「没有权限」和「被别的程序占用」。
    """
    last: OSError | None = None
    for attempt in range(3):
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, path)
            return
        except OSError as exc:
            last = exc
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            time.sleep(0.15 * (attempt + 1))
    raise OSError(
        f"写入任务文件失败：{last}；WinError="
        f"{getattr(last, 'winerror', 'n/a')}；"
        f"目录可写={os.access(path.parent, os.W_OK)}；路径={path}") from last


def save_task(task: Task) -> Path:
    task.updated_at = time.time()
    path = _task_path(task.id)
    _write_task_file(
        path, json.dumps(task.to_dict(), ensure_ascii=False, indent=2))
    audit.record("TASK_SAVE", ref_digest=audit.digest(task.id))
    return path


def load_task(task_id: str) -> Task:
    path = _task_path(task_id)
    if not path.exists():
        raise KeyError(f"任务不存在：{task_id}")
    return Task.from_dict(json.loads(path.read_text(encoding="utf-8")))


def load_all_tasks() -> list[Task]:
    tasks: list[Task] = []
    for f in sorted(TASKS_DIR.glob("*.json")):
        try:
            tasks.append(Task.from_dict(json.loads(f.read_text(encoding="utf-8"))))
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            # ValueError：手工改坏的字段（如 updated_at="abc"）在 float() 处抛出
            continue
    tasks.sort(key=lambda t: t.updated_at, reverse=True)
    return tasks


def delete_task(task_id: str) -> None:
    path = _task_path(task_id)
    if path.exists():
        path.unlink()
    audit.record("TASK_DELETE", ref_digest=audit.digest(task_id))


def export_task(task: Task, out_path: str | None = None) -> Path:
    if not out_path:
        # AI 生成的任务名可能含 Windows 非法字符（\/:*?"<>|），直接拼文件名
        # 会让导出必然失败
        safe = re.sub(r'[\\/:*?"<>|]+', "_", str(task.name)).strip()[:80]
        out_path = str(EXPORT_DIR / f"任务_{safe or '未命名任务'}_"
                       f"{time.strftime('%Y%m%d_%H%M%S')}.json")
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(task.to_dict(), ensure_ascii=False, indent=2),
                    encoding="utf-8")
    audit.record("TASK_EXPORT", ref_digest=audit.digest(task.id))
    return path


def import_task(file_path: str, new_id: bool = True) -> Task:
    path = Path(file_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    task = Task.from_dict(data)
    if new_id:
        import uuid
        task.id = uuid.uuid4().hex[:12]
    save_task(task)
    audit.record("TASK_IMPORT", ref_digest=audit.digest(task.id))
    return task
