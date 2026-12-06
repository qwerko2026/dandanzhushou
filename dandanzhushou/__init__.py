"""蛋蛋助手 —— 本地优先的桌面自动化助手。

.. autofunction:: main
"""
from __future__ import annotations

__version__ = "0.1.0"
APP_NAME = "蛋蛋助手"
APP_ID = "蛋蛋助手"
ORG_NAME = "蛋蛋助手"
AGREEMENT_VERSION = "2026-11-29-v4"

__all__ = ["main", "__version__", "APP_NAME"]

# faulthandler 的日志文件句柄：必须保持存活，否则崩溃时无法落盘
_FAULT_FILE = None


def _startup_log_path():
    """启动异常日志路径（与用户数据同目录，失败时仍可反馈给开发者）。

    必须复用 config 的 DATA_DIR：绿色版启用便携数据目录后，崩溃日志也要
    留在软件文件夹内，不能写到目标电脑的 %APPDATA% 留下外部文件。
    """
    try:
        from dandanzhushou.config import DATA_DIR

        return DATA_DIR / "startup_error.log"
    except Exception:  # noqa: BLE001 - 配置不可用时退回系统目录，保证能落盘
        import os
        from pathlib import Path

        base = os.environ.get("APPDATA")
        if not base:
            base = str(Path.home() / "AppData" / "Roaming")
        return Path(base) / APP_ID / "startup_error.log"


def _enable_faulthandler() -> None:
    """捕获原生崩溃（Qt/DLL 段错误等无 Python 异常的闪退），写入启动日志。"""
    global _FAULT_FILE
    try:
        import faulthandler

        log_path = _startup_log_path()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        _FAULT_FILE = open(log_path, "a", encoding="utf-8")
        faulthandler.enable(file=_FAULT_FILE, all_threads=True)
    except Exception:  # noqa: BLE001 - 诊断能力缺失不能影响正常启动
        pass


def _report_startup_failure(exc: BaseException) -> None:
    """启动阶段未捕获异常：写日志并用系统原生消息框提示。

    windowed 打包没有控制台，未处理的异常会让进程无声退出（用户看到「闪退」）。
    这里把堆栈写入 startup_error.log，并弹出一个不依赖 Qt 的提示框，便于定位。
    """
    import sys
    import time
    import traceback

    detail = "".join(
        traceback.format_exception(type(exc), exc, exc.__traceback__))
    log_path = _startup_log_path()
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(time.strftime("[%Y-%m-%d %H:%M:%S]\n") + detail + "\n")
    except OSError:
        pass

    if sys.platform == "win32":
        msg = (f"蛋蛋助手启动失败：\n{exc}\n\n"
               f"错误详情已写入：\n{log_path}\n\n"
               f"请将上述日志文件反馈给开发者以便定位。")
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(
                None, msg, "蛋蛋助手 启动失败", 0x00000010)
        except Exception:  # noqa: BLE001
            pass


def main() -> int:
    """程序入口（延迟导入，保证冷启动速度）。"""
    _enable_faulthandler()
    try:
        from dandanzhushou.app import run

        return run()
    except SystemExit:
        raise
    except BaseException as exc:  # noqa: BLE001 - 启动异常要可见，不能静默闪退
        _report_startup_failure(exc)
        return 1
