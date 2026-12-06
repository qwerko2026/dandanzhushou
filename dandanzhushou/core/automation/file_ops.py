# -*- coding: utf-8 -*-
"""文件自动化：复制、移动、重命名、删除（默认回收站）。

设计要点：
- 路径展开：自动展开 ~ 与环境变量；
- 递归操作：支持文件夹整体复制/移动；
- 安全删除：默认 send2trash 进回收站，永久删除需要 file.delete_permanent 权限；
- 覆盖策略：同名文件自动改名，避免静默覆盖。
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

from send2trash import send2trash

# 操作系统关键目录：无论回收站还是永久删除，一律拒绝，防止误毁系统
_PROTECTED_ROOTS = [
    r for r in (
        os.environ.get("SystemRoot") or "C:\\Windows",
        os.environ.get("ProgramFiles") or "C:\\Program Files",
        os.environ.get("ProgramFiles(x86)"),
        os.environ.get("ProgramData") or "C:\\ProgramData",
    ) if r
]


def expand_path(p: str) -> Path:
    return Path(os.path.expandvars(os.path.expanduser(str(p).strip().strip('"').strip("'"))))


def _is_protected_path(p: Path) -> bool:
    """是否为受保护路径：磁盘根目录或系统目录（及其内部内容）。"""
    try:
        rp = p.resolve()
    except OSError:
        return False
    if rp.parent == rp or not rp.drive:          # 盘符根（如 C:\）
        return True
    norm = os.path.normcase(str(rp))
    for root in _PROTECTED_ROOTS:
        broot = os.path.normcase(root)
        if norm == broot or norm.startswith(broot + os.sep):
            return True
    return False


def _unique_destination(dst: Path) -> Path:
    """若目标已存在，生成 name (1).ext 形式的新路径，防止覆盖。"""
    if not dst.exists():
        return dst
    stem, suffix, parent = dst.stem, dst.suffix, dst.parent
    i = 1
    while True:
        candidate = parent / f"{stem} ({i}){suffix}"
        if not candidate.exists():
            return candidate
        i += 1


def copy_item(src: str, dst_dir: str) -> Path:
    s, d = expand_path(src), expand_path(dst_dir)
    if not s.exists():
        raise FileNotFoundError(f"源不存在：{s}")
    d.mkdir(parents=True, exist_ok=True)
    target = _unique_destination(d / s.name)
    if s.is_dir():
        # 目标落在源目录子树内（如把目录复制进它自己的子目录，或整盘复制
        # 进其下级目录）时，复制过程会把刚生成的副本再复制一遍，无限自我
        # 嵌套直到路径超长报错并遗留大量垃圾目录——必须显式拒绝
        try:
            ts, ss = target.resolve(), s.resolve()
        except OSError:
            ts, ss = target, s
        if ts == ss or ss in ts.parents or ts in ss.parents:
            raise ValueError(
                f"目标目录与源目录重叠，会导致无限嵌套复制：{s} → {target}")
        shutil.copytree(s, target)
    else:
        shutil.copy2(s, target)
    return target


def move_item(src: str, dst_dir: str) -> Path:
    s, d = expand_path(src), expand_path(dst_dir)
    if not s.exists():
        raise FileNotFoundError(f"源不存在：{s}")
    d.mkdir(parents=True, exist_ok=True)
    target = _unique_destination(d / s.name)
    shutil.move(str(s), str(target))
    return target


def rename_item(src: str, new_name: str) -> Path:
    s = expand_path(src)
    if not s.exists():
        raise FileNotFoundError(f"路径不存在：{s}")
    if not new_name or any(c in new_name for c in r'\/:*?"<>|'):
        raise ValueError("新名称非法（不能为空，且不能包含 \\ / : * ? \" < > |）")
    target = s.with_name(new_name)
    if target.exists():
        target = _unique_destination(target)
    s.rename(target)
    return target


def delete_item(src: str, permanent: bool = False) -> str:
    s = expand_path(src)
    if _is_protected_path(s):
        raise PermissionError(f"拒绝操作受保护的系统路径：{s}")
    if not s.exists():
        raise FileNotFoundError(f"路径不存在：{s}")
    if permanent:
        if s.is_dir():
            shutil.rmtree(s)
        else:
            s.unlink()
        return f"已永久删除：{s}"
    send2trash(str(s))
    return f"已移入回收站：{s}"
