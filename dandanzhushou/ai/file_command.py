# -*- coding: utf-8 -*-
"""显式本地文件指令的确定性解析（不依赖语言模型）。

只处理「动作 + 绝对路径」都明确的消息，例如：

- 打开 "C:/data/报告.pdf"
- 把 C:/data/a.txt 重命名为 b.txt
- 移动 C:/data/a.txt 到 D:/备份
- 复制 C:/data/a.txt 到 D:/备份

无法确定动作或路径时返回 ``None``，交回 AI 规划器；这里不做关键词猜测，
也不把相对文件名当成用户意图。
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from dandanzhushou.core import Step, Task

_QUOTED = re.compile(r'["“「]([^"”」]+)["”」]')
_DRIVE = re.compile(r'(?<![A-Za-z0-9_])([A-Za-z]:[\\/][^\s，。；、,;：:]+)')
_UNC = re.compile(r'(\\\\[^\s，。；、,;：:]+)')
_HOME = re.compile(r'(?<!\S)(~[\\/][^\s，。；、,;：:]+)')
_NAME_QUOTED = re.compile(r'(?:为|成|叫|→|->)\s*["“「]([^"”」]+)["”」]')
_NAME_BARE = re.compile(r'(?:为|成|叫|→|->)\s*([^"”」\s，。；、]+)')

_ACTIONS = (
    ("rename", re.compile(r'重命名|改名|更名')),
    ("move", re.compile(r'移动|转移|移到|挪到')),
    ("copy", re.compile(r'复制|拷贝')),
    ("open", re.compile(r'打开')),
)


@dataclass(frozen=True)
class FileCommand:
    """解析结果：一个可直接执行的文件操作任务。"""

    task: Task
    assumptions: tuple[str, ...] = ()


def _absolute(raw: str) -> str:
    """规范化路径；不是绝对路径则返回空串。"""
    text = raw.strip().strip('"“”「」')
    if not text:
        return ""
    expanded = os.path.expandvars(os.path.expanduser(text))
    try:
        if not Path(expanded).is_absolute():
            return ""
    except (OSError, ValueError):
        return ""
    return expanded.rstrip("，。；、,;")


def _paths(text: str) -> list[str]:
    """按出现顺序提取绝对路径（引号、盘符、UNC、~ 开头）。"""
    found: list[tuple[int, str]] = []
    for pattern in (_QUOTED, _DRIVE, _UNC, _HOME):
        for match in pattern.finditer(text):
            path = _absolute(match.group(1))
            if path:
                found.append((match.start(1), path))
    found.sort(key=lambda item: (item[0], -len(item[1])))
    ordered: list[str] = []
    for start, path in found:
        # 同一位置同时命中「引号完整路径」和「盘符截断路径」时，只保留完整的一条
        if any(other_start == start and len(other) > len(path)
               and other.startswith(path) for other_start, other in found):
            continue
        if path not in ordered:
            ordered.append(path)
    return ordered


def _action(text: str) -> str:
    """取最先出现的动作词，避免「移动后打开」被误判成只打开。"""
    first: tuple[int, str] | None = None
    for name, pattern in _ACTIONS:
        match = pattern.search(text)
        if match and (first is None or match.start() < first[0]):
            first = (match.start(), name)
    return first[1] if first else ""


def parse(text: str) -> FileCommand | None:
    """把显式文件指令解析成白名单步骤；不确定时返回 None。"""
    text = (text or "").strip()
    if not text:
        return None
    paths = _paths(text)
    if not paths:
        return None
    action = _action(text)
    src = paths[0]
    note = ("已按消息中的绝对路径直接生成步骤，不搜索其他位置；"
            "执行前仍可在任务编辑器中调整。")

    if action == "open":
        return FileCommand(
            Task(name="打开文件", steps=[
                Step("file_open", {"src": src},
                     name=f"打开 {Path(src).name}")]),
            (note,))

    if action == "rename":
        match = _NAME_QUOTED.search(text) or _NAME_BARE.search(text)
        if not match:
            return None
        new_name = match.group(1).strip()
        if (not new_name or "/" in new_name or "\\" in new_name
                or new_name == Path(src).name):
            return None
        return FileCommand(
            Task(name="重命名文件", steps=[
                Step("file_rename", {"src": src, "new_name": new_name},
                     name=f"重命名 {Path(src).name} 为 {new_name}")]),
            (note, "新名称与源文件在同一目录；若已存在同名文件会自动加序号。"))

    if action in ("move", "copy"):
        if len(paths) < 2:
            return None
        dst = paths[1]
        if action == "move":
            return FileCommand(
                Task(name="移动文件", steps=[
                    Step("file_move", {"src": src, "dst": dst},
                         name=f"移动 {Path(src).name} 到 {dst}")]),
                (note, "目标目录不存在时会自动创建。"))
        return FileCommand(
            Task(name="复制文件", steps=[
                Step("file_copy", {"src": src, "dst": dst},
                     name=f"复制 {Path(src).name} 到 {dst}")]),
            (note, "目标目录不存在时会自动创建。"))

    return None
