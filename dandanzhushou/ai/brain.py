# -*- coding: utf-8 -*-
"""本地 AI 大脑：模型注册表、断点续传下载、长驻推理线程。

设计目标（8GB 内存 / 完全离线 / 安装包不臃肿）：
- 模型文件不打进安装包，用户首次在设置中开启「本地大脑」时从国内镜像
  （魔搭 ModelScope）一次性下载到本机数据目录，之后永久离线使用；
- 下载支持断点续传（HTTP Range），中断/关软件后再次开启自动接着下；
- 推理在一个长驻 QThread 中进行（llama.cpp 上下文非线程安全，且每次对话
  的工作线程是临时的，模型实例必须固定存活在同一个线程里），引擎通过
  阻塞排队调用；模型未加载完成时引擎不产出任务、直接给出引导文案，
  绝不卡住对话，也不用关键词规则假装理解。
"""
from __future__ import annotations

import gc
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from PySide6.QtCore import (
    Q_ARG, QCoreApplication, QMetaObject, QObject, Q_RETURN_ARG, QThread, QTimer,
    Qt, Signal, Slot,
)

from dandanzhushou.config import DATA_DIR

BRAIN_DIR = DATA_DIR / "brain"
# urllib 的 timeout 是单次 socket 操作（连接/每个读块）的秒数上限，不接受元组
_DOWNLOAD_TIMEOUT = 60
_CHUNK = 1 << 20              # 1 MiB

# 加载大脑前系统至少应保留的可用内存（MB）。
# 实测（F16 KV 缓存）：模型边际占用约 2.1GB，其中权重 1.19GB、4096 上下文
# 的 KV 缓存约 448MB。2026-10-23 起 KV 缓存改用 Q8_0（见 local_llm.py）：
# KV 减半到约 224MB，边际占用降到约 1.88GB，再给系统留 1GB 余量 → 2900MB。
# 低于阈值时加载会疯狂换页：单句推理从健康态约 10 秒退化到 80 秒以上，且
# 模型会逐字照抄提示词示例（2026-09-27 实测问麦当劳积分却回「搜猫咪视频」）。
# 宁可明确拒绝也不静默硬上。
_MIN_AVAIL_MEM_MB_LOAD = 2900
# 推理瞬间可用内存低于该值时快速失败：极端换页下产出的「计划」不可信。
_MIN_AVAIL_MEM_MB_PLAN = 200


def model_required_mb(size_bytes: int, n_ctx: int = 4096) -> int:
    """按模型文件体积估算加载所需的可用内存（MB）。

    组成：权重（≈文件体积）+ Q8_0 KV 缓存（约为权重的 19%，随 n_ctx 缩放）
    + 运行时/计算缓冲约 500MB + 系统余量 1GB。1.7B（1.19GB）算出约 2955MB，
    与实测确定的 2900MB 一致；4B/8B/14B 等更大模型会自动得到更高水位，
    不会沿用 1.7B 的门槛硬上。
    """
    if size_bytes <= 0:
        return _MIN_AVAIL_MEM_MB_LOAD
    weights = size_bytes / (1024 * 1024)
    kv = weights * 0.19 * (max(512, n_ctx) / 4096)
    return int(weights + kv + 500 + 1000)


# 加载状态轮询间隔（毫秒）。轮询只读 worker 的普通 Python 属性，不跨线程
# 排队——加载期间 worker 的事件循环被 load() 占满，用 BlockingQueuedConnection
# 会让主线程（GUI）一直等到加载结束：表现为「界面卡死、只显示加载中、什么都
# 不出来」（2026-10-17 真机故障）。
_LOAD_POLL_MS = 1500
# 加载硬超时：健康态全量加载约 36s、内存紧张换页时约 88s，超过此值仍未结束
# 说明系统在持续换页——再等下去只会永远停在「加载中」，必须如实报失败。
_LOAD_TIMEOUT_S = 180.0
_LOAD_TIMEOUT_MSG = (
    f"本地大脑加载超时（超过 {int(_LOAD_TIMEOUT_S / 60)} 分钟仍未完成）。"
    "通常是可用内存不足，模型文件被系统反复换页，加载会变得极慢甚至永不结束。"
    "请关闭一些占内存的程序（多余的浏览器标签页、其他大型软件），让可用内存"
    "达到所选模型的水位（见上一条内存不足提示），然后在对话里把需求再发一次"
    "即可自动重试（无需重启软件、无需重新下载模型）。")
# 上一次的加载线程卡住（加载中事件循环被占满，无法从外部强杀）时不再另起
# 一份——两份 1.2GB 模型同时加载只会争抢内存、拖慢整机。此处必须如实说明
# 「上一份仍在加载」，绝不能套用「加载超时」文案（会让用户以为已经判定失败）。
_BUSY_LOADING_MSG = (
    "上一次本地大脑模型仍在加载中（同一时刻只能加载一份模型，同时加载会争抢"
    "内存、拖慢整机）。请稍等它自行结束；若长时间毫无进展，请关闭软件后重新"
    "打开，或在「设置」里关闭并重新开启本地大脑。")


def avail_mem_mb() -> int:
    """系统当前可用物理内存（MB）；无法获取时返回 -1（不阻断流程）。"""
    try:
        import psutil
        return int(psutil.virtual_memory().available / 1024 / 1024)
    except Exception:  # noqa: BLE001 - psutil 理论上是硬依赖，失败则不拦截
        return -1


def reclaim_memory(collect: bool = True) -> int:
    """加载模型前尽力回收本进程占用的物理内存，返回回收后的可用内存（MB）。

    两个动作：
    1. ``gc.collect()`` 释放 Python 对象（OCR 缓存、旧任务/页面对象等）；
    2. ``EmptyWorkingSet`` 把本进程工作集里可回收的页交还系统待机列表——只是
       释放本进程，不触碰其他程序；这些页若再次访问会从待机列表快速恢复。
    8GB 机器上这一步通常能腾出几十到几百 MB，足以让内存闸门放行。

    ``collect`` 只在 GUI 主线程传 True：``gc.collect()`` 会回收任意线程里
    创建的 QObject/QThread，从非主线程触发销毁 Qt 对象可能导致进程直接
    崩溃（2026-10-23 并发测试复现，0xC0000409）。非主线程只做
    EmptyWorkingSet，同样能立刻归还物理内存。
    任何失败都不阻断加载（返回 avail_mem_mb() 原值）。
    """
    if collect:
        try:
            gc.collect()
        except Exception:  # noqa: BLE001
            pass
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        psapi.EmptyWorkingSet(kernel32.GetCurrentProcess())
    except Exception:  # noqa: BLE001 - 非 Windows/权限受限时直接跳过
        pass
    return avail_mem_mb()


def suggest_smaller_model(required_mb: int) -> tuple[str, int, bool] | None:
    """当前可用内存装得下的最小离线模型：(model_id, 需求MB, 是否已下载)。

    只用于内存不足时给建议，绝不擅自替换用户选定的模型（理解能力不同，
    替换必须由用户自己决定）。
    """
    avail = avail_mem_mb()
    if avail < 0 or avail >= required_mb:
        return None
    best: tuple[str, int, bool] | None = None
    for mid, spec in MODEL_REGISTRY.items():
        need = model_required_mb(spec.size, spec.n_ctx)
        if need <= avail and (best is None or need < best[1]):
            best = (mid, need, is_ready(mid))
    return best


def memory_check_to_load(required_mb: int | None = None) -> str:
    """加载大脑前的内存预检；返回非空串即为拒绝原因（可直接展示给用户）。

    ``required_mb`` 为空时使用 1.7B 默认模型的实测水位；加载更大模型时由
    调用方传入 ``model_required_mb`` 的计算结果，避免按小模型门槛硬上。
    """
    need = required_mb or _MIN_AVAIL_MEM_MB_LOAD
    avail = avail_mem_mb()
    if 0 <= avail < need:
        alt = suggest_smaller_model(need)
        alt_hint = ""
        if alt is not None:
            mid, alt_need, ready = alt
            alt_hint = (
                f"当前内存下可改用更小的离线档「{MODEL_REGISTRY[mid].label}」"
                f"（约需 {alt_need} MB）"
                + ("，该模型已下载，切换后立即可用。" if ready
                   else "，选择后需先下载该模型。"))
        return (
            f"电脑可用内存不足（当前约 {avail} MB，该模型建议至少保留 "
            f"{need} MB）。本地大脑加载后常驻内存与模型体积成正比，"
            "余量不足时系统会频繁换页：每句话可能要思考一两分钟，模型还可能"
            "输出与问题无关的错乱内容。请关闭一些占内存的程序（多余的浏览器"
            "标签页、其他大型软件）后重试：对话里把需求再发一次，或在任务页"
            "重新运行该任务（无需重启软件、无需重新下载模型）；也可在「设置 →"
            " AI 引擎」改用更小的模型。" + alt_hint)
    return ""


def memory_check_to_plan() -> str:
    """单次推理前的内存闸门；返回非空串即为中止原因。"""
    avail = avail_mem_mb()
    if 0 <= avail < _MIN_AVAIL_MEM_MB_PLAN:
        return (
            f"电脑可用内存过低（当前约 {avail} MB），本次思考已中止，"
            "以免在大量换页下产出错误计划。请关闭一些程序后把这句话再发一次。")
    return ""


class BrainError(RuntimeError):
    """本地大脑相关错误（下载失败/被取消/模型不可用）。"""


@dataclass(frozen=True)
class BrainModel:
    model_id: str
    label: str
    url: str
    size: int
    filename: str
    n_ctx: int = 4096


# 镜像选择魔搭 ModelScope（国内 CDN，支持 Range）。
# 选型历程（均为 4 核纯 CPU + benchmarks/eval_set.py 真机数据，勿拍脑袋换模型）：
# 2026-09-25 初代选 Qwen2.5-3B-Q4（1.5B 约 1/3 输出坏 JSON、编造域名）；
# 2026-09-26 重选型：Qwen3-1.7B-Q4_K_M 以 87.5% 准确率 + median 9.8s 双胜
# 3B（78.1%/13.4s）与同模型 Q8（87.5%/12.2s）定为默认；Qwen3-4B 虽参数更大，
# 但本机 decode 仅 1.59 tok/s 被淘汰。详见各条目注释与项目记忆。
MODEL_REGISTRY: dict[str, BrainModel] = {
    # 默认（2026-09-26 真机 eval_set 对拍选定，4 核纯 CPU/8GB）：
    # Qwen3-1.7B-Q4_K_M 准确率 28/32=87.5%（与 Q8 持平）、mean 12.4s/
    # median 9.8s，比 Qwen2.5-3B-Q4（78.1%/17.5s）更准更快，体积仅 1.19GB。
    "qwen3-1.7b-q4km": BrainModel(
        model_id="qwen3-1.7b-q4km",
        label="通义千问 Qwen3-1.7B（Q4_K_M）",
        url=("https://modelscope.cn/api/v1/models/bartowski/Qwen_Qwen3-1.7B-GGUF/"
             "repo?Revision=master&FilePath=Qwen_Qwen3-1.7B-Q4_K_M.gguf"),
        size=1_282_439_584,
        filename="Qwen_Qwen3-1.7B-Q4_K_M.gguf",
    ),
    # 同模型 Q8 无损量化：对拍准确率相同但 decode 慢约 22%，留作高精度档。
    "qwen3-1.7b-q8": BrainModel(
        model_id="qwen3-1.7b-q8",
        label="通义千问 Qwen3-1.7B（Q8_0）",
        url=("https://modelscope.cn/api/v1/models/Qwen/Qwen3-1.7B-GGUF/"
             "repo?Revision=master&FilePath=Qwen3-1.7B-Q8_0.gguf"),
        size=1_834_426_016,
        filename="Qwen3-1.7B-Q8_0.gguf",
    ),
    # 上代默认：对拍 78.1%、mean 17.5s，老用户机器上已下载则仍可继续使用。
    "qwen2.5-3b-q4km": BrainModel(
        model_id="qwen2.5-3b-q4km",
        label="通义千问 Qwen2.5-3B（Q4_K_M）",
        url=("https://modelscope.cn/api/v1/models/Qwen/Qwen2.5-3B-Instruct-GGUF/"
             "repo?Revision=master&FilePath=qwen2.5-3b-instruct-q4_k_m.gguf"),
        size=2_104_932_768,
        filename="qwen2.5-3b-instruct-q4_k_m.gguf",
    ),
    # 本机实测 decode 仅 1.59 tok/s（4 核 CPU 单条 40-90s），仅供更高配机器尝试。
    "qwen3-4b-q4km": BrainModel(
        model_id="qwen3-4b-q4km",
        label="通义千问 Qwen3-4B（Q4_K_M）",
        url=("https://modelscope.cn/api/v1/models/Qwen/Qwen3-4B-GGUF/"
             "repo?Revision=master&FilePath=Qwen3-4B-Q4_K_M.gguf"),
        size=2_497_280_256,
        filename="Qwen3-4B-Q4_K_M.gguf",
    ),
    # ---- 更大参数 / 更强理解的档位（2026-10-23 按用户要求补充）----
    # 文件大小取自魔搭 HEAD Content-Length（2026-10-23 实测），用于断点续传
    # 完整性与内存水位计算；更大模型需要成比例的可用内存（见 model_required_mb）：
    # 8B 约 7.2GB 可用内存、14B 约 11.7GB，8GB 机器放不下，仅供高配机器。
    # 选更大模型能显著提升长任务与多站点判断的准确率，但单句耗时同步变长。
    "qwen3-8b-q4km": BrainModel(
        model_id="qwen3-8b-q4km",
        label="通义千问 Qwen3-8B（Q4_K_M，约 4.7GB，需 12GB 内存以上）",
        url=("https://modelscope.cn/api/v1/models/Qwen/Qwen3-8B-GGUF/"
             "repo?Revision=master&FilePath=Qwen3-8B-Q4_K_M.gguf"),
        size=5_027_783_488,
        filename="Qwen3-8B-Q4_K_M.gguf",
    ),
    "qwen3-14b-q4km": BrainModel(
        model_id="qwen3-14b-q4km",
        label="通义千问 Qwen3-14B（Q4_K_M，约 8.4GB，需 16GB 内存以上）",
        url=("https://modelscope.cn/api/v1/models/Qwen/Qwen3-14B-GGUF/"
             "repo?Revision=master&FilePath=Qwen3-14B-Q4_K_M.gguf"),
        size=9_001_752_960,
        filename="Qwen3-14B-Q4_K_M.gguf",
    ),
    # 低配置备选（内存极度紧张时可手动改本地配置 local_brain_model 指向）
    "qwen2.5-1.5b-q4km": BrainModel(
        model_id="qwen2.5-1.5b-q4km",
        label="通义千问 Qwen2.5-1.5B（Q4_K_M）",
        url=("https://modelscope.cn/api/v1/models/Qwen/Qwen2.5-1.5B-Instruct-GGUF/"
             "repo?Revision=master&FilePath=qwen2.5-1.5b-instruct-q4_k_m.gguf"),
        size=1_117_320_736,
        filename="qwen2.5-1.5b-instruct-q4_k_m.gguf",
    ),
    # 最低内存档（2026-10-24 按本机 8GB / 可用不足 3GB 的情况补充）：
    # 魔搭 HEAD 实测 639,446,688 字节，加载水位约 2.2GB。理解能力弱于 1.7B，
    # 但能在 8GB 机器上真正跑起来——比「永远装不进内存、规划全部失败」可用。
    "qwen3-0.6b-q8": BrainModel(
        model_id="qwen3-0.6b-q8",
        label="通义千问 Qwen3-0.6B（Q8_0，低配档，需约 2.2GB 可用内存）",
        url=("https://modelscope.cn/api/v1/models/Qwen/Qwen3-0.6B-GGUF/"
             "repo?Revision=master&FilePath=Qwen3-0.6B-Q8_0.gguf"),
        size=639_446_688,
        filename="Qwen3-0.6B-Q8_0.gguf",
    ),
}

DEFAULT_BRAIN_MODEL = "qwen3-1.7b-q4km"


def get_model(model_id: str) -> BrainModel:
    try:
        return MODEL_REGISTRY[model_id]
    except KeyError:
        return MODEL_REGISTRY[DEFAULT_BRAIN_MODEL]


def model_file(model_id: str) -> Path:
    return BRAIN_DIR / get_model(model_id).filename


def _part_file(model_id: str) -> Path:
    return BRAIN_DIR / (get_model(model_id).filename + ".part")


def is_ready(model_id: str) -> bool:
    """模型已下载完成（文件大小必须与登记一致，防止半截文件被当成可用）。"""
    f = model_file(model_id)
    return f.exists() and f.stat().st_size == get_model(model_id).size


def downloaded_bytes(model_id: str) -> int:
    """已下载字节数（完成文件或断点 .part）。"""
    f = model_file(model_id)
    if f.exists():
        return f.stat().st_size
    p = _part_file(model_id)
    return p.stat().st_size if p.exists() else 0


def is_downloading_part(model_id: str) -> bool:
    p = _part_file(model_id)
    return p.exists() and p.stat().st_size < get_model(model_id).size


# ---------------------------------------------------------------------------
# 纯下载逻辑（不依赖 Qt，便于单元测试：本地 HTTP server 即可覆盖断点续传）
# ---------------------------------------------------------------------------
def download_model(
    model_id: str,
    progress_cb: Callable[[int, int], None] | None = None,
    stop_check: Callable[[], bool] | None = None,
) -> Path:
    """断点续传下载模型，完成后返回最终文件路径。

    - 已存在完整文件：直接返回；
    - 存在 .part：用 Range 从断点继续；服务器不支持 Range 时从头重下；
    - stop_check 返回 True：抛 BrainError 取消（.part 保留，下次续传）。
    """
    spec = get_model(model_id)
    BRAIN_DIR.mkdir(parents=True, exist_ok=True)
    final = model_file(model_id)
    if final.exists() and final.stat().st_size == spec.size:
        progress_cb and progress_cb(spec.size, spec.size)
        return final

    part = _part_file(model_id)
    have = part.stat().st_size if part.exists() else 0
    if have >= spec.size:
        if have == spec.size:
            # 断点已写满（上次在 os.replace 前被杀）：直接补上收尾改名，
            # 绝不能再发 Range 请求——起点越界服务器会回 416，而这里会被
            # 统一包装成「无法连接下载服务器」，用户每次重试都卡死在同一处
            os.replace(part, final)
            progress_cb and progress_cb(spec.size, spec.size)
            return final
        # 本地断点比登记文件还大（注册表变更/文件损坏），从头来
        have = 0
        part.unlink(missing_ok=True)

    headers = {"User-Agent": "DandanZhushou/0.1 (local-brain-downloader)"}
    resume = False
    if have:
        headers["Range"] = f"bytes={have}-"
    req = urllib.request.Request(spec.url, headers=headers)
    try:
        resp = urllib.request.urlopen(req, timeout=_DOWNLOAD_TIMEOUT)
    except urllib.error.HTTPError as exc:
        # 403/404/416 等是「服务器收到了请求但拒绝」：与「连不上」是两回事，
        # 混为一谈会让用户去查自己的网络（网络根本没问题）
        raise BrainError(f"下载服务器返回错误（HTTP {exc.code}），请稍后重试") from exc
    except Exception as exc:  # noqa: BLE001 - 统一成 BrainError 给 UI
        raise BrainError(f"无法连接下载服务器：{exc}") from exc

    try:
        with resp:
            status = getattr(resp.status, "value", resp.status)
            if have and status == 206:
                mode = "ab"
                done = have
                resume = True
            else:
                # 200：服务器忽略 Range（或没发），从头覆盖
                mode = "wb"
                done = 0
            total = spec.size
            with open(part, mode) as out:
                while True:
                    if stop_check and stop_check():
                        out.flush()
                        raise BrainError("已取消下载（进度已保留，可随时继续）")
                    try:
                        chunk = resp.read(_CHUNK)
                    except Exception as exc:  # noqa: BLE001
                        # 连接重置/读超时等网络中断。ConnectionResetError、
                        # TimeoutError 都是 OSError 子类，绝不能落进外层
                        # OSError 分支被误报成「写入失败」（用户会白白排查磁盘）
                        raise BrainError(
                            f"下载中断：{exc}（已保留进度，可随时继续）") from exc
                    if not chunk:
                        break
                    try:
                        out.write(chunk)
                    except OSError as exc:
                        # 磁盘满 / .part 被其他程序占用等写入失败
                        raise BrainError(
                            f"写入下载文件失败：{exc}（已保留进度，可随时继续）") from exc
                    done += len(chunk)
                    if progress_cb:
                        progress_cb(done, total)
    except BrainError:
        raise
    except OSError as exc:
        # open(part) 打不开（权限/被占用）或收尾 flush 失败：磁盘侧问题
        raise BrainError(f"写入下载文件失败：{exc}（已保留进度，可随时继续）") from exc
    except Exception as exc:  # noqa: BLE001 - 其余意外异常按下载中断处理
        raise BrainError(f"下载中断：{exc}（已保留进度，可随时继续）") from exc

    if done != total:
        raise BrainError(f"下载不完整：{done}/{total} 字节（可再次开启继续下载）")
    os.replace(part, final)
    return final


# ---------------------------------------------------------------------------
# Qt 侧：下载 worker
# ---------------------------------------------------------------------------
class BrainDownloadWorker(QObject):
    progress = Signal(int, int)       # done, total
    succeeded = Signal(str)           # model_id
    failed = Signal(str)              # 错误信息

    def __init__(self, model_id: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._model_id = model_id
        self._stop = False

    @Slot()
    def stop(self) -> None:
        self._stop = True

    @Slot()
    def run(self) -> None:
        try:
            download_model(
                self._model_id,
                progress_cb=lambda d, t: self.progress.emit(d, t),
                stop_check=lambda: self._stop,
            )
            self.succeeded.emit(self._model_id)
        except BrainError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:  # noqa: BLE001 - 任何异常带回 UI，不炸线程
            self.failed.emit(f"下载失败：{exc}")


# ---------------------------------------------------------------------------
# Qt 侧：长驻推理 worker（固定线程，llama.cpp 上下文不可跨线程）
# ---------------------------------------------------------------------------
class LlamaWorker(QObject):
    def __init__(self, model_path: str, n_ctx: int,
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._model_path = model_path
        self._n_ctx = n_ctx
        self._llm = None
        self._load_error = ""
        # load() 是否已经跑完（成功或失败）。主线程直接读这个普通属性来判断
        # 加载是否结束，无需跨线程 invokeMethod（后者会阻塞到 load() 结束）。
        self._load_finished = False

    # --- 以下三个 getter 专供主线程「就地读取」：都是 GIL 保护下的单次赋值，
    #     不走 Qt 事件循环，因此加载期间也能立即拿到状态，绝不冻住界面 ---
    def peek_ready(self) -> bool:
        return self._llm is not None

    def peek_error(self) -> str:
        return self._load_error

    def peek_load_finished(self) -> bool:
        return self._load_finished

    @Slot(result=bool)
    def is_loaded(self) -> bool:
        return self._llm is not None

    @Slot(result=str)
    def load_error(self) -> str:
        return self._load_error

    @Slot()
    def load(self) -> None:
        """在大脑线程内加载模型（耗时数秒，只执行一次），加载后立即预热
        系统提示的 KV 前缀（纯 CPU 首条指令可因此从分钟级降到秒级）。"""
        if self._llm is not None:
            self._load_finished = True
            return
        try:
            from dandanzhushou.ai.local_llm import LocalLLM
            self._llm = LocalLLM(self._model_path, n_ctx=self._n_ctx)
            try:
                self._llm.warmup()
            except Exception:  # noqa: BLE001 - 预热失败不影响模型可用性
                pass
        except Exception as exc:  # noqa: BLE001
            self._load_error = str(exc)
        finally:
            self._load_finished = True

    @Slot(str, result=str)
    def plan_json(self, prompt: str) -> str:
        """注意：跨线程 invokeMethod 只能回传 Qt 元类型，dict 不行，
        故统一返回 JSON 字符串由 BrainClient 解析。"""
        import json
        if self._llm is None:
            return json.dumps(
                {"ok": False, "error": self._load_error or "模型尚未加载完成"},
                ensure_ascii=False)
        mem_error = memory_check_to_plan()
        if mem_error:
            return json.dumps({"ok": False, "error": mem_error},
                              ensure_ascii=False)
        try:
            return json.dumps(
                {"ok": True,
                 "data": self._llm.complete_json(prompt, timeout_s=90.0)},
                ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001 - 推理失败让引擎回退规则
            return json.dumps({"ok": False, "error": str(exc)},
                              ensure_ascii=False)

    @Slot()
    def shutdown(self) -> None:
        self._llm = None
        gc.collect()


class BrainClient(QObject):
    """主线程持有：管理大脑线程的生命周期，向引擎提供同步推理入口。"""

    loaded = Signal(bool, str)        # 成功与否，错误信息

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._thread: QThread | None = None
        self._worker: LlamaWorker | None = None
        self._model_id = ""
        # 加载状态机：stopped → loading → loaded / failed。
        # 用途：加载期间用户发消息时应回复「请稍候再发」而不是排队干等
        # 一分钟后失败、更不能误报「请去下载模型」（文件其实早已就绪）。
        self._load_state = "stopped"
        self._load_error = ""
        # 失败类别：memory（可用内存不足）/ busy（上一份仍在加载）/ other。
        # 重规划通道据此决定「等内存释放后重试」还是「直接如实放弃」，
        # 不再靠对错误文案做字符串匹配。
        self._load_error_kind = ""
        # 本轮加载的起始时刻（time.monotonic），用于硬超时判定
        self._load_started_at: float | None = None
        # 待轮询的世代号：start() 可能被非主线程调用，先把这次轮询「投递」到
        # 主线程（见 start/_poll_loaded），由主线程读这个值真正发起轮询。
        self._pending_poll_gen = 0
        # 世代号：每次 start/stop 自增，作废仍在排队的旧状态轮询回调，
        # 防止旧线程的定时器把新线程的状态报错。
        self._generation = 0
        # 无法正常停下的线程（加载卡死时 worker 事件循环被占满，quit() 不生效）。
        # 必须保留线程与 worker 的引用：运行中的 QThread 被 GC 会直接崩进程。
        self._retired: list[tuple[QThread, LlamaWorker]] = []
        # start/stop 生命周期锁：start 可能被对话工作线程调用（ask →
        # _ensure_brain），stop 被主线程调用（关窗 → ai.shutdown）。两者同时
        # 改 _thread/_worker/_generation/_retired 会互相撕裂状态。RLock 因
        # start 内部要调 stop。
        self._lifecycle_lock = threading.RLock()

    @property
    def load_state(self) -> str:
        """stopped / loading / loaded / failed。"""
        return self._load_state

    @property
    def load_error(self) -> str:
        return self._load_error

    @property
    def load_error_kind(self) -> str:
        """失败类别：``memory`` / ``busy`` / ``other``（成功或未失败为空串）。"""
        return self._load_error_kind

    @property
    def is_loaded(self) -> bool:
        return self._load_state == "loaded" and self.running

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.isRunning()

    @property
    def current_key(self) -> str:
        """当前已加载（或加载中）的模型标识，空串表示未加载。"""
        return self._model_id if self.running else ""

    @staticmethod
    def _on_main_thread() -> bool:
        """当前调用是否发生在 GUI 主线程（决定是否允许 gc.collect）。"""
        app = QCoreApplication.instance()
        return app is not None and QThread.currentThread() is app.thread()

    def start(self, model_path: str, n_ctx: int = 4096, key: str = "") -> bool:
        """启动大脑线程并开始异步加载。已加载同一文件则不重复启动。

        key 用于标识本次加载（注册表模型 id 或自定义 GGUF 路径）。
        """
        with self._lifecycle_lock:
            if not model_path or not Path(model_path).exists():
                return False
            if self.running and self._model_id == key \
                    and self._load_state != "failed":
                return True
            # 上一次加载卡死、线程仍未退出时不再新建：多份 1.2GB 模型同时争抢
            # 内存只会让机器更卡。卡死的线程无法从外部强杀，只能等它自然结束。
            if any(t.isRunning() for t, _ in self._retired):
                if self._load_state != "failed":
                    self._fail(_BUSY_LOADING_MSG, kind="busy")
                return False
            # 内存预检放在启动线程之前：先回收本进程可回收的页再判定，
            # 不足时明确失败，不进入漫长的换页加载
            reclaim_memory(collect=self._on_main_thread())
            try:
                size = Path(model_path).stat().st_size
            except OSError:
                size = 0
            mem_error = memory_check_to_load(model_required_mb(size, n_ctx))
            if mem_error:
                self.stop()
                self._fail(mem_error, kind="memory")
                return False
            self.stop()
            self._model_id = key
            self._load_state = "loading"
            self._load_error = ""
            self._load_error_kind = ""
            self._load_started_at = time.monotonic()
            self._generation += 1
            gen = self._generation
            self._thread = QThread()
            self._worker = LlamaWorker(model_path, n_ctx)
            self._worker.moveToThread(self._thread)
            self._thread.started.connect(self._worker.load)
            self._thread.finished.connect(self._worker.deleteLater)
            self._thread.start()
            # 状态轮询必须由「主线程」发起，绝不能就地 QTimer.singleShot：
            # start() 可能被 chat_page 的临时 ask 线程调用（engine.ask →
            # _ensure_brain → start），而该线程在 ask() 返回后立刻 quit()，就地
            # 建的定时器会随线程一起消失 → _load_state 永远停在 loading，用户
            # 每次发消息都只被告知「还在后台加载」（2026-10-17 最小复现确认）。
            # BrainClient 归主线程所有，QueuedConnection 会把这次调用投递到主
            # 线程事件循环；之后每轮续期都在主线程完成。
            self._pending_poll_gen = gen
            QMetaObject.invokeMethod(self, "_poll_loaded",
                                     Qt.ConnectionType.QueuedConnection)
            return True

    @Slot()
    def _poll_loaded(self) -> None:
        """主线程入口：排一次加载状态轮询（定时器只许在主线程创建）。"""
        self._report_loaded(self._pending_poll_gen)

    def start_registry_model(self, model_id: str) -> bool:
        """加载注册表中的内置大脑模型（便捷封装）。"""
        if not is_ready(model_id):
            return False
        spec = get_model(model_id)
        return self.start(str(model_file(model_id)), spec.n_ctx, key=model_id)

    def _fail(self, message: str, kind: str = "other") -> None:
        """统一落到 failed 并回报——绝不静默停留在 loading。

        ``kind`` 供重规划通道区分「等内存恢复可重试」与「其他失败」。
        """
        self._load_state = "failed"
        self._load_error = message
        self._load_error_kind = kind
        self._load_started_at = None
        self.loaded.emit(False, message)

    def _forget(self, thread: QThread) -> None:
        """退养线程自然结束后释放引用。"""
        with self._lifecycle_lock:
            self._retired = [(t, w) for (t, w) in self._retired
                             if t is not thread]

    def _report_loaded(self, gen: int | None = None) -> None:
        """轮询加载状态（在主线程执行）。

        全过程只读 worker 的普通 Python 属性（GIL 保证单次赋值原子），不做
        阻塞式跨线程排队调用：加载期间 worker 的事件循环被 load() 占满，
        阻塞调用会把主线程（GUI）一起冻住，用户看到的就是「界面卡死、只剩
        一句加载中，永远没有结果」（2026-10-17 真机故障根因）。

        任何非成功结局都必须落到 failed 并给出可操作原因：
        - load() 已结束但没有模型 → 报它带回的异常；
        - 线程已退出却没走到 load() 结尾 → 报「意外退出」；
        - 超过 _LOAD_TIMEOUT_S 仍未结束 → 报加载超时（内存不足持续换页）。
        """
        if gen is not None and gen != self._generation:
            return                      # 旧线程的定时器，已被新的加载取代
        worker, thread = self._worker, self._thread
        if worker is None or thread is None:
            return
        if worker.peek_load_finished():
            if worker.peek_ready():
                self._load_state = "loaded"
                self._load_error = ""
                self._load_error_kind = ""
                self._load_started_at = None
                self.loaded.emit(True, "")
            else:
                self._fail(worker.peek_error() or "模型加载失败（未返回具体原因）")
            return
        elapsed = (time.monotonic() - self._load_started_at
                   if self._load_started_at else 0.0)
        # 3 秒宽限期避开「线程刚 start() 尚未标记运行」的瞬时状态
        if not thread.isRunning() and elapsed > 3.0:
            self._fail(worker.peek_error() or "模型加载线程意外退出，请重试")
            return
        if elapsed > _LOAD_TIMEOUT_S:
            self._fail(_LOAD_TIMEOUT_MSG)
            return
        # 加载仍在进行：稍后再探一次，状态维持 loading
        QTimer.singleShot(_LOAD_POLL_MS, lambda: self._report_loaded(gen))

    def plan(self, prompt: str) -> dict | None:
        """同步推理（在对话工作线程中调用）。未就绪/异常返回 None。"""
        if self._worker is None or self._thread is None \
                or not self._thread.isRunning():
            return None
        try:
            import json
            raw = QMetaObject.invokeMethod(
                self._worker, "plan_json",
                Qt.ConnectionType.BlockingQueuedConnection,
                Q_RETURN_ARG(str),
                Q_ARG(str, prompt))
            if not isinstance(raw, str):
                return None
            return json.loads(raw)
        except Exception:  # noqa: BLE001 - 排队调用失败（线程正在退出等）
            return None

    def stop(self) -> None:
        """停止大脑线程并释放模型。

        不再用阻塞式跨线程调用去调 shutdown：worker 可能正忙于 load()
        （事件循环被占），阻塞调用会把调用方（GUI 主线程）冻住直到加载结束。
        改为排队 + 有界等待；实在停不下来（加载卡死）就把线程与 worker 一并
        「退养」并保留引用——运行中的 QThread 被 GC 会崩进程。
        """
        with self._lifecycle_lock:
            thread, worker = self._thread, self._worker
            self._thread = None
            self._worker = None
            self._model_id = ""
            self._load_state = "stopped"
            self._load_error = ""
            self._load_error_kind = ""
            self._load_started_at = None
            self._generation += 1            # 作废仍在排队的旧状态轮询
            if thread is None or not thread.isRunning():
                return
            if worker is not None:
                QMetaObject.invokeMethod(worker, "shutdown",
                                         Qt.ConnectionType.QueuedConnection)
            thread.quit()
            if thread.wait(1000):
                return
            self._retired.append((thread, worker))
            thread.finished.connect(lambda t=thread: self._forget(t))
