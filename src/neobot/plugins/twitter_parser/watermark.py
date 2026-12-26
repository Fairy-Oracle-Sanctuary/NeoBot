"""Twitter 媒体水印处理：ffmpeg 滤镜、随机元数据与本地文件服务器注册。

为了兼容测试与运行时动态开关（monkeypatch ``twitter_parser.FFMPEG_AVAILABLE`` /
``get_local_file_server``），这里通过包模块属性动态读取相关依赖。
"""
from __future__ import annotations

import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from typing import Optional

from .constants import _FFMPEG_TIMEOUT, _TWIMG_HEADERS, _WATERMARK_TITLE_WORDS
from .state import logger
from neobot.plugin_support.ffmpeg import run_ffmpeg


def _pkg():
    """返回所属包模块（``neobot.plugins.twitter_parser``）。"""
    return sys.modules[__package__]


def _random_meta_title() -> str:
    """生成随机标题（用于改变文件指纹，无身份信息）。"""
    return f"{random.choice(_WATERMARK_TITLE_WORDS)} {random.randint(1000, 9999)}"


def _random_meta_time() -> str:
    """生成随机 ISO 时间（用于改变文件指纹）。"""
    # 过去 1 年内随机时间，格式 ISO8601（mp4 元数据常用）
    now = time.time()
    random_ts = now - random.uniform(0, 365 * 24 * 3600)
    return datetime.fromtimestamp(random_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _build_watermark_filter(ts_text: str, for_vaapi: bool = False) -> str:
    """
    构建全屏时间戳水印滤镜链：
    - 8 行半透明时间戳从顶到底铺满全屏（防转发内容识别）
    - 右下角一个清晰带黑边的时间戳
    - for_vaapi=True 时在末尾追加 format=nv12,hwupload（软滤镜→GPU 上载，
      h264_vaapi 硬编必需；drawtext 本身仍是 CPU 滤镜，顺序不可颠倒）
    """
    # 时间戳里的冒号在 filter 语法里是分隔符，必须转义
    ts_escaped = ts_text.replace(":", r"\:")
    lines = []
    # 全屏半透明铺底（8 行交错）
    for frac in (0.04, 0.16, 0.28, 0.40, 0.52, 0.64, 0.76, 0.88):
        lines.append(
            f"drawtext=text='{ts_escaped}':fontcolor=white@0.15:"
            f"fontsize=h/22:x=(w-tw)/2:y=h*{frac}"
        )
    # 右下角清晰时间戳
    lines.append(
        f"drawtext=text='{ts_escaped}':fontcolor=white@0.9:fontsize=h/34:"
        f"borderw=2:bordercolor=black@0.7:x=w-text_w-30:y=h-text_h-30"
    )
    if for_vaapi:
        lines.append("format=nv12,hwupload")
    return ",".join(lines)


async def _watermark_video(video_url: str) -> Optional[str]:
    """
    下载推文视频 → ffmpeg 打全屏时间戳水印 + 清空原始元数据 + 写入随机
    元数据（改变文件指纹）→ 注册到本地文件服务器。

    Returns:
        处理后的本地访问 URL；ffmpeg 不可用/下载失败/处理失败时返回 None
        （调用方回退原逻辑）。
    """
    pkg = _pkg()
    if not pkg.FFMPEG_AVAILABLE:
        return None
    server = pkg.get_local_file_server()
    if not server or server.site is None:
        return None

    out_path: Optional[str] = None
    try:
        file_id = await server.download_file(video_url, timeout=120, headers=_TWIMG_HEADERS)
        if not file_id:
            logger.error("[TwitterParser] 水印处理：视频下载失败")
            return None
        src_path = server.download_dir / file_id

        out_fd, out_path = tempfile.mkstemp(suffix=".mp4", dir=server.download_dir)
        os.close(out_fd)

        ts_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        meta_time = _random_meta_time()

        # 命令公共部分（水印滤镜 + 指纹处理 + 随机元数据）
        cmd = [
            "ffmpeg", "-hide_banner", "-y",
            "-i", str(src_path),
            "-vf", _build_watermark_filter(ts_text, for_vaapi=pkg.VAAPI_AVAILABLE),
        ]
        if pkg.VAAPI_AVAILABLE:
            # Intel 核显硬编（N100 无头服务器实测 ~4x，CPU 负载低）；
            # h264_vaapi 需要 init_hw_device + qp 控制质量
            cmd[1:1] = ["-init_hw_device", f"vaapi=va:{pkg.VAAPI_DEVICE}"]
            cmd += ["-c:v", "h264_vaapi", "-qp", "26"]
        else:
            cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23"]
        cmd += [
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart",
            # 清空原始元数据（抹掉 Twitter-vork muxer / 原始 creation_time 痕迹）
            "-map_metadata", "-1",
            # 写入随机元数据（同一视频每次处理结果不同）
            "-metadata", f"title={_random_meta_title()}",
            "-metadata", f"creation_time={meta_time}",
            # bitexact 进一步压掉编码器无关写入，保持输出可复现稳定
            "-fflags", "+bitexact", "-flags:v", "+bitexact", "-flags:a", "+bitexact",
            str(out_path),
        ]
        result = await run_ffmpeg(cmd, timeout=_FFMPEG_TIMEOUT)
        if result.returncode != 0:
            logger.error(f"[TwitterParser] ffmpeg 水印处理失败: {result.stderr[-500:]}")
            return None
        if os.path.getsize(out_path) == 0:
            logger.error("[TwitterParser] ffmpeg 水印输出为空文件")
            return None

        # 注册到本地文件服务器（file_id 基于原 URL + 随机元数据，每次唯一）
        wm_key = f"tw-wm://{video_url}|{meta_time}"
        wm_id = server._generate_file_id(wm_key)
        dest_path = server.download_dir / wm_id
        shutil.copy2(out_path, dest_path)
        server.file_map[wm_id] = dest_path
        logger.info(f"[TwitterParser] 视频水印处理完成: {dest_path.stat().st_size} bytes")
        return f"{server.base_url}/download?id={wm_id}"

    except subprocess.TimeoutExpired:
        logger.error(f"[TwitterParser] ffmpeg 水印处理超时（>{_FFMPEG_TIMEOUT}s）")
        return None
    except Exception as e:
        logger.error(f"[TwitterParser] 水印处理异常: {type(e).__name__}: {e}")
        return None
    finally:
        if out_path and os.path.exists(out_path):
            os.unlink(out_path)


async def _watermark_image(image_url: str) -> Optional[str]:
    """
    下载推文图片 → ffmpeg 打同款时间戳水印（右下角清晰 + 轻量铺底，
    与视频水印视觉对齐）→ 随机元数据改指纹 → 注册本地文件服务器。

    Returns:
        处理后的本地访问 URL；ffmpeg 不可用/下载失败/处理失败时返回 None
        （调用方回退原图逻辑）。
    """
    pkg = _pkg()
    if not pkg.FFMPEG_AVAILABLE:
        return None
    server = pkg.get_local_file_server()
    if not server or server.site is None:
        return None

    out_path: Optional[str] = None
    try:
        file_id = await server.download_file(image_url, timeout=60, headers=_TWIMG_HEADERS)
        if not file_id:
            logger.error("[TwitterParser] 图片水印：下载失败")
            return None
        src_path = server.download_dir / file_id

        # 输出统一为 jpg（源可能是 webp/png，ffmpeg 自动解码）
        out_fd, out_path = tempfile.mkstemp(suffix=".jpg", dir=server.download_dir)
        os.close(out_fd)

        ts_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        meta_time = _random_meta_time()

        # 图片版滤镜：右下角清晰时间戳（与视频同款样式）+ 一条轻量铺底
        ts_escaped = ts_text.replace(":", r"\:")
        vf = (
            f"drawtext=text='{ts_escaped}':fontcolor=white@0.15:fontsize=h/26:"
            f"y=h*0.06:x=(w-tw)/2,"
            f"drawtext=text='{ts_escaped}':fontcolor=white@0.9:fontsize=h/30:"
            f"borderw=2:bordercolor=black@0.7:x=w-text_w-20:y=h-text_h-20"
        )

        cmd = [
            "ffmpeg", "-hide_banner", "-y",
            "-i", str(src_path),
            "-vf", vf,
            "-q:v", "2",
            # 清空原始元数据 + 写入随机元数据（改变文件指纹）
            "-map_metadata", "-1",
            "-metadata", f"title={_random_meta_title()}",
            "-metadata", f"creation_time={meta_time}",
            str(out_path),
        ]
        result = await run_ffmpeg(cmd, timeout=120)
        if result.returncode != 0:
            logger.error(f"[TwitterParser] 图片水印处理失败: {result.stderr[-300:]}")
            return None
        if os.path.getsize(out_path) == 0:
            logger.error("[TwitterParser] 图片水印输出为空文件")
            return None

        # 注册到本地文件服务器（file_id 基于原 URL + 随机元数据，每次唯一）
        wm_key = f"tw-wm-img://{image_url}|{meta_time}"
        wm_id = server._generate_file_id(wm_key)
        dest_path = server.download_dir / wm_id
        shutil.copy2(out_path, dest_path)
        server.file_map[wm_id] = dest_path
        logger.info(f"[TwitterParser] 图片水印处理完成: {dest_path.stat().st_size} bytes")
        return f"{server.base_url}/download?id={wm_id}"

    except subprocess.TimeoutExpired:
        logger.error("[TwitterParser] 图片水印处理超时（>120s）")
        return None
    except Exception as e:
        logger.error(f"[TwitterParser] 图片水印异常: {type(e).__name__}: {e}")
        return None
    finally:
        if out_path and os.path.exists(out_path):
            os.unlink(out_path)


