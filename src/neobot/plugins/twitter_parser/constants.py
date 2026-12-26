"""Twitter 解析插件的常量与正则（无状态，供各子模块共享）。"""
from __future__ import annotations

import os
import re

# FixTweet API，可通过环境变量覆盖（例如自建实例）
API_BASE = os.environ.get("TWITTER_PARSER_API", "https://api.fxtwitter.com").rstrip("/")
REQUEST_TIMEOUT = 15
REDIS_KEY = "neobot:plugin:twitter_parser:enabled"

# twitter.com/x.com 状态页链接（支持 /i/status 形式）
STATUS_URL_RE = re.compile(
    r"https?://(?:www\.)?(?:twitter\.com|x\.com)/(?:[A-Za-z0-9_]{1,20}|i)/status/(\d+)",
    re.IGNORECASE,
)
# X 短链
TCO_URL_RE = re.compile(r"https?://t\.co/[A-Za-z0-9]+", re.IGNORECASE)

# 开关内存缓存上限，防止长期运行无限增长
_MAX_ENABLED_SCOPES = 512
# 自动解析的消息去重上限
_MAX_PROCESSED = 512
# 相同失败提示的冷却时间（秒）
_ERROR_COOLDOWN_SECONDS = 120.0

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# twimg 媒体下载请求头
_TWIMG_HEADERS = {
    "User-Agent": _USER_AGENT,
    "Referer": "https://x.com/",
}

# 随机元数据标题词池（每次处理生成不同标题/时间，改变文件指纹）
_WATERMARK_TITLE_WORDS = [
    "video", "clip", "daily", "moment", "record", "share", "fun",
    "story", "life", "happy", "vlog", "scene",
]
_FFMPEG_TIMEOUT = 300  # 1080p 全片重编码最坏情况
VAAPI_DEVICE = "/dev/dri/renderD128"
