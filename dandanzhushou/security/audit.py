# -*- coding: utf-8 -*-
"""安全审计日志（JSONL）。

铁律：审计日志只记录 *事件类型与分类*，绝不记录请求原文、密码、路径参数
等敏感内容。需要关联时仅记录 SHA-256 摘要前 12 位（不可逆）。
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from dandanzhushou.config import AUDIT_FILE

_lock = threading.Lock()
_recent: deque[dict[str, Any]] = deque(maxlen=500)

# 受支持的事件类型（白名单，避免自由文本带入敏感信息）
EVENTS = {
    "APP_START", "APP_EXIT",
    "AGREEMENT_ACCEPTED",
    "SAFETY_BLOCK",          # 违法/违规请求被拦截
    # 高危但可能合法的请求转用户确认；规则文件损坏回退内置词表
    "SAFETY_REVIEW", "SAFETY_RULES_FALLBACK",
    "VAULT_ADD", "VAULT_UPDATE", "VAULT_DELETE", "VAULT_EXPORT", "VAULT_CLEAR",
    "VAULT_ACCESS",
    "TASK_RUN", "TASK_SAVE", "TASK_IMPORT", "TASK_EXPORT", "TASK_DELETE",
    "API_START", "API_CALL", "API_DENIED", "API_RATE_LIMITED",
    "PERMISSION_DENIED",
    "SETTINGS_CHANGE",
    # 屏幕识别：仅记录发生过读取与识别到的行数，绝不含画面/文字内容
    "SCREEN_OCR",
    # 融合感知（控件树+OCR+形状）：仅记元素数量；凭据询问：仅记站点摘要
    "VISION_FUSE", "CREDENTIAL_PROMPT",
    # 观察-重规划闭环：仅记次数/替代步骤数/元素数量，不含屏幕文字内容
    "AGENT_REPLAN",
    # 人工介入等待：仅记发生次数/等待秒数，不含提示语等屏幕内容
    "USER_INTERACTION", "USER_INTERACTION_TIMEOUT",
    # 实时验证码扫描命中：仅记事件本身，不记屏幕文字内容
    "CAPTCHA_DETECTED",
    # 本地大脑：只记录下载/加载成功失败这类运维事件，不记录对话内容
    "BRAIN_DOWNLOAD", "BRAIN_LOAD_FAILED",
    # 推理失败（异常/内存中止）、输出无法解析、few-shot 示例回声：
    # 仅记错误摘要或事件本身，绝不记录提示词与用户话术
    "BRAIN_PLAN_FAILED", "BRAIN_PLAN_EMPTY", "BRAIN_PLAN_ECHO",
    # 规划器空决策时的确定性兜底：仅记事件本身，不记录话术或 URL
    "PLAN_RECOVERY",
    # 显式本地文件指令（打开/重命名/移动/复制）：只记事件本身，不记路径
    "PLAN_FILE_COMMAND",
    # 规划器动作点自检触发的一次修正重规划：仅记次数，不含话术内容
    "PLAN_SELFCRITIC",
    # 用户已回答追问、模型却重复同一个 clarify 问题（死循环拦截）
    "PLAN_CLARIFY_LOOP",
    # 网页访问失败：仅记原因码与 URL 摘要，不含页面内容
    "WEB_ACCESS_FAIL",
    # 智能搜索选定替代入口：只记候选序号/数量与校验结论，不含页面内容
    "WEB_AI_MIRROR",
    # 外部 AI 真实调用：只记用途分类与 token 用量，绝不含提示词/回复内容
    "REMOTE_AI_CALL",
    # 计划层（P3）：仅记事件类型与数量，不含任务内容
    "PLAN_SUBMIT", "PLAN_CANCEL", "PLAN_FAIL_FAST", "PLAN_DEP_BLOCKED",
    # 支付宝接入：只记动作类型，不记金额、账单内容与密钥
    "ALIPAY",
}


def digest(text: str) -> str:
    """仅用于去重/关联的短摘要（不可逆，不可还原原文）。"""
    return hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()[:12]


def record(event: str, category: str = "", ref_digest: str = "",
           extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """写入一条审计记录。

    :param event: 必须在 EVENTS 白名单内
    :param category: 预定义分类，例如 violence / drugs / hacking
    :param ref_digest: 关联对象短摘要，而非内容本身
    """
    if event not in EVENTS:
        raise ValueError(f"未知审计事件类型: {event}")
    entry = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
        "event": event,
        "category": category[:64],
        "ref": ref_digest[:12],
    }
    if extra:
        # 仅允许白名单键，杜绝敏感内容
        for k in ("role", "endpoint", "method", "success", "task_count",
                  "lines", "elements", "sites", "error", "bytes",
                  "attempt", "steps", "timeout_s", "waited_s", "rule_id",
                  "agent_id", "tokens", "total_tokens"):
            if k in extra:
                if k in ("lines", "elements", "sites", "timeout_s", "waited_s",
                         "tokens", "total_tokens"):
                    try:
                        entry[k] = int(extra[k])
                    except (TypeError, ValueError):
                        continue  # 调用方传了非数值：丢弃该字段而非整体失败
                elif k == "error":
                    entry[k] = str(extra[k])[:200]  # 错误信息截断，不带对话内容
                elif k == "rule_id":
                    entry[k] = str(extra[k])[:64]   # 规则标识来自数据文件，同样截断
                else:
                    entry[k] = extra[k]
    try:
        line = json.dumps(entry, ensure_ascii=False)
    except (TypeError, ValueError):
        # extra 里混入不可序列化对象时降级写最小条目：审计不能比业务先崩
        entry = {"ts": entry["ts"], "event": event,
                 "category": entry["category"], "ref": entry["ref"],
                 "error": "extra_unserializable"}
        line = json.dumps(entry, ensure_ascii=False)
    with _lock:
        _recent.appendleft(entry)
        try:
            with open(AUDIT_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            # 盘满/文件被占用时绝不能让业务流跟着中断（否则任务页会卡在
            # 「运行中」、凭据操作半途抛错）：内存最近记录仍保留，磁盘留痕
            # 本次只能放弃
            pass
    return entry


def read_tail(limit: int = 300) -> list[dict[str, Any]]:
    """读取最近的审计记录（供界面展示）。"""
    with _lock:
        if _recent:
            return list(_recent)[:limit]
        records: deque[dict[str, Any]] = deque(maxlen=limit)
    path: Path = AUDIT_FILE
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines()[-limit:]:
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return list(reversed(records))


def clear_all() -> None:
    """清空全部审计记录：同时截断磁盘文件与进程内最近记录缓存。

    只清文件不清内存时，read_tail 仍会返回本次运行期内的记录，用户在
    「清空日志 / 一键清除全部数据」后会看到记录还在。
    """
    with _lock:
        _recent.clear()
        AUDIT_FILE.write_text("", encoding="utf-8")
