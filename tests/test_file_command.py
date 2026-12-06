# -*- coding: utf-8 -*-
"""显式文件指令解析与文件系统操作验证。"""
from __future__ import annotations

import sys

import pytest

from dandanzhushou.ai import file_command
from dandanzhushou.ai.engine import AIEngine
from dandanzhushou.config import Settings
from dandanzhushou.core.automation import app_ops, file_ops


def _command(text: str) -> file_command.FileCommand:
    result = file_command.parse(text)
    assert result is not None, f"未识别为文件指令：{text}"
    return result


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 盘符路径")
def test_parse_open_quoted_file_with_spaces():
    command = _command('打开 "C:/data/我的 报告.pdf"')
    step = command.task.steps[0]
    assert step.type == "file_open"
    assert step.params["src"] == "C:/data/我的 报告.pdf"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 盘符路径")
def test_parse_open_unquoted_file():
    command = _command(r"用默认程序打开 C:\data\a.txt")
    assert command.task.steps[0].type == "file_open"
    assert command.task.steps[0].params["src"] == r"C:\data\a.txt"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 盘符路径")
def test_parse_rename_with_new_name():
    command = _command(r"把 C:\data\a.txt 重命名为 b.txt")
    step = command.task.steps[0]
    assert step.type == "file_rename"
    assert step.params == {"src": r"C:\data\a.txt", "new_name": "b.txt"}


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 盘符路径")
def test_parse_rename_quoted_new_name():
    command = _command('重命名 "C:/data/a.txt" 为 "新 名字.txt"')
    step = command.task.steps[0]
    assert step.type == "file_rename"
    assert step.params["new_name"] == "新 名字.txt"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 盘符路径")
def test_parse_move_with_spaces():
    command = _command('移动 "C:/data/a b.txt" 到 "D:/备份 目录"')
    step = command.task.steps[0]
    assert step.type == "file_move"
    assert step.params == {"src": "C:/data/a b.txt", "dst": "D:/备份 目录"}


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 盘符路径")
def test_parse_copy():
    command = _command('把 "C:/data/a.txt" 复制到 "D:/备份"')
    assert command.task.steps[0].type == "file_copy"
    assert command.task.steps[0].params["dst"] == "D:/备份"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 盘符路径")
def test_parse_rejects_ambiguous_or_incomplete():
    assert file_command.parse("打开浏览器") is None
    assert file_command.parse("帮我看看这个文件") is None
    assert file_command.parse("打开 a.txt") is None
    assert file_command.parse(r"重命名 C:\a.txt") is None
    assert file_command.parse(r"重命名 C:\a.txt 为 D:\x\b.txt") is None


def test_engine_plans_file_open_without_model(monkeypatch):
    engine = AIEngine(Settings(ai_enabled=True, ai_backend="brain"))
    # 明确文件指令必须在模型不可用时也能给出计划
    monkeypatch.setattr(engine, "_ensure_brain", lambda: None)
    response = engine.ask('打开 "C:/data/示例.txt"')
    assert response.backend == "file_command"
    assert response.task is not None
    assert response.task.steps[0].type == "file_open"
    assert response.task.steps[0].params["src"] == "C:/data/示例.txt"


def test_file_ops_rename_move_copy(tmp_path):
    src = tmp_path / "原始 文件.txt"
    src.write_text("hello", encoding="utf-8")

    renamed = file_ops.rename_item(str(src), "改名 后.txt")
    assert renamed.exists() and renamed.name == "改名 后.txt"
    assert not src.exists()

    archive = tmp_path / "归档目录"
    moved = file_ops.move_item(str(renamed), str(archive))
    assert moved.exists() and moved.parent == archive
    assert not renamed.exists()

    copied = file_ops.copy_item(str(moved), str(tmp_path / "副本目录"))
    assert copied.exists()
    assert copied.read_text(encoding="utf-8") == "hello"
    assert moved.exists()


def test_file_ops_rename_rejects_illegal_name(tmp_path):
    src = tmp_path / "a.txt"
    src.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError):
        file_ops.rename_item(str(src), "bad/name.txt")


def test_open_path_missing_file():
    with pytest.raises(FileNotFoundError):
        app_ops.open_path("C:/definitely/not/exists/file.txt")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ShellExecute")
def test_open_path_dispatches_to_shell(tmp_path, monkeypatch):
    target = tmp_path / "打开测试.txt"
    target.write_text("x", encoding="utf-8")
    opened: list[str] = []
    monkeypatch.setattr(app_ops.os, "startfile",
                        lambda path: opened.append(path), raising=False)

    message = app_ops.open_path(str(target))
    assert opened == [str(target)]
    assert "已用默认程序打开" in message
