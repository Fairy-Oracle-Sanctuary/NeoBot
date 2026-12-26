"""E-Hentai 解析插件常量：配置默认值、链接正则与缓存上限。"""
from __future__ import annotations

import re

DEFAULT_API_BASE = "http://127.0.0.1:8677"
DEFAULT_TIMEOUT = 30
REDIS_KEY = "neobot:plugin:ehentai_parser:enabled"

# E-Hentai / ExHentai 画廊链接（/g/<gid>/<token>/）
EH_GALLERY_URL_RE = re.compile(
    r"https?://(?:www\.)?(?:e-hentai|exhentai)\.org/g/(\d+)/([a-f0-9]+)",
    re.IGNORECASE,
)
# gid_token 直接输入（如 3645215_4db836130d）
GID_TOKEN_RE = re.compile(r"^\s*(\d+)_([a-f0-9]+)\s*$", re.IGNORECASE)

_MAX_ENABLED_SCOPES = 512
_MAX_PROCESSED = 512
_ERROR_COOLDOWN_SECONDS = 120.0
_PDF_DOWNLOAD_CONCURRENCY = 8
