# -*- coding: utf-8 -*-
"""蛋蛋助手 官方 Python SDK。

依赖：requests
用法：
    from dandanzhushou_client import 蛋蛋助手

    client = 蛋蛋助手(token="在 设置-开放API 中查看", base_url="https://127.0.0.1:19527/api/v1")
    print(client.health())
    plan = client.chat("打开 https://example.com 并截图")
    if plan["task"]:
        client.create_task(plan["task"])
"""
from __future__ import annotations

import json
from typing import Any

import requests

__all__ = ["蛋蛋助手"]


class 蛋蛋助手:
    def __init__(self, token: str,
                 base_url: str = "https://127.0.0.1:19527/api/v1",
                 ca_file: str | None = None,
                 timeout: float = 10.0) -> None:
        """
        :param token: 客户端「设置 → 开放 API」中生成的 Bearer Token
        :param base_url: API 根地址（TLS 关闭时改为 http://127.0.0.1:端口/api/v1）
        :param ca_file: 自签场景可显式信任客户端生成的证书
            （证书路径：%APPDATA%/蛋蛋助手/certs/localhost.crt）；
            仅在本机回环测试时可设 verify=False（不推荐）。
        """
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._session = requests.Session()
        self._session.headers["Authorization"] = f"Bearer {token}"
        if base_url.startswith("https"):
            self._session.verify = ca_file if ca_file else True

    # ------------------------------------------------------------------
    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        resp = self._session.request(
            method, f"{self.base_url}{path}", timeout=self.timeout, **kwargs)
        if resp.status_code >= 400:
            try:
                detail = resp.json()
            except ValueError:
                detail = resp.text
            raise requests.HTTPError(f"{resp.status_code}: {detail}", response=resp)
        if not resp.content:
            return None
        return resp.json()

    # ---- 系统 ----
    def health(self) -> dict:
        return self._request("GET", "/health")

    # ---- 任务 ----
    def list_tasks(self) -> dict:
        return self._request("GET", "/tasks")

    def get_task(self, task_id: str) -> dict:
        return self._request("GET", f"/tasks/{task_id}")

    def create_task(self, task: dict) -> dict:
        return self._request("POST", "/tasks",
                             data=json.dumps(task, ensure_ascii=False).encode("utf-8"),
                             headers={"Content-Type": "application/json"})

    def delete_task(self, task_id: str) -> dict:
        return self._request("DELETE", f"/tasks/{task_id}")

    # ---- AI 对话规划 ----
    def chat(self, message: str) -> dict:
        return self._request("POST", "/chat", json={"message": message})

    # ---- 执行 ----
    def run_task(self, task_id: str) -> str:
        return self._request("POST", f"/tasks/{task_id}/run")["job_id"]

    def get_job(self, job_id: str) -> dict:
        return self._request("GET", f"/jobs/{job_id}")

    def wait_job(self, job_id: str, poll: float = 0.5, timeout: float = 300) -> dict:
        import time

        deadline = time.time() + timeout
        while time.time() < deadline:
            job = self.get_job(job_id)
            if job["state"] in ("done", "failed"):
                return job
            time.sleep(poll)
        raise TimeoutError("任务执行等待超时")


if __name__ == "__main__":
    # 自测：python dandanzhushou_client.py <token>
    import sys

    if len(sys.argv) < 2:
        print("用法: python dandanzhushou_client.py <token> [base_url]")
        raise SystemExit(1)
    c = 蛋蛋助手(token=sys.argv[1],
                   base_url=sys.argv[2] if len(sys.argv) > 2
                   else "https://127.0.0.1:19527/api/v1")
    print(c.health())
