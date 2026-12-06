# -*- coding: utf-8 -*-
"""数据目录迁移测试（按「内容签名」识别旧版数据目录，与目录名无关）。

软件更名后旧数据目录的名字不可预知，因此迁移靠 settings.json 里的
本应用特有配置键识别，而不是写死任何目录名。覆盖：整体合并、旧壳清理、
Qt 预建空壳目录的让位、已有真实数据时跳过、签名阈值、无旧目录时无副作用。
"""
from __future__ import annotations

import json
from pathlib import Path

from dandanzhushou.config import (
    _APP_SETTINGS_KEYS,
    _dir_has_real_data,
    _looks_like_our_data,
    _migrate_legacy_data_dirs,
    _merge_dir,
)


def _make_our_data(d: Path) -> None:
    """写一份带本应用签名的数据目录（settings.json 含特有配置键）。"""
    d.mkdir(parents=True)
    (d / "settings.json").write_text(
        json.dumps({"local_brain_model": "qwen3-1.7b-q4km",
                    "step_delay_ms": 150, "human_like_input": True}),
        encoding="utf-8")


def test_merges_old_into_missing_new(tmp_path: Path) -> None:
    old = tmp_path / "旧版任意目录名"  # 目录名无关：签名匹配即迁移
    _make_our_data(old)
    (old / "brain").mkdir()
    (old / "brain" / "model.gguf").write_text("x", encoding="utf-8")
    new = tmp_path / "蛋蛋助手"
    _migrate_legacy_data_dirs(new)
    assert json.loads((new / "settings.json").read_text(encoding="utf-8"))[
        "local_brain_model"] == "qwen3-1.7b-q4km"
    assert (new / "brain" / "model.gguf").is_file()
    assert not old.exists()  # 搬空后旧目录壳被删除


def test_skips_when_new_already_has_real_data(tmp_path: Path) -> None:
    old = tmp_path / "旧版目录B"
    _make_our_data(old)
    (old / "brain").mkdir()
    new = tmp_path / "蛋蛋助手"
    new.mkdir()
    (new / "vault.dat").write_bytes(b"x")
    _migrate_legacy_data_dirs(new)
    assert old.exists()                  # 旧数据原样保留（未合并）
    assert not (new / "brain").exists()  # 新目录真实数据不受影响


def test_skips_when_new_itself_is_our_data(tmp_path: Path) -> None:
    """新目录虽无标记文件，但已带本应用签名（如刚保存过设置）：不动。"""
    old = tmp_path / "旧版目录C"
    _make_our_data(old)
    new = tmp_path / "蛋蛋助手"
    _make_our_data(new)
    _migrate_legacy_data_dirs(new)
    assert old.exists()
    assert json.loads((new / "settings.json").read_text(encoding="utf-8"))[
        "local_brain_model"] == "qwen3-1.7b-q4km"  # 新目录自身数据未被覆盖


def test_empty_shell_dir_yields_to_old(tmp_path: Path) -> None:
    """Qt 会预建 %APPDATA%/<应用名>/ 空壳：无真实数据时应让位给旧数据。"""
    old = tmp_path / "旧版目录D"
    _make_our_data(old)
    (old / "web_profile").mkdir()
    (old / "web_profile" / "cookies").write_text("c", encoding="utf-8")
    new = tmp_path / "蛋蛋助手"
    (new / "web_profile").mkdir(parents=True)  # 空壳目录，无任何真实数据文件
    _migrate_legacy_data_dirs(new)
    assert (new / "web_profile" / "cookies").read_text(encoding="utf-8") == "c"
    assert not old.exists()


def test_no_signed_sibling_is_noop(tmp_path: Path) -> None:
    """同级只有别人的数据（settings.json 无本应用签名）时：不迁移、不创建。"""
    other = tmp_path / "别的软件"
    other.mkdir()
    (other / "settings.json").write_text('{"theme": "dark"}', encoding="utf-8")
    new = tmp_path / "蛋蛋助手"
    _migrate_legacy_data_dirs(new)
    assert not new.exists()      # 不会凭空创建新目录
    assert (other / "settings.json").exists()  # 别人的数据原样保留


def test_signature_requires_two_known_keys(tmp_path: Path) -> None:
    d = tmp_path / "任意目录名"
    d.mkdir()
    (d / "settings.json").write_text('{"theme": "dark"}', encoding="utf-8")
    assert not _looks_like_our_data(d)   # 只有通用键：不算
    (d / "settings.json").write_text(
        json.dumps({"theme": "dark", _APP_SETTINGS_KEYS[0]: "m",
                    _APP_SETTINGS_KEYS[1]: 1}), encoding="utf-8")
    assert _looks_like_our_data(d)       # ≥2 个特有键：算


def test_merge_dir_direct(tmp_path: Path) -> None:
    old = tmp_path / "a"
    _make_our_data(old)
    (old / "extra.txt").write_text("e", encoding="utf-8")
    new = tmp_path / "b"
    new.mkdir()  # 无真实数据：允许合并
    (new / "note.txt").write_text("n", encoding="utf-8")
    _merge_dir(old, new)
    assert (new / "extra.txt").read_text(encoding="utf-8") == "e"
    assert (new / "note.txt").read_text(encoding="utf-8") == "n"  # 新目录文件保留
    assert (new / "settings.json").is_file()  # 旧数据并入
    assert not old.exists()


def test_dir_has_real_data_markers(tmp_path: Path) -> None:
    d = tmp_path / "x"
    d.mkdir()
    assert not _dir_has_real_data(d)  # 空目录不算
    (d / "some_dir").mkdir()
    assert not _dir_has_real_data(d)  # 只有子目录也不算
    (d / "audit.log").write_text("", encoding="utf-8")
    assert _dir_has_real_data(d)      # 标记文件出现即为真实数据
