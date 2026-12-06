# -*- coding: utf-8 -*-
"""外部大模型后端：OpenAI 兼容 Chat Completions 协议。

任何提供 ``/v1/chat/completions`` 兼容端点的服务均可接入，例如
DeepSeek、通义千问（DashScope 兼容模式）、Moonshot/Kimi、智谱 GLM、
本地部署的 vLLM/Ollama(OpenAI 端口) 等。

隐私与离线说明：本后端默认不启用；仅当用户主动填写地址、模型与密钥后，
才会向**用户指定的那一个地址**发起 HTTPS 请求。对话内容会离开本机，
界面上有明确提示。请求失败时若本地大脑已就绪则离线兜底，否则给出明确
引导，不用关键词规则假装理解。
"""
from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlparse

import requests

from dandanzhushou.ai import plan_prompt

_TIMEOUT_CONNECT = 5
_TIMEOUT_READ = 60


class RemoteLLMError(RuntimeError):
    """外部 AI 调用失败（网络/认证/限流/返回异常）。

    ``fatal=True``：网络、认证、限流、配置类错误——重试也不会好，调用方
    可以熔断一段时间；
    ``fatal=False``：请求成功了，但模型这次没给出可用的 JSON（空回复、
    改写成了说明文、被 token 上限截断）。下一次请求很可能正常，**绝不能
    因此在整个会话里熔断外部 AI**。
    ``retryable=False``：连参数降级都不用试（例如模型名不存在——换
    ``max_tokens`` 写法也救不了，重试只会白白多发请求）。
    """

    def __init__(self, message: str, *, fatal: bool = True,
                 retryable: bool = True) -> None:
        super().__init__(message)
        self.fatal = fatal
        self.retryable = retryable


def normalize_base_url(base_url: str) -> str:
    """把用户填写的地址规范成 ``.../v1``（不带尾斜杠）。

    接受：``https://api.x.com``、``https://api.x.com/``、
    ``https://api.x.com/v1``、``https://api.x.com/v1/``、
    以及已写全的 ``.../v1/chat/completions``。
    """
    url = (base_url or "").strip().rstrip("/")
    if not url:
        raise RemoteLLMError("未配置外部 AI 接口地址")
    if url.endswith("/chat/completions"):
        return url[: -len("/chat/completions")]
    if not url.endswith("/v1"):
        url += "/v1"
    return url


def _find_json_object(text: str) -> dict[str, Any] | None:
    """在任意文本里找出第一个「括号配平且能解析」的 JSON 对象。

    比 ``find('{') .. rfind('}')`` 稳：模型常把 JSON 包在 ```json 代码块里，
    或在前后写解释、甚至解释里出现花括号，直接截取会解析失败。
    字符串内的花括号与转义引号不会被误计。
    """
    depth = 0
    start = -1
    in_str = False
    escape = False
    for i, ch in enumerate(text):
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
            if depth == 0 and start >= 0:
                try:
                    data = json.loads(text[start:i + 1])
                except json.JSONDecodeError:
                    start = -1
                    continue
                if isinstance(data, dict):
                    return data
                start = -1
    return None


def _extract_json(content: str) -> dict[str, Any]:
    if not content or not content.strip():
        raise RemoteLLMError(
            "外部 AI 没有返回任何内容（可能被内容策略拦截，或输出全部消耗在"
            "推理过程上）", fatal=False)
    data = _find_json_object(content)
    if data is not None:
        return data
    raise RemoteLLMError(
        "外部 AI 的回复里没有可解析的 JSON 计划（可能回答成了说明文或"
        f"被输出上限截断）：{content.strip()[:160]}", fatal=False)


class RemoteLLM:
    def __init__(self, base_url: str, api_key: str, model: str,
                 timeout: tuple[float, float] = (_TIMEOUT_CONNECT, _TIMEOUT_READ)) -> None:
        self.base_url = normalize_base_url(base_url)
        if not api_key:
            raise RemoteLLMError("未配置外部 AI API 密钥")
        if not (model or "").strip():
            raise RemoteLLMError("未配置外部 AI 模型名")
        self.api_key = api_key.strip()
        self.model = model.strip()
        self.timeout = timeout
        # 最近一次响应的结束原因（length=被输出上限截断）
        self._last_finish_reason = ""
        # 最近一次调用的 token 用量（服务商返回 usage 时才有值）
        self.last_usage = {"prompt": 0, "completion": 0, "total": 0}

    def _model_hint(self) -> str:
        """模型名相关错误的可执行建议（按接口域名给出该服务商的真实模型名）。"""
        host = urlparse(self.base_url).netloc.lower()
        if "deepseek" in host:
            return ("。DeepSeek 官方可用模型为 deepseek-chat（通用）或 "
                    "deepseek-reasoner（推理），请在「设置 → AI 引擎 → "
                    "模型名称」改成其中一个")
        return "。请到服务商文档核对可用的模型名称"

    @property
    def chat_url(self) -> str:
        return self.base_url + "/chat/completions"

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json"}

    def _payload(self, prompt: str, max_tokens: int,
                 json_mode: bool = True, *,
                 token_key: str = "max_tokens",
                 temperature: bool = True,
                 system: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system",
                 "content": system or plan_prompt.system_prompt()},
                {"role": "user", "content": prompt},
            ],
            token_key: max_tokens,
        }
        if temperature:
            payload["temperature"] = 0.1
        if json_mode:
            # 与内置本地大脑一致的 JSON 采样约束：强制输出合法 JSON 计划，
            # 保证外部 AI 与本地大脑的「数据处理逻辑」一致。个别服务商不
            # 支持该参数会返回 HTTP 400，由 complete_json 降级重试。
            payload["response_format"] = {"type": "json_object"}
        return payload

    def _chat(self, prompt: str, max_tokens: int,
              json_mode: bool = True,
              timeout: tuple[float, float] | None = None,
              *, token_key: str = "max_tokens",
              temperature: bool = True,
              system: str | None = None) -> str:
        try:
            resp = requests.post(
                self.chat_url, headers=self._headers(),
                json=self._payload(prompt, max_tokens, json_mode,
                                   token_key=token_key,
                                   temperature=temperature,
                                   system=system),
                # 超时只经参数传递：对话线程与执行中的重规划线程可能并发复用
                # 同一实例，改实例属性会互相覆盖（长规划请求被套上短超时）
                timeout=timeout or self.timeout)
        except requests.exceptions.RequestException as exc:
            raise RemoteLLMError(f"无法连接外部 AI（{self.base_url}）：{exc}") from exc
        if resp.status_code != 200:
            detail = resp.text[:300].replace("\n", " ")
            low = detail.lower()
            if resp.status_code == 400 and any(k in low for k in (
                    "model not exist", "model_not_found", "does not exist",
                    "invalid model", "unknown model")):
                # 模型名错与「参数不支持」都会返回 400，但处理方式完全不同：
                # 这里直接给出可执行的模型名建议，不再做无谓的参数降级重试
                raise RemoteLLMError(
                    f"模型名「{self.model}」不存在或不可用（HTTP 400）：{detail}"
                    + self._model_hint(), retryable=False)
            hint = {400: "请求参数不被该服务商支持", 401: "密钥无效或已过期",
                    403: "无访问权限", 404: "接口地址或模型名不正确",
                    422: "请求参数不被该服务商支持",
                    429: "触发限流或余额不足"}.get(resp.status_code, "")
            raise RemoteLLMError(
                f"外部 AI 返回 HTTP {resp.status_code}：{hint} {detail}".strip())
        try:
            data = resp.json()
            choice = data["choices"][0]
            message = choice["message"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise RemoteLLMError(f"外部 AI 响应结构异常：{exc}") from exc
        usage = data.get("usage") if isinstance(data, dict) else None
        if isinstance(usage, dict):
            try:
                self.last_usage = {
                    "prompt": int(usage.get("prompt_tokens") or 0),
                    "completion": int(usage.get("completion_tokens") or 0),
                    "total": int(usage.get("total_tokens") or 0),
                }
            except (TypeError, ValueError):
                pass
        self._last_finish_reason = str(choice.get("finish_reason") or "")
        content = message.get("content") or ""
        if not content.strip():
            # 思考型模型/网关可能只把内容放在 reasoning_content；先拿它兜底，
            # 后续仍只认其中可解析的 JSON 对象，不会把推理文字当计划执行
            content = message.get("reasoning_content") or ""
        return content

    def complete_json(self, prompt: str, timeout_s: float | None = None,
                      max_tokens: int = 2048, json_mode: bool = True,
                      system: str | None = None) -> dict[str, Any]:
        """供任务规划调用：返回解析后的计划 dict。

        不同厂商/模型对参数的支持差异很大，这里按阶梯降级（全部在本次调用
        内完成，不会让用户会话失效）：
        1. JSON 模式 + ``max_tokens`` + ``temperature``（主流 OpenAI 兼容）；
        2. 去掉 ``response_format``（部分服务商遇该参数直接 400）；
        3. 改用 ``max_completion_tokens`` 且不带 ``temperature``
           （OpenAI 新模型/o 系列只接受这种写法）；
        4. 若响应因输出上限被截断（finish_reason=length），提高上限再试一次。
        内容类失败（非 JSON/空回复）以 ``fatal=False`` 抛出，调用方不得熔断。
        """
        timeout = (_TIMEOUT_CONNECT, timeout_s or _TIMEOUT_READ)
        ladder = [(json_mode, "max_tokens", True),
                  (False, "max_tokens", True),
                  (False, "max_completion_tokens", False)]
        last: RemoteLLMError | None = None
        for use_json, token_key, use_temp in ladder:
            try:
                content = self._chat(
                    prompt, max_tokens, use_json, timeout,
                    token_key=token_key, temperature=use_temp,
                    system=system)
            except RemoteLLMError as exc:
                if (exc.fatal and getattr(exc, "retryable", True)
                        and ("HTTP 400" in str(exc) or "HTTP 422" in str(exc))):
                    last = exc
                    continue
                raise
            if self._last_finish_reason == "length" and max_tokens < 4096:
                content = self._chat(
                    prompt, 4096, use_json, timeout,
                    token_key=token_key, temperature=use_temp, system=system)
            try:
                return _extract_json(content)
            except RemoteLLMError as exc:
                last = exc
                continue
        assert last is not None
        raise last

    def test_connection(self) -> str:
        """设置页「测试连接」按钮使用，返回一句可展示的结果。"""
        content = self._chat(
            "连通性测试：只回复两个字：正常", max_tokens=16, json_mode=False)
        return content.strip()[:50] or "（服务端未返回内容，但请求已成功）"
