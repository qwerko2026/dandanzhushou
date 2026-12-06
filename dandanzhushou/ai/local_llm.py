# -*- coding: utf-8 -*-
"""可选的本地大模型后端（用户自定义 GGUF / llama.cpp）。

默认规划器是内置的「本地 AI 大脑」（自动下载模型）；当高级用户在设置中
另行指定 GGUF 模型路径、且环境安装了 llama-cpp-python 时，AI 引擎会让该
模型输出 JSON 计划。任何时候都不会发起网络请求；模型不可用时引擎给出
明确引导，不用关键词规则假装理解。
"""
from __future__ import annotations

import json
import os
from typing import Any


def _kv_cache_type() -> int | None:
    """KV 缓存量化类型（Q8_0）；旧版 llama-cpp-python 不支持时返回 None。

    llama-cpp-python 0.3.35 在包根导出 ``GGML_TYPE_Q8_0``，可直接传给
    ``Llama(type_k=..., type_v=...)``。取不到说明版本偏旧：调用方退回默认
    F16 KV，绝不让内存优化参数成为模型加载失败的原因。
    """
    try:
        from llama_cpp import GGML_TYPE_Q8_0  # type: ignore
        return int(GGML_TYPE_Q8_0)
    except Exception:  # noqa: BLE001
        return None


class LocalLLMUnavailable(RuntimeError):
    """本地模型不可用（未安装依赖 / 未配置路径 / 加载失败）。"""


class LocalLLM:
    def __init__(self, model_path: str, n_ctx: int = 4096) -> None:
        if not model_path:
            raise LocalLLMUnavailable("未配置本地模型路径")
        try:
            from llama_cpp import Llama  # type: ignore
        except ImportError as exc:
            raise LocalLLMUnavailable(
                "本地模型组件未就绪（llama-cpp-python 缺失），"
                "请安装组件或改用默认的本地 AI 大脑"
            ) from exc
        # Qwen3 系列默认混合思考模式（先输出 </think> 推理链）：规划任务只需
        # 直接的 JSON，思考链会拖慢 decode 且被 JSON grammar 截断反而降质。
        # llama-cpp-python 0.3.35 的 create_chat_completion 不接受
        # chat_template_kwargs，故用 Qwen3 模板官方支持的 /no_think 标签。
        self._is_qwen3 = "qwen3" in os.path.basename(model_path).lower()
        try:
            # 针对 8GB 内存 / 纯 CPU 的保守参数
            kwargs = dict(
                model_path=model_path,
                n_ctx=n_ctx,
                n_threads=max(2, min(4, (os.cpu_count() or 4))),
                n_gpu_layers=0,
                # n_batch 只影响 prompt prefill 的批大小：4 物理核上 256→512
                # 实测安全，长系统提示的首 token 等待明显缩短
                n_batch=512,
                verbose=False,
            )
            # KV 缓存量化为 Q8_0：Qwen3-1.7B 在 4096 上下文下 F16 KV 约占
            # 448MB，Q8_0 减半到约 224MB，而规划类短输出的精度损失可忽略
            # ——这是 8GB 机器上把模型总占用压进 1.9GB 的关键。
            kv_type = _kv_cache_type()
            if kv_type is not None:
                kwargs["type_k"] = kv_type
                kwargs["type_v"] = kv_type
            try:
                self._llm = Llama(**kwargs)
            except (TypeError, ValueError):
                # 旧版 llama-cpp-python 不认识 type_k/type_v：退回默认 F16
                # KV，绝不因优化参数让模型加载整体失败。
                for k in ("type_k", "type_v"):
                    kwargs.pop(k, None)
                self._llm = Llama(**kwargs)
        except Exception as exc:  # noqa: BLE001
            raise LocalLLMUnavailable(f"本地模型加载失败：{exc}") from exc

    def _messages(self, user_prompt: str) -> list[dict[str, str]]:
        from dandanzhushou.ai import plan_prompt
        user = user_prompt + ("\n/no_think" if self._is_qwen3 else "")
        return [{"role": "system", "content": plan_prompt.system_prompt()},
                {"role": "user", "content": user}]

    def warmup(self) -> None:
        """在模型线程内预热：完整跑一次最短真实规划请求直到自然 EOS，
        让长 system/能力清单完成 prefill、采样器与分配器进入稳态，之后用户
        首条消息只需增量 prefill。

        关键：绝不能用 max_tokens=1 只生成半个「{」——llama-cpp-python 0.3.35
        的上下文前缀缓存会把下一次正式调用误判为对半截输出的「续写」，直接
        补出空 {} 计划（实测 Qwen3-4B 因此所有请求退化为空计划）。
        """
        self._llm.create_chat_completion(
            messages=self._messages("打开记事本"),
            temperature=0.0,
            max_tokens=128,
            response_format={"type": "json_object"},
        )

    def complete_json(self, prompt: str, timeout_s: float = 90.0) -> dict[str, Any]:
        # timeout_s 仅为与外部后端保持统一签名：llama-cpp-python >=0.3 的
        # create_chat_completion 已无 timeout 参数，本地 CPU 推理由 max_tokens
        # 限定生成长度，不会无限挂起
        try:
            data = self._complete_once(prompt, temperature=0.1)
        except LocalLLMUnavailable:
            data = None
        if not data:
            # 两类自愈场景共用一次重试（CPU 上不重试更多次以免等待翻倍）：
            # ①低温度 + GBNF 下偶发「1 token 早退」输出 {}（Qwen3-1.7B 约半数
            #   歧义请求命中）；②复杂 advise/clarify 的中文较长时首次采样在
            #   max_tokens 处被截成未闭合 JSON（实测麦当劳积分场景 600+ 字符）。
            # 提高温度后采样通常更短更直接；{} 在三态协议里永远不是合法答案。
            data = self._complete_once(prompt, temperature=0.35)
        return data

    def _complete_once(self, prompt: str, temperature: float) -> dict[str, Any]:
        resp = self._llm.create_chat_completion(
            messages=self._messages(prompt),
            temperature=temperature,
            # 1-5 步计划约 40-300 token，但模型对复杂需求会写较长的中文
            # advise/clarify（实测 600+ 字符 ≈ 400+ token），384 会把 JSON
            # 截成未闭合字符串；512 覆盖该场景，正常计划闭合 } 后即 EOS 提前
            # 结束，不付满额时间
            max_tokens=512,
            # 从 token 采样层强制合法 JSON（小模型约 1/3 概率输出缺括号的
            # 坏 JSON，重试成本高，GBNF 约束一劳永逸）
            response_format={"type": "json_object"},
        )
        # 取值/清洗异常也要归一到 LocalLLMUnavailable：否则会绕过 complete_json
        # 的双温度自愈重试，直接以「推理失败」告终
        try:
            content = resp["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError) as exc:
            raise LocalLLMUnavailable(f"模型响应结构异常：{exc}") from exc
        start, end = content.find("{"), content.rfind("}")
        if start < 0 or end <= start:
            raise LocalLLMUnavailable("模型未返回 JSON")
        try:
            return json.loads(content[start:end + 1])
        except json.JSONDecodeError as exc:
            # 最常见原因是输出在 max_tokens 处被截断（字符串未闭合）
            raise LocalLLMUnavailable(f"模型返回的 JSON 不完整：{exc}") from exc
