# -*- coding: utf-8 -*-
"""本地应用/文件启动：解析顺序、错误提示与参数传递。"""
from __future__ import annotations

import os
import sys

import pytest

from dandanzhushou.core.automation import app_ops


def test_resolve_absolute_executable():
    kind, resolved = app_ops.resolve_app(sys.executable)
    assert kind == "exec"
    assert os.path.isfile(resolved)


def test_missing_absolute_path_has_clear_message():
    missing = os.path.join(os.path.dirname(sys.executable), "no_such_app_12345.exe")
    with pytest.raises(FileNotFoundError) as exc:
        app_ops.resolve_app(missing)
    assert "不存在" in str(exc.value)


def test_unknown_app_lists_checked_locations(monkeypatch):
    monkeypatch.setattr(app_ops.shutil, "which", lambda _name: None)
    if sys.platform == "win32":
        monkeypatch.setattr(app_ops, "_win_menu_shortcut", lambda _name: None)
        monkeypatch.setattr(app_ops, "_win_app_path", lambda _name: None)
        monkeypatch.setattr(app_ops, "_win_uninstall_entry", lambda _name: None)
    elif sys.platform == "darwin":
        monkeypatch.setattr(app_ops, "_mac_app_bundle", lambda _name: None)
    else:
        monkeypatch.setattr(app_ops, "_linux_desktop_entry", lambda _name: None)

    with pytest.raises(FileNotFoundError) as exc:
        app_ops.resolve_app("no-such-app-xyz")
    message = str(exc.value)
    assert "未找到应用" in message
    assert "请确认已安装" in message or "提供" in message


def test_start_app_passes_arguments():
    result = app_ops.start_app(sys.executable, "-c pass")
    assert "已启动" in result


def test_start_app_rejects_empty_target():
    with pytest.raises(ValueError):
        app_ops.start_app("   ")


def test_open_path_missing_file():
    missing = os.path.join(os.path.dirname(sys.executable), "no_such_file_12345.txt")
    with pytest.raises(FileNotFoundError):
        app_ops.open_path(missing)


@pytest.mark.skipif(sys.platform != "win32", reason="仅 Windows 开始菜单快捷方式")
def test_windows_start_menu_exact_match(tmp_path, monkeypatch):
    (tmp_path / "Steam.lnk").write_bytes(b"")
    (tmp_path / "SteamTools.lnk").write_bytes(b"")
    (tmp_path / "SteamKing Pro.lnk").write_bytes(b"")
    monkeypatch.setattr(app_ops, "_win_start_menu_dirs", lambda: [str(tmp_path)])

    kind, resolved = app_ops.resolve_app("Steam")
    assert kind == "shell"
    assert os.path.basename(resolved) == "Steam.lnk"


@pytest.mark.skipif(sys.platform != "win32", reason="仅 Windows 裸 exe 名解析")
def test_windows_bare_exe_name_falls_back_to_app_search(tmp_path, monkeypatch):
    (tmp_path / "Steam.lnk").write_bytes(b"")
    monkeypatch.setattr(app_ops, "_win_start_menu_dirs", lambda: [str(tmp_path)])

    # 工作目录里不存在 steam.exe 时，不应直接报“程序不存在”，而应继续按应用名查找
    kind, resolved = app_ops.resolve_app("steam.exe")
    assert kind == "shell"
    assert resolved.endswith("Steam.lnk")
