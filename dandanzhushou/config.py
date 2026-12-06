# -*- coding: utf-8 -*-
"""全局配置与用户数据目录管理。

所有用户数据统一存放于平台标准应用数据目录：
- Windows: %APPDATA%/蛋蛋助手
- macOS  : ~/Library/Application Support/蛋蛋助手
- Linux  : ~/.config/dandanzhushou
"""
from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from dandanzhushou import APP_ID, AGREEMENT_VERSION


_REAL_DATA_MARKERS = ("settings.json", "vault.dat", "key.protected",
                      "ai_remote.key", "audit.log")

# settings.json 中本应用特有的配置键——用于按「内容签名」识别本应用的数据
# 目录（软件更名前的旧目录也能被找到，代码里无需出现任何旧名称）
_APP_SETTINGS_KEYS = ("local_brain_model", "step_delay_ms", "human_like_input")


def _dir_has_real_data(d: Path) -> bool:
    """目录里是否有真实用户数据（Qt 等会预先创建空壳目录，不能只看存在性）。"""
    return any((d / m).exists() for m in _REAL_DATA_MARKERS)


def _looks_like_our_data(d: Path) -> bool:
    """目录是否为本应用的数据目录：settings.json 含本应用特有配置键。

    按「内容签名」而不是目录名识别，即使软件更名导致目录名改变，
    旧版数据目录依然能被找到并合并进来。"""
    s = d / "settings.json"
    if not s.is_file():
        return False
    try:
        raw = json.loads(s.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(raw, dict):
        return False
    return sum(1 for k in _APP_SETTINGS_KEYS if k in raw) >= 2


def _merge_dir(old: Path, new: Path) -> None:
    """把 old 的内容逐项搬进 new（一次性合并，搬空后删除旧目录壳）。

    Qt 自身会先创建 %APPDATA%/<应用名>/ 子目录（Qt 配置/缓存等），
    因此「新目录已存在」不代表已有用户数据：新目录里没有任何真实数据
    文件时，把旧目录内容逐项合并进去；同名空目录让位给旧数据，同名
    非空文件保留新目录版本。合并失败（如被占用）不阻塞启动，剩余内容
    留在旧目录，下次启动继续。
    """
    if not old.is_dir() or _dir_has_real_data(new):
        return
    new.mkdir(parents=True, exist_ok=True)
    for item in list(old.iterdir()):
        dst = new / item.name
        if dst.exists():
            if dst.is_dir() and not any(dst.iterdir()):
                try:
                    dst.rmdir()  # 新目录同名空壳让位给旧数据
                except OSError:
                    continue
            else:
                continue
        for _ in range(3):
            try:
                os.rename(item, dst)
                break
            except OSError:
                time.sleep(0.3)
    try:
        old.rmdir()  # 搬空后删除旧目录壳（失败无害）
    except OSError:
        pass


def _migrate_legacy_data_dirs(new: Path) -> None:
    """在 new 的同级目录中寻找本应用旧版数据目录并合并到 new。

    通过内容签名（settings.json 特有配置键）识别，与目录名无关；
    new 已有真实数据（或本身已带有本应用签名）时不动。"""
    if _dir_has_real_data(new) or _looks_like_our_data(new):
        return  # 新目录已有真实数据，不动
    parent = new.parent
    if not parent.is_dir():
        return
    for d in list(parent.iterdir()):
        if d.is_dir() and d != new and _looks_like_our_data(d):
            _merge_dir(d, new)


def _portable_data_dir() -> Path | None:
    """绿色版便携数据目录：可执行文件同级的「用户数据」存在时优先使用。

    这样设置、任务、凭据、模型都留在软件文件夹内，复制整个文件夹即可迁移，
    也不会在目标电脑的 %APPDATA% 留下数据。
    """
    if not getattr(sys, "frozen", False):
        return None
    try:
        base = Path(sys.executable).resolve().parent
    except OSError:
        return None
    candidate = base / "用户数据"
    return candidate if candidate.is_dir() else None


def _user_data_dir() -> Path:
    portable = _portable_data_dir()
    if portable is not None:
        return portable
    if sys.platform == "win32":
        root = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        d = Path(root) / APP_ID
        _migrate_legacy_data_dirs(d)
        return d
    if sys.platform == "darwin":
        sup = Path.home() / "Library" / "Application Support"
        d = sup / APP_ID
        _migrate_legacy_data_dirs(d)
        return d
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    d = Path(base) / "dandanzhushou"
    _migrate_legacy_data_dirs(d)
    return d


DATA_DIR = _user_data_dir()
TASKS_DIR = DATA_DIR / "tasks"
WEB_DATA_DIR = DATA_DIR / "web_profile"          # 内置浏览器持久化会话（WebView2）
EXPORT_DIR = DATA_DIR / "exports"
SETTINGS_FILE = DATA_DIR / "settings.json"
VAULT_FILE = DATA_DIR / "vault.dat"              # AES-256-GCM 密文
KEY_FILE = DATA_DIR / "key.protected"            # DPAPI/文件权限保护的主密钥
REMOTE_KEY_FILE = DATA_DIR / "ai_remote.key"     # 外部 AI API 密钥（AES-256-GCM 密文）
ALIPAY_SECRET_FILE = DATA_DIR / "alipay_secrets.enc"  # 支付宝应用私钥/公钥/令牌（密文）
AUDIT_FILE = DATA_DIR / "audit.log"              # JSONL 审计日志（无敏感内容）
AGREEMENT_FLAG = DATA_DIR / "agreement.json"
CERT_DIR = DATA_DIR / "certs"

for _d in (DATA_DIR, TASKS_DIR, WEB_DATA_DIR, EXPORT_DIR, CERT_DIR):
    _d.mkdir(parents=True, exist_ok=True)


@dataclass
class Settings:
    """用户可配置项（明文存储，不含任何敏感信息）。"""

    theme: str = "light"                          # light / dark
    role: str = "standard"                        # admin / standard（最小权限默认）
    ai_enabled: bool = True
    # AI 后端：brain=本地 AI 大脑（默认，离线 GGUF）；local=自定义 GGUF；
    # remote=外部 OpenAI 兼容 API。旧版 rule（关键词规则引擎）已移除，
    # 加载旧配置时自动迁移为 brain。
    ai_backend: str = "brain"
    local_model_path: str = ""                    # 可选自定义 GGUF（local 后端）
    # 本地 AI 大脑：开启后自动下载并常驻一个小型语言模型，由模型自己做语义
    # 理解与任务规划（无关键词规则）。模型文件下载就绪后即为离线规划器；
    # remote 后端下也作为断网/外部服务失败时的离线兜底
    local_brain_enabled: bool = False
    local_brain_model: str = "qwen3-1.7b-q4km"
    # 外部 AI（OpenAI 兼容 /chat/completions，如 DeepSeek、通义千问、Kimi、智谱等）
    remote_base_url: str = ""                     # 如 https://api.deepseek.com/v1
    remote_model: str = ""                        # 如 deepseek-chat
    # 与内置大脑对齐：带 response_format 强制合法 JSON（服务商不支持时自动降级）
    remote_json_mode: bool = True
    # 本地开放 API
    api_enabled: bool = False
    api_host: str = "127.0.0.1"                   # 默认仅本机回环
    api_port: int = 19527
    api_tls: bool = True                          # 启用后自动生成自签证书，TLS 1.3
    api_token: str = ""                           # Bearer Token，首次启用时生成
    # 合规
    agreement_accepted: bool = False
    agreement_version: str = ""
    onboarding_done: bool = False
    # 自动化偏好
    delete_to_trash: bool = True                  # 默认回收站删除，更安全
    step_delay_ms: int = 150                      # 步骤间延时，便于观察/降负载
    input_control_enabled: bool = False           # 系统级键鼠控制，需用户显式开启
    # 拟人化操作：贝塞尔鼠标轨迹 + 变速逐字键入（关闭后为即时移动/匀速输入）
    human_like_input: bool = True
    # 屏幕实时识别（Windows 本机 OCR）：默认关闭，需用户显式授权；
    # 截图与识别全程本机完成，图像从不上传，外部 AI 仅收到识别后的文字
    screen_vision_enabled: bool = False
    # 内置网络加速：本地智能代理（DoH 解析纠偏 + 多 IP 优选 + 失败换线），
    # 解决网站「有时能打开、有时打不开」。不依赖任何外部节点，需重启生效
    net_boost: bool = True
    # 可选：你自己已有的加速器/代理地址（如 http://127.0.0.1:7890）。
    # 填了就优先走它，内置智能代理不再启用；需重启生效
    proxy_url: str = ""
    # 数据保留（天）。0 = 永久保存，直到用户主动清除
    retention_days: int = 0
    # 支付宝开放平台接入（APPID 等非敏感项明文；私钥与令牌在 alipay_secrets.enc）
    alipay_app_id: str = ""
    alipay_gateway: str = "https://openapi.alipaydev.com/gateway.do"  # 默认沙箱
    alipay_redirect_uri: str = "http://127.0.0.1:8765/alipay/callback"
    alipay_bill_type: str = "signcustomer"        # signcustomer 资金变动 / trade 收单

    @classmethod
    def load(cls) -> "Settings":
        if SETTINGS_FILE.exists():
            try:
                raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
                known = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__}
                settings = cls(**known)
                # 旧版「内置离线规则引擎」已移除：rule 统一迁移到本地大脑
                if settings.ai_backend == "rule":
                    settings.ai_backend = "brain"
                return settings
            except (json.JSONDecodeError, TypeError, ValueError):
                pass
        return cls()

    def save(self) -> None:
        SETTINGS_FILE.write_text(
            json.dumps(asdict(self), ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def agreement_current(self) -> bool:
        return (
            self.agreement_accepted
            and self.agreement_version == AGREEMENT_VERSION
        )
