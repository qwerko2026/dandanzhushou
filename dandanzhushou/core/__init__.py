# -*- coding: utf-8 -*-
"""核心业务模型：任务、步骤及其参数 Schema。"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field, asdict
from typing import Any


# ---------------------------------------------------------------------------
# 步骤参数 Schema：(参数键, 显示名, 类型, 说明)。类型：text/path/longtext/int/bool
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ParamSpec:
    key: str
    label: str
    kind: str = "text"
    placeholder: str = ""


STEP_SCHEMAS: dict[str, dict[str, Any]] = {
    # ---- 文件操作 ----
    "file_copy": {
        "label": "复制文件/文件夹", "category": "文件",
        "params": [
            ParamSpec("src", "源路径", "path", "C:/data/a.txt"),
            ParamSpec("dst", "目标路径（目录）", "path", "D:/backup/"),
        ],
    },
    "file_move": {
        "label": "移动文件/文件夹", "category": "文件",
        "params": [
            ParamSpec("src", "源路径", "path"),
            ParamSpec("dst", "目标路径（目录）", "path"),
        ],
    },
    "file_rename": {
        "label": "重命名", "category": "文件",
        "params": [
            ParamSpec("src", "文件/文件夹路径", "path"),
            ParamSpec("new_name", "新名称", "text", "newname.txt"),
        ],
    },
    "file_delete": {
        "label": "删除（默认进回收站）", "category": "文件",
        "params": [
            ParamSpec("src", "路径", "path"),
            ParamSpec("permanent", "永久删除（不进回收站）", "bool"),
        ],
    },
    "file_open": {
        "label": "打开文件/文件夹（默认程序）", "category": "文件",
        "params": [ParamSpec("src", "文件或文件夹路径", "path", "C:/data/说明.txt")],
    },
    # ---- 网页自动化（基于 Edge WebView2）----
    "web_open": {
        "label": "打开网页", "category": "网页",
        "params": [ParamSpec("url", "网址", "text", "https://example.com")],
    },
    "web_search": {
        "label": "网页搜索（自动挑选并打开可用入口）", "category": "网页",
        "params": [
            ParamSpec("query", "搜索关键词", "text", "猫咪视频"),
            ParamSpec("site", "站点（bilibili/douyin/zhihu/baidu/bing/taobao/jd/留空=必应·Edge 内置）",
                      "text", "bilibili"),
            ParamSpec("open", "打开方式：留空或 ai=自动挑选候选、"
                      "评估可信度后打开可用入口（镜像/替代入口场景）；"
                      "0=只停在结果页；数字=直接打开第 N 条",
                      "text", "ai"),
        ],
    },
    "web_fill": {
        "label": "自动填表", "category": "网页",
        "params": [
            ParamSpec("selector", "CSS 选择器", "text", "#username"),
            ParamSpec("value", "填入内容（凭据可用 ${站点名} 引用凭据库）", "text"),
        ],
    },
    "web_click": {
        "label": "点击元素", "category": "网页",
        "params": [ParamSpec("selector", "CSS 选择器", "text", "button.submit")],
    },
    "web_screenshot": {
        "label": "页面截图", "category": "网页",
        "params": [
            ParamSpec("path", "保存路径（留空自动保存到导出目录）", "path"),
        ],
    },
    "web_extract": {
        "label": "提取页面内容", "category": "网页",
        "params": [
            ParamSpec("selector", "CSS 选择器（留空提取整页文本）", "text"),
            ParamSpec("attr", "属性名（留空取文本，如 href/src）", "text"),
            ParamSpec("save_path", "另存为文件（留空仅输出到日志）", "path"),
        ],
    },
    # ---- 应用与窗口控制 ----
    "app_start": {
        "label": "启动程序", "category": "应用",
        "params": [
            ParamSpec("target", "程序路径或命令", "text", "notepad 或 C:/app/a.exe"),
            ParamSpec("args", "启动参数（可选）", "text"),
        ],
    },
    "app_close": {
        "label": "关闭程序", "category": "应用",
        "params": [ParamSpec("process_name", "进程名/窗口标题", "text", "notepad.exe")],
    },
    "window_focus": {
        "label": "激活窗口", "category": "应用",
        "params": [ParamSpec("title", "窗口标题（包含匹配）", "text", "记事本")],
    },
    "window_move_resize": {
        "label": "窗口位置与大小", "category": "应用",
        "params": [
            ParamSpec("title", "窗口标题（包含匹配）", "text"),
            ParamSpec("x", "X 坐标", "int", "0"),
            ParamSpec("y", "Y 坐标", "int", "0"),
            ParamSpec("width", "宽度", "int", "1280"),
            ParamSpec("height", "高度", "int", "720"),
        ],
    },
    "window_list": {
        "label": "列出所有窗口（观察）", "category": "应用",
        "params": [
            ParamSpec("include_minimized", "包含最小化的窗口", "bool", "true"),
        ],
    },
    "window_set_state": {
        "label": "窗口最小化/最大化/恢复", "category": "应用",
        "params": [
            ParamSpec("title", "窗口标题（包含匹配）", "text", "记事本"),
            ParamSpec("state", "状态（minimize/maximize/restore）", "text", "minimize"),
        ],
    },
    # ---- 屏幕视觉识别（Windows 本机 OCR，识别文字与坐标，截图不出本机）----
    "screen_wait_text": {
        "label": "等待屏幕文字出现", "category": "视觉",
        "params": [
            ParamSpec("text", "要等待的文字（屏幕原文，如 登录）", "text"),
            ParamSpec("timeout_s", "超时秒数", "int", "15"),
            ParamSpec("contains", "包含匹配即可（取消勾选则要求完全一致）", "bool", "true"),
        ],
    },
    "screen_click_text": {
        "label": "识别屏幕文字并点击", "category": "视觉",
        "params": [
            ParamSpec("text", "要点击的文字（屏幕原文，如 确定）", "text"),
            ParamSpec("contains", "包含匹配即可（取消勾选则要求完全一致）", "bool", "true"),
            ParamSpec("index", "命中第几个（从 1 开始）", "int", "1"),
            ParamSpec("button", "鼠标键（left/right/middle）", "text", "left"),
            ParamSpec("clicks", "点击次数（2=双击）", "int", "1"),
            ParamSpec("timeout_s", "找不到时重试秒数（等待界面加载）", "int", "8"),
        ],
    },
    "screen_read": {
        "label": "读取屏幕文字（OCR）", "category": "视觉",
        "params": [
            ParamSpec("keyword", "只保留包含该文字的行（留空=识别全部）", "text"),
        ],
    },
    "screen_wait_element": {
        "label": "等待界面元素出现", "category": "视觉",
        "params": [
            ParamSpec("text", "元素文字（屏幕原文，可留空配合类型）", "text", "登录"),
            ParamSpec("type", "类型提示（按钮/输入框/链接，可留空）", "text"),
            ParamSpec("index", "命中第几个（从 1 开始）", "int", "1"),
            ParamSpec("contains", "包含匹配即可", "bool", "true"),
            ParamSpec("timeout_s", "超时秒数", "int", "15"),
        ],
    },
    "screen_click_element": {
        "label": "识别界面元素并点击", "category": "视觉",
        "params": [
            ParamSpec("text", "元素文字（屏幕原文；无文字区域留空）", "text", "确定"),
            ParamSpec("type", "类型提示（按钮/输入框/链接，可留空）", "text"),
            ParamSpec("index", "命中第几个（从 1 开始）", "int", "1"),
            ParamSpec("contains", "包含匹配即可", "bool", "true"),
            ParamSpec("button", "鼠标键（left/right/middle）", "text", "left"),
            ParamSpec("clicks", "点击次数（2=双击）", "int", "1"),
            ParamSpec("timeout_s", "找不到时重试秒数", "int", "8"),
        ],
    },
    # ---- 系统级键鼠控制（真实硬件输入，可操作任意桌面程序）----
    "input_mouse_move": {
        "label": "鼠标移动到坐标", "category": "键鼠",
        "params": [
            ParamSpec("x", "X 坐标（屏幕像素）", "int", "640"),
            ParamSpec("y", "Y 坐标（屏幕像素）", "int", "360"),
        ],
    },
    "input_mouse_click": {
        "label": "鼠标点击", "category": "键鼠",
        "params": [
            ParamSpec("x", "X 坐标（留空=当前位置）", "text", ""),
            ParamSpec("y", "Y 坐标（留空=当前位置）", "text", ""),
            ParamSpec("button", "按键（left/right/middle）", "text", "left"),
            ParamSpec("clicks", "点击次数（2=双击）", "int", "1"),
        ],
    },
    "input_mouse_drag": {
        "label": "鼠标拖拽", "category": "键鼠",
        "params": [
            ParamSpec("x1", "起点 X", "int", "100"),
            ParamSpec("y1", "起点 Y", "int", "100"),
            ParamSpec("x2", "终点 X", "int", "400"),
            ParamSpec("y2", "终点 Y", "int", "100"),
            ParamSpec("duration_ms", "拖拽时长（毫秒）", "int", "400"),
            ParamSpec("button", "按键（left/right/middle）", "text", "left"),
        ],
    },
    "input_mouse_scroll": {
        "label": "鼠标滚轮", "category": "键鼠",
        "params": [
            ParamSpec("amount", "滚动格数（正=向上，负=向下）", "int", "3"),
            ParamSpec("x", "X 坐标（留空=当前位置）", "text", ""),
            ParamSpec("y", "Y 坐标（留空=当前位置）", "text", ""),
        ],
    },
    "input_type": {
        "label": "键盘输入文本", "category": "键鼠",
        "params": [
            ParamSpec("text", "要输入的文本（支持中文，回车用单独的按键步骤）", "longtext"),
            ParamSpec("x", "先点击的 X（留空=不点击直接输入）", "text", ""),
            ParamSpec("y", "先点击的 Y（留空=不点击直接输入）", "text", ""),
        ],
    },
    "input_key": {
        "label": "按单个键", "category": "键鼠",
        "params": [ParamSpec("key", "键名", "text", "enter")],
    },
    "input_hotkey": {
        "label": "按组合键", "category": "键鼠",
        "params": [ParamSpec("keys", "组合键", "text", "ctrl+c")],
    },
    "input_screen_capture": {
        "label": "整屏截图留证", "category": "键鼠",
        "params": [
            ParamSpec("path", "保存路径（留空自动保存到导出目录）", "path"),
        ],
    },
    # ---- 通用 ----
    "wait": {
        "label": "等待", "category": "通用",
        "params": [ParamSpec("seconds", "秒", "int", "1")],
    },
    "user_interaction": {
        "label": "等待用户手动操作", "category": "通用",
        "params": [
            ParamSpec("prompt", "操作指引（告诉用户要做什么，如：页面出现验证码请手动完成）", "longtext", "页面出现验证码，请手动完成人机验证"),
            ParamSpec("timeout_s", "等待超时秒数", "int", "120"),
            ParamSpec("check_text", "完成后应出现的屏幕文字（留空则只靠手动确认）", "text", ""),
        ],
    },
}

CATEGORY_ORDER = ["文件", "网页", "应用", "视觉", "键鼠", "通用"]


@dataclass
class Step:
    """自动化任务中的单个步骤。"""

    type: str
    params: dict[str, Any] = field(default_factory=dict)
    name: str = ""
    enabled: bool = True
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])

    def display_name(self) -> str:
        schema = STEP_SCHEMAS.get(self.type)
        if self.name:
            return self.name
        if not schema:
            return self.type
        first = next((v for v in self.params.values() if v not in (None, "")), "")
        return f"{schema['label']}：{first}" if first else schema["label"]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Step":
        return cls(
            type=d["type"],
            params=dict(d.get("params") or {}),
            name=d.get("name", ""),
            enabled=bool(d.get("enabled", True)),
            id=d.get("id") or uuid.uuid4().hex[:10],
        )


@dataclass
class Task:
    name: str = "新建任务"
    description: str = ""
    steps: list[Step] = field(default_factory=list)
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["app"] = "蛋蛋助手"
        d["format_version"] = 1
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Task":
        return cls(
            name=str(d.get("name", "未命名任务")),
            description=str(d.get("description", "")),
            steps=[Step.from_dict(s) for s in d.get("steps", []) if isinstance(s, dict)],
            id=str(d.get("id") or uuid.uuid4().hex[:12]),
            created_at=float(d.get("created_at") or time.time()),
            updated_at=float(d.get("updated_at") or time.time()),
        )
