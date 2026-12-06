# -*- coding: utf-8 -*-
"""测试环境隔离：必须在导入 dandanzhushou.config 之前重定向数据目录。"""
import os
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="dandanzhushou_test_"))
os.environ["APPDATA"] = str(_TMP)
os.environ["XDG_CONFIG_HOME"] = str(_TMP)
os.environ["HOME"] = str(_TMP / "home")
Path(_TMP / "home").mkdir(exist_ok=True)
