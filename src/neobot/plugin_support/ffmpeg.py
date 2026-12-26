"""
ffmpeg 公共能力：探测、VAAPI 检测与异步执行。

多个插件（B站/抖音/Twitter 等）都需要调用 ffmpeg 做音视频合并、水印或图集
合成。本模块统一封装：

- ffmpeg 可用性探测（结果缓存，可显式刷新）；
- Intel VAAPI 硬编能力检测（结果缓存）；
- ``run_ffmpeg``：通过 ``asyncio.to_thread`` 在线程池执行同步 ``subprocess.run``，
  避免阻塞事件循环，并用进程级共享信号量限制并发转码数量；
- 全局并发上限默认 2，避免多插件同时转码耗尽 CPU/内存。
"""
from __future__ import annotations

import asyncio
import os
import subprocess
from typing import Any, List, Optional, Sequence

FFMPEG_SEMAPHORE_LIMIT = 2
DEFAULT_VAAPI_DEVICE = "/dev/dri/renderD128"

_media_semaphore: Optional[asyncio.Semaphore] = None
_ffmpeg_available: Optional[bool] = None
_vaapi_available: Optional[bool] = None


def get_media_semaphore(limit: int = FFMPEG_SEMAPHORE_LIMIT) -> asyncio.Semaphore:
    """返回进程级共享的媒体处理信号量（限制同时运行的 ffmpeg 数量）。"""
    global _media_semaphore
    if _media_semaphore is None:
        _media_semaphore = asyncio.Semaphore(max(1, int(limit)))
    return _media_semaphore


def reset_ffmpeg_cache() -> None:
    """测试辅助：清空探测缓存与信号量。"""
    global _media_semaphore, _ffmpeg_available, _vaapi_available
    _media_semaphore = None
    _ffmpeg_available = None
    _vaapi_available = None


def _run_probe(cmd: Sequence[str], timeout: float) -> Optional[subprocess.CompletedProcess]:
    try:
        return subprocess.run(
            list(cmd),
            capture_output=True,
            check=True,
            text=True,
            timeout=timeout,
        )
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None


def is_ffmpeg_available(
    *,
    refresh: bool = False,
    timeout: float = 10.0,
    logger: Any = None,
    label: str = "",
    ok_message: str = "",
    missing_message: str = "",
) -> bool:
    """探测 ffmpeg 是否可用（默认缓存结果）。"""
    global _ffmpeg_available
    if _ffmpeg_available is not None and not refresh:
        return _ffmpeg_available
    available = _run_probe(["ffmpeg", "-version"], timeout) is not None
    _ffmpeg_available = available
    if logger is not None:
        prefix = f"[{label}] " if label else ""
        if available and ok_message:
            logger.success(prefix + ok_message)
        elif not available and missing_message:
            logger.warning(prefix + missing_message)
    return available


def detect_vaapi(
    device: str = DEFAULT_VAAPI_DEVICE,
    *,
    ffmpeg_available: Optional[bool] = None,
    refresh: bool = False,
    timeout: float = 10.0,
    logger: Any = None,
    label: str = "",
) -> bool:
    """检测指定 Intel VAAPI 设备与 h264_vaapi 编码器是否可用（缓存结果）。"""
    global _vaapi_available
    if _vaapi_available is not None and not refresh:
        return _vaapi_available
    available = False
    if ffmpeg_available and os.path.exists(device):
        result = _run_probe(["ffmpeg", "-hide_banner", "-encoders"], timeout)
        if result is not None:
            available = "h264_vaapi" in (result.stdout or "")
    _vaapi_available = available
    if logger is not None:
        prefix = f"[{label}] " if label else ""
        if available:
            logger.info(prefix + "检测到 Intel VAAPI，视频水印将使用 h264_vaapi 硬编加速")
        else:
            logger.info(prefix + "VAAPI 不可用，视频水印回退 libx264 软编")
    return available


async def run_ffmpeg(
    cmd: Sequence[str],
    *,
    timeout: float = 300.0,
    semaphore: Optional[asyncio.Semaphore] = None,
) -> subprocess.CompletedProcess:
    """在线程池中执行 ffmpeg 命令，返回 CompletedProcess。

    - 始终使用 ``asyncio.to_thread`` 执行同步 ``subprocess.run``，不阻塞事件循环；
    - 默认使用进程级共享信号量限制并发；调用方可传入自定义信号量；
    - 超时抛出 ``subprocess.TimeoutExpired``，由调用方决定回退策略。
    """
    ffmpeg_cmd: List[str] = [str(part) for part in cmd]
    sem = semaphore or get_media_semaphore()
    async with sem:
        return await asyncio.to_thread(
            subprocess.run,
            ffmpeg_cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
