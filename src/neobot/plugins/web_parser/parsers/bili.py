# -*- coding: utf-8 -*-
import asyncio
import re
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Optional, Dict, Any, List, Union
from urllib.parse import urljoin
from neobot.plugin_api import logger, input_validator, global_config, download_to_local, get_local_file_server
from neobot.models import MessageEvent, MessageSegment
from ..base import BaseParser
from ..utils import format_duration

from bilibili_api import video, select_client, Credential
from bilibili_api.exceptions import ResponseCodeException
try:
    import aiohttp
    AIOHTTP_AVAILABLE = True
except ImportError:
    AIOHTTP_AVAILABLE = False
    logger.warning("[B站解析器] aiohttp 未安装，音视频合并功能将不可用")

# bilibili_api-python 可用性标志
BILI_API_AVAILABLE = True

# ffmpeg 可用性标志
FFMPEG_AVAILABLE = False
# 限制并发 ffmpeg 合并任务，避免多条视频同时转码耗尽 CPU/内存
_FFMPEG_SEMAPHORE = asyncio.Semaphore(2)
try:
    subprocess.run(['ffmpeg', '-version'], capture_output=True, check=True)
    FFMPEG_AVAILABLE = True
    logger.success("[B站解析器] ffmpeg 已安装，支持合并音视频")
except (subprocess.CalledProcessError, FileNotFoundError):
    logger.warning("[B站解析器] ffmpeg 未安装，视频可能没有声音。建议安装 ffmpeg 以获得完整音视频体验")

# 显式指定使用 aiohttp，避免与其他库冲突
try:
    select_client("aiohttp")
except Exception as e:
    logger.warning(f"设置 bilibili_api 客户端失败: {e}")


def _bili_http_timeout(seconds: float):
    """aiohttp 3.12+ 的 timeout 必须是 ClientTimeout，传 int 会直接抛 ValueError。"""
    return aiohttp.ClientTimeout(total=float(seconds))


def collect_bili_media_urls(download_url_data: Any) -> List[str]:
    """
    从 get_download_url 的原始数据里抽出可下载地址。

    优先 durl（音视频在一个文件里，QQ 能直接播），再是 dash 视频的 baseUrl 与备用地址。
    主地址经常 403，备用地址往往还能下。
    """
    if not isinstance(download_url_data, dict):
        return []
    urls: List[str] = []

    def _push(value: Any) -> None:
        if isinstance(value, str) and value.startswith("http"):
            urls.append(value)
        elif isinstance(value, list):
            for item in value:
                _push(item)

    durl = download_url_data.get("durl") or []
    if isinstance(durl, list):
        for item in durl:
            if not isinstance(item, dict):
                continue
            for key in ("url", "baseUrl", "base_url"):
                _push(item.get(key))
            _push(item.get("backup_url") or item.get("backupUrl"))

    dash = download_url_data.get("dash")
    if isinstance(dash, dict):
        videos = dash.get("video") or []
        if isinstance(videos, list):
            for item in videos:
                if not isinstance(item, dict):
                    continue
                for key in ("baseUrl", "base_url", "url"):
                    _push(item.get(key))
                _push(item.get("backupUrl") or item.get("backup_url"))

    seen = set()
    ordered: List[str] = []
    for item in urls:
        if item in seen:
            continue
        seen.add(item)
        ordered.append(item)
    return ordered


def bili_request_headers(credential: Any = None) -> Dict[str, str]:
    """B 站 CDN 没有 Referer / Cookie 时经常直接 403。"""
    headers = {
        "Referer": "https://www.bilibili.com/",
        "Origin": "https://www.bilibili.com",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
    }
    if credential is not None and hasattr(credential, "get_cookies"):
        try:
            cookies = credential.get_cookies() or {}
        except Exception:
            cookies = {}
        parts = [f"{key}={value}" for key, value in cookies.items() if value]
        if parts:
            headers["Cookie"] = "; ".join(parts)
    return headers


def _is_fragment_url(url: str) -> bool:
    path = url.split("?", 1)[0].lower()
    return path.endswith(".m4s")


class BiliParser(BaseParser):
    """
    B站视频解析器（使用 bilibili-api-python 库）
    """

    # 解析失败重试：最多尝试 3 次，全部失败才报错
    max_parse_attempts = 3
    
    def __init__(self):
        super().__init__()
        self.parser_name = "bili"
        self.name = "B站解析器"
        self.url_pattern = re.compile(r"https?://(?:www\.)?(bilibili\.com/video/\w+|b23\.tv/[a-zA-Z0-9]+)")
        self.nickname = "B站视频解析"
        

    
    def _get_credential(self) -> Optional[Credential]:
        """获取 B 站登录凭证"""
        try:
            bili_config = global_config.bilibili
            if bili_config.sessdata and bili_config.bili_jct and bili_config.buvid3:
                return Credential(
                    sessdata=bili_config.sessdata,
                    bili_jct=bili_config.bili_jct,
                    buvid3=bili_config.buvid3,
                    dedeuserid=bili_config.dedeuserid
                )
        except (AttributeError, KeyError):
            pass
        return None

    async def parse(self, url: str) -> Optional[Dict[str, Any]]:
        """
        解析B站视频信息
        
        Args:
            url (str): B站视频URL
            
        Returns:
            Optional[Dict[str, Any]]: 视频信息字典，如果失败则返回None
        """
        # 提取 BV 号
        bvid = self.extract_bvid(url)
        if not bvid:
            logger.error(f"[{self.name}] 无法从 URL 提取 BV 号: {url}")
            return None
        
        try:
            if BILI_API_AVAILABLE:
                # 使用 bilibili-api-python 库（加总超时，防止代理慢导致挂起数十秒）
                credential = self._get_credential()
                v = video.Video(bvid=bvid, credential=credential)
                info = await asyncio.wait_for(v.get_info(), timeout=10)
                
                # 处理封面 URL
                cover_url = info.get('pic', '')
                if cover_url:
                    cover_url = cover_url.split('@')[0]
                    if cover_url.startswith('//'):
                        cover_url = 'https:' + cover_url
                
                # 处理 UP 主头像
                owner = info.get('owner', {})
                owner_name = owner.get('name', '未知UP主')
                owner_face = owner.get('face', '')
                if owner_face:
                    if owner_face.startswith('//'):
                        owner_face = 'https:' + owner_face
                    owner_face = owner_face.split('@')[0]
                
                # 处理统计信息
                stat = info.get('stat', {})
                
                return {
                    "title": info.get('title', '未知标题'),
                    "bvid": bvid,
                    "aid": info.get('aid', 0),
                    "duration": info.get('duration', 0),
                    "cover_url": cover_url,
                    "play": stat.get('view', 0),
                    "like": stat.get('like', 0),
                    "coin": stat.get('coin', 0),
                    "favorite": stat.get('favorite', 0),
                    "share": stat.get('share', 0),
                    "danmaku": stat.get('danmaku', 0),
                    "owner_name": owner_name,
                    "owner_avatar": owner_face,
                    "followers": info.get('owner', {}).get('fans', 0),
                    "description": info.get('desc', ''),
                    "pubdate": info.get('pubdate', 0),
                }
            else:
                # 备用方案：直接解析页面
                return await self._parse_fallback(url, bvid)
                
        except ResponseCodeException as e:
            logger.error(f"[{self.name}] API 返回错误: {e.code} - {e.msg}")
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            logger.error(f"[{self.name}] 解析视频信息失败: {type(e).__name__}: {e}")
            if BILI_API_AVAILABLE:
                logger.info(f"[{self.name}] 尝试备用解析方案")
                return await self._parse_fallback(url, bvid)
        
        return None
    
    async def _parse_fallback(self, url: str, bvid: str) -> Optional[Dict[str, Any]]:
        """
        备用解析方案（不使用 bilibili-api-python）
        
        Args:
            url (str): B站视频URL
            bvid (str): BV号
            
        Returns:
            Optional[Dict[str, Any]]: 视频信息字典
        """
        try:
            session = self.get_session()
            clean_url = url.split('?')[0]
            if '#/' in clean_url:
                clean_url = clean_url.split('#/')[0]

            # SSRF 防护：仅允许 http/https 且拒绝内网/回环地址
            if not input_validator.validate_http_url(clean_url):
                logger.warning(f"[{self.name}] 拒绝访问不安全的 URL: {clean_url[:200]}")
                return None

            async with session.get(clean_url, headers=self.HEADERS, timeout=_bili_http_timeout(5)) as response:
                response.raise_for_status()
                text = await response.text()
                
                # 提取标题
                import re
                title_match = re.search(r'<h1[^>]*>([^<]+)</h1>', text)
                title = title_match.group(1).strip() if title_match else '未知标题'
                
                # 提取播放量等信息
                play_match = re.search(r'"view":(\d+)', text)
                play = int(play_match.group(1)) if play_match else 0
                
                like_match = re.search(r'"like":(\d+)', text)
                like = int(like_match.group(1)) if like_match else 0
                
                coin_match = re.search(r'"coin":(\d+)', text)
                coin = int(coin_match.group(1)) if coin_match else 0
                
                favorite_match = re.search(r'"favorite":(\d+)', text)
                favorite = int(favorite_match.group(1)) if favorite_match else 0
                
                share_match = re.search(r'"share":(\d+)', text)
                share = int(share_match.group(1)) if share_match else 0
                
                # 提取 UP 主信息
                owner_match = re.search(r'"name":"([^"]+)"', text)
                owner_name = owner_match.group(1) if owner_match else '未知UP主'
                
                face_match = re.search(r'"face":"([^"]+)"', text)
                owner_face = face_match.group(1) if face_match else ''
                if owner_face:
                    if owner_face.startswith('//'):
                        owner_face = 'https:' + owner_face
                    owner_face = owner_face.split('@')[0]
                
                return {
                    "title": title,
                    "bvid": bvid,
                    "aid": 0,
                    "duration": 0,
                    "cover_url": '',
                    "play": play,
                    "like": like,
                    "coin": coin,
                    "favorite": favorite,
                    "share": share,
                    "danmaku": 0,
                    "owner_name": owner_name,
                    "owner_avatar": owner_face,
                    "followers": 0,
                    "description": '',
                    "pubdate": 0,
                }
                
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            logger.error(f"[{self.name}] 备用解析方案失败: {type(e).__name__}: {e}")
        
        return None
    
    def extract_bvid(self, url: str) -> Optional[str]:
        """
        从 URL 中提取 BV 号
        
        Args:
            url (str): B站视频URL
            
        Returns:
            Optional[str]: BV号，如果失败则返回None
        """
        # 方式1: 直接从 URL 中提取
        bvid_match = re.search(r'/video/(BV\w+)', url)
        if bvid_match:
            return bvid_match.group(1)
        
        # 方式2: 从短链接跳转后提取
        if 'b23.tv' in url:
            try:
                # 简单处理，不实际跳转，直接尝试提取
                bvid_match = re.search(r'BV\w{10}', url)
                if bvid_match:
                    return bvid_match.group(0)
            except (aiohttp.ClientError, asyncio.TimeoutError):
                pass
        
        return None
    
    async def get_real_url(self, short_url: str) -> Optional[str]:
        """
        获取B站短链接的真实URL

        兼容 301/302/303/307/308 状态码，并同时尝试 HEAD / GET；
        所有重定向目标均逐跳做 SSRF 校验，禁止自动跟随未知跳转。
        
        Args:
            short_url (str): B站短链接
            
        Returns:
            Optional[str]: 真实URL，如果失败则返回None
        """
        session = self.get_session()
        last_error: Optional[Exception] = None
        redirect_statuses = (301, 302, 303, 307, 308)

        # 1. 先 HEAD 后 GET，均不自动跟随重定向，手动读取并校验 Location
        for method in ("HEAD", "GET"):
            try:
                async with session.request(
                    method,
                    short_url,
                    headers=self.HEADERS,
                    allow_redirects=False,
                    timeout=_bili_http_timeout(10),
                ) as response:
                    location = response.headers.get("Location")
                    if (response.status in redirect_statuses or response.status == 200) and location:
                        candidate = urljoin(str(response.url), location)
                        if input_validator.validate_http_url(
                            candidate, fail_closed_on_dns_error=True
                        ):
                            return candidate
                        logger.warning(
                            f"[{self.name}] 拒绝短链接重定向到不安全地址: {candidate[:120]}"
                        )
                        return None
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
                last_error = e
                continue

        # 2. 兜底：手动逐跳跟随重定向并逐跳校验（不自动跟随）
        current_url = short_url
        try:
            for _ in range(6):
                async with session.get(
                    current_url,
                    headers=self.HEADERS,
                    allow_redirects=False,
                    timeout=_bili_http_timeout(10),
                ) as response:
                    if response.status in redirect_statuses:
                        location = response.headers.get("Location")
                        if not location:
                            break
                        next_url = urljoin(current_url, location)
                        if not input_validator.validate_http_url(
                            next_url, fail_closed_on_dns_error=True
                        ):
                            logger.warning(
                                f"[{self.name}] 拒绝短链接重定向到不安全地址: {next_url[:120]}"
                            )
                            return None
                        current_url = next_url
                        continue
                    final_url = str(response.url)
                    if final_url and final_url != short_url:
                        return final_url
                    break
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            last_error = e

        if last_error is not None:
            logger.error(f"[{self.name}] 获取真实URL失败: {type(last_error).__name__}: {last_error}")
        else:
            logger.error(f"[{self.name}] 获取真实URL失败: 短链接未返回跳转地址 ({short_url})")
        return None
    
    async def get_direct_video_url(self, video_url: str, bvid: str) -> Optional[str]:
        """
        获取B站视频直链（通过本地文件服务器下载）
        
        Args:
            video_url (str): B站视频的完整URL
            bvid (str): BV号
            
        Returns:
            Optional[str]: 本地视频 URL，如果失败则返回None
        """
        if not BILI_API_AVAILABLE:
            return None
        
        try:
            credential = self._get_credential()
            v = video.Video(bvid=bvid, credential=credential)
            # 先获取视频信息以获取 cid（加超时，防止代理慢挂起）
            info = await asyncio.wait_for(v.get_info(), timeout=10)
            cid = info.get('cid', 0)
            
            if not cid:
                return None
            
            # html5=True 通常给出 durl（音视频合一）。主 CDN 地址经常 403，要顺着备用地址试。
            html5_data = await asyncio.wait_for(
                v.get_download_url(cid=cid, html5=True), timeout=10
            )
            dash_data = None
            candidates = collect_bili_media_urls(html5_data)
            progressive = [item for item in candidates if not _is_fragment_url(item)]
            if not progressive:
                logger.info(f"[{self.name}] html5 没有合一地址，改拉 dash 流")
                dash_data = await asyncio.wait_for(
                    v.get_download_url(cid=cid, html5=False), timeout=10
                )
                candidates = collect_bili_media_urls(html5_data) + collect_bili_media_urls(dash_data)
                progressive = [item for item in candidates if not _is_fragment_url(item)]

            headers = bili_request_headers(credential)
            # 直连：走系统代理时 B 站 CDN 经常 403
            for media_url in progressive:
                local_url = await download_to_local(
                    media_url, timeout=120, headers=headers, trust_env=False
                )
                if local_url:
                    logger.success(f"[{self.name}] 视频已下载到本地: {local_url}")
                    return local_url

            fragments = [item for item in candidates if _is_fragment_url(item)]
            merge_source = dash_data if isinstance(dash_data, dict) else html5_data
            if fragments and FFMPEG_AVAILABLE and AIOHTTP_AVAILABLE and isinstance(merge_source, dict):
                logger.info(f"[{self.name}] 合一地址下载失败，尝试合并 m4s")
                local_url = await self._download_and_merge_m4s(
                    fragments[0], headers, bvid, merge_source
                )
                if local_url:
                    return local_url

            logger.error(f"[{self.name}] 下载到本地失败")
            return None
                
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, ResponseCodeException) as e:
            logger.error(f"[{self.name}] 获取视频直链失败: {type(e).__name__}: {e}")
        
        return None
    
    async def _download_and_merge_m4s(self, video_url: str, headers: Dict[str, str], bvid: str, download_url_data: Dict) -> Optional[str]:
        """
        下载并合并 m4s 视频和音频流
        
        Args:
            video_url (str): 视频流 URL
            headers (Dict[str, str]): 请求头
            bvid (str): BV号
            download_url_data (Dict): 下载 URL 数据
            
        Returns:
            Optional[str]: 合并后的本地视频 URL，如果失败则返回None
        """
        if not FFMPEG_AVAILABLE:
            logger.warning("[B站解析器] ffmpeg 不可用，无法合并音视频")
            return None
        
        if not AIOHTTP_AVAILABLE:
            logger.warning("[B站解析器] aiohttp 不可用，无法合并音视频")
            return None
        
        try:
            logger.info(f"[{self.name}] 开始下载并合并 m4s 音视频...")

            # SSRF 防护：仅允许 http/https 且拒绝内网/回环地址
            if not input_validator.validate_http_url(video_url):
                logger.warning(f"[{self.name}] 拒绝下载不安全的视频流 URL: {str(video_url)[:200]}")
                return None

            # 创建共享的 ClientSession 用于下载
            async with aiohttp.ClientSession() as session:
                # 下载视频流
                video_file = tempfile.NamedTemporaryFile(suffix='.m4s', delete=False)
                video_file.close()
                
                async with session.get(video_url, headers=headers, timeout=_bili_http_timeout(60)) as response:
                    if response.status != 200:
                        logger.error(f"[{self.name}] 下载视频流失败: HTTP {response.status}")
                        return None
                    
                    with open(video_file.name, 'wb') as f:
                        while True:
                            chunk = await response.content.read(8192)
                            if not chunk:
                                break
                            f.write(chunk)
                
                logger.info(f"[{self.name}] 视频流下载完成: {video_file.name}")
                
                # 从 download_url_data 中提取音频 URL
                # B站的 dash 格式包含视频和音频流
                audio_url = None
                if isinstance(download_url_data, dict):
                    # 尝试 dash 格式（推荐）
                    if 'dash' in download_url_data and isinstance(download_url_data['dash'], dict):
                        dash = download_url_data['dash']
                        if 'audio' in dash and isinstance(dash['audio'], list) and len(dash['audio']) > 0:
                            # 获取第一个音频流
                            audio_item = dash['audio'][0]
                            audio_url = audio_item.get('baseUrl') or audio_item.get('url') or audio_item.get('backupUrl')
                            logger.debug(f"[{self.name}] 从 dash.audio 提取音频 URL: {audio_url is not None}")
                        elif 'audio' in dash and isinstance(dash['audio'], dict):
                            audio_url = dash['audio'].get('baseUrl') or dash['audio'].get('url')
                            logger.debug(f"[{self.name}] 从 dash.audio (dict) 提取音频 URL: {audio_url is not None}")
                    
                    # 尝试 durl 格式（非分段流）
                    elif 'durl' in download_url_data:
                        if isinstance(download_url_data['durl'], list) and len(download_url_data['durl']) > 0:
                            main_url = download_url_data['durl'][0].get('url') or download_url_data['durl'][0].get('baseUrl')
                            if main_url:
                                video_url = main_url
                                logger.debug(f"[{self.name}] 使用 durl 主 URL: {video_url}")
                
                if not audio_url or not input_validator.validate_http_url(audio_url):
                    logger.warning(f"[{self.name}] 无法从 download_url_data 中提取有效的音频 URL")
                    logger.debug(f"[{self.name}] download_url_data 结构: {download_url_data}")
                    os.unlink(video_file.name)
                    return None

                # durl 分支可能覆盖了 video_url，再次校验
                if not input_validator.validate_http_url(video_url):
                    logger.warning(f"[{self.name}] 拒绝下载不安全的视频流 URL: {str(video_url)[:200]}")
                    os.unlink(video_file.name)
                    return None

                # 下载音频流
                audio_file = tempfile.NamedTemporaryFile(suffix='.m4s', delete=False)
                audio_file.close()
                
                async with session.get(audio_url, headers=headers, timeout=_bili_http_timeout(60)) as response:
                    if response.status != 200:
                        logger.error(f"[{self.name}] 下载音频流失败: HTTP {response.status}")
                        os.unlink(video_file.name)
                        return None
                    
                    with open(audio_file.name, 'wb') as f:
                        while True:
                            chunk = await response.content.read(8192)
                            if not chunk:
                                break
                            f.write(chunk)
            
            logger.info(f"[{self.name}] 音频流下载完成: {audio_file.name}")
            
            # 使用 ffmpeg 合并视频和音频
            merged_file = tempfile.NamedTemporaryFile(suffix='.mp4', delete=False)
            merged_file.close()
            
            # ffmpeg命令：使用ffmpeg -i多次输入，然后合并
            # 先转换视频流（移除音频），然后添加音频流
            ffmpeg_cmd = [
                'ffmpeg', '-y', '-i', video_file.name, '-i', audio_file.name,
                '-c:v', 'libx264', '-c:a', 'aac',
                '-shortest', merged_file.name
            ]
            
            logger.debug(f"[{self.name}] ffmpeg命令: {' '.join(ffmpeg_cmd)}")
            
            # 在线程中执行同步 subprocess.run，避免阻塞 asyncio 事件循环
            async with _FFMPEG_SEMAPHORE:
                result = await asyncio.to_thread(
                    subprocess.run, ffmpeg_cmd,
                    capture_output=True, text=True, timeout=300,
                )
            
            # 详细记录ffmpeg输出
            if result.stdout:
                logger.debug(f"[{self.name}] ffmpeg stdout: {result.stdout}")
            if result.stderr:
                logger.debug(f"[{self.name}] ffmpeg stderr: {result.stderr}")
            
            if result.returncode != 0:
                logger.error(f"[{self.name}] ffmpeg 合并失败: {result.stderr}")
                os.unlink(video_file.name)
                os.unlink(audio_file.name)
                return None
            
            # 验证输出文件
            merged_size = os.path.getsize(merged_file.name)
            logger.debug(f"[{self.name}] 合并文件大小: {merged_size} bytes")
            
            if merged_size == 0:
                logger.error(f"[{self.name}] ffmpeg生成了空文件，命令可能有问题")
                logger.error(f"[{self.name}] ffmpeg命令: {' '.join(ffmpeg_cmd)}")
                if result.stderr:
                    logger.error(f"[{self.name}] ffmpeg错误输出: {result.stderr}")
                os.unlink(video_file.name)
                os.unlink(audio_file.name)
                return None
            
            logger.info(f"[{self.name}] 音视频合并成功: {merged_file.name} ({merged_size} bytes)")
            
            server = get_local_file_server()
            merged_url = None
            if server and server.site is not None:
                try:
                    merged_url = server.publish_local_file(
                        Path(merged_file.name),
                        content_type="video/mp4",
                        filename="bilibili.mp4",
                    )
                    if merged_url:
                        logger.success(f"[{self.name}] 合并后的视频已上传到本地服务器: {merged_url}")
                except Exception as e:
                    logger.error(f"[{self.name}] 上传合并文件失败: {e}")
                    merged_url = None
            
            # 清理临时文件
            try:
                os.unlink(video_file.name)
                os.unlink(audio_file.name)
                os.unlink(merged_file.name)
            except (OSError, PermissionError) as e:
                logger.warning(f"[{self.name}] 清理临时文件失败: {e}")
            
            if merged_url:
                logger.success(f"[{self.name}] 合并后的视频已上传到本地服务器: {merged_url}")
                return merged_url
            
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, OSError, subprocess.SubprocessError) as e:
            logger.error(f"[{self.name}] 合并音视频失败: {type(e).__name__}: {e}")
        
        return None
    
    async def format_response(self, event: MessageEvent, data: Dict[str, Any]) -> List[Any]:
        """
        格式化B站视频响应消息
        
        Args:
            event (MessageEvent): 消息事件对象
            data (Dict[str, Any]): 视频信息
            
        Returns:
            List[Any]: 消息段列表
        """
        # 检查视频时长
        video_message: Union[str, MessageSegment]
        direct_url = None
        if data['duration'] > 7200:  # 2小时 = 7200秒
            video_message = "视频时长超过2小时，不进行解析。"
        else:
            # 构建完整的B站视频URL
            video_url = f"https://www.bilibili.com/video/{data.get('bvid', '')}"
            bvid = data.get('bvid', '')
            direct_url = await self.get_direct_video_url(video_url, bvid)
            if direct_url:
                video_message = MessageSegment.video(direct_url)
            else:
                video_message = "视频解析失败，无法获取直链。"

        # 平均解析时长（附加到结果，来自 parse_stats）
        avg_line = ""
        try:
            from ..parse_stats import average_parse, fmt_cost
            avg_ms = await average_parse("bili")
            if avg_ms is not None:
                avg_line = f"\n📊 平均解析时长: {fmt_cost(avg_ms)}"
        except Exception:
            pass

        page_url = f"https://www.bilibili.com/video/{data.get('bvid', '')}"
        text_message = (
            f"BiliBili 视频解析\n"
            f"--------------------\n"
            f" UP主: {data['owner_name']}\n"
            f" 粉丝: {self.format_count(data['followers'])}\n"
            f"--------------------\n"
            f" 标题: {data['title']}\n"
            f" BV号: {data['bvid']}\n"
            f" 链接: {page_url}\n"
            f" 时长: {format_duration(data['duration'])}\n"
            f"--------------------\n"
            f" 数据:\n"
            f"   播放: {self.format_count(data['play'])}\n"
            f"   点赞: {self.format_count(data['like'])}\n"
            f"   投币: {self.format_count(data['coin'])}\n"
            f"   收藏: {self.format_count(data['favorite'])}\n"
            f"   转发: {self.format_count(data['share'])}\n"
            f"   弹幕: {self.format_count(data.get('danmaku', 0))}\n"
            f"{avg_line}"
        )

        # 封面/头像走本地中转。直接把 hdslb 链接交给 NapCat 会因没有 Referer 而 403，
        # 整条合并转发一起失败。下不下来就只留文字，不把防盗链地址塞进消息。
        image_headers = bili_request_headers(self._get_credential())
        cover_local = None
        avatar_local = None
        if data.get("cover_url"):
            cover_local = await download_to_local(
                data["cover_url"], timeout=30, headers=image_headers, trust_env=False
            )
        if data.get("owner_avatar"):
            avatar_local = await download_to_local(
                data["owner_avatar"], timeout=30, headers=image_headers, trust_env=False
            )

        image_message_segment = [MessageSegment.text("B站封面：")]
        if cover_local:
            image_message_segment.append(MessageSegment.image(cover_local))
        else:
            image_message_segment.append(MessageSegment.text("（封面下载失败，请打开链接查看）"))

        up_info_segment = [MessageSegment.text("UP主头像：")]
        if avatar_local:
            up_info_segment.append(MessageSegment.image(avatar_local))
        else:
            up_info_segment.append(MessageSegment.text(data.get("owner_name") or ""))

        # 媒体节点放前面（封面、头像、视频），文字信息放最后
        nodes = [
            event.bot.build_forward_node(user_id=event.self_id, nickname=self.nickname, message=image_message_segment),
            event.bot.build_forward_node(user_id=event.self_id, nickname=self.nickname, message=up_info_segment)
        ]
        # 视频/失败提示节点：视频是媒体放最前，纯文字提示放最后（文字区）
        video_node = event.bot.build_forward_node(user_id=event.self_id, nickname=self.nickname, message=video_message)
        if isinstance(video_message, MessageSegment):
            nodes.insert(0, video_node)
        else:
            nodes.append(video_node)
        # 文字信息节点最后
        nodes.append(event.bot.build_forward_node(user_id=event.self_id, nickname=self.nickname, message=text_message))

        # 媒体只在合并转发内展示，不单独直接发
        return nodes
    
    def should_handle_url(self, url: str) -> bool:
        """
        判断是否应该处理该URL
        
        Args:
            url (str): URL
            
        Returns:
            bool: 是否应该处理
        """
        return bool(self.url_pattern.search(url))
