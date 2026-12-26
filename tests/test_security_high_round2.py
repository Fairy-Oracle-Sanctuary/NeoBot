"""本轮 HIGH 修复（H-01 挂载权限 / H-02 CQ 注入与 @everyone / H-03 短链 SSRF）回归测试。"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest


class FakeResponse:
    def __init__(self, status: int, url: str, headers=None):
        self.status = status
        self.url = url
        self.headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeSession:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def _next(self, method, url, kwargs):
        self.calls.append((method, url, kwargs))
        if not self._responses:
            raise AssertionError(f"unexpected request: {method} {url}")
        return self._responses.pop(0)

    def get(self, url, **kwargs):
        return self._next("GET", url, kwargs)

    def request(self, method, url, **kwargs):
        return self._next(method, url, kwargs)


# ---------------------------------------------------------------------------
# H-01: Dockerfile / Compose 非 root UID 可配置并与挂载属主对齐
# ---------------------------------------------------------------------------

def test_h01_dockerfile_and_compose_align_uid():
    root = Path(__file__).resolve().parents[1]
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    assert "ARG NEOBOT_UID" in dockerfile
    assert "ARG NEOBOT_GID" in dockerfile
    assert "USER ${NEOBOT_UID}:${NEOBOT_GID}" in dockerfile

    for name in ("docker-compose.yml", "docker-compose.prod.yml"):
        text = (root / name).read_text(encoding="utf-8")
        assert "user:" in text, name
        assert "NEOBOT_UID" in text, name
        assert "NEOBOT_GID" in text, name


# ---------------------------------------------------------------------------
# H-02: 字符串消息不按 CQ 码解析；Discord 侧禁止 @everyone 与超限 base64
# ---------------------------------------------------------------------------

def test_h02_string_message_converted_to_text_segment():
    from neobot.core.api.base import BaseAPI

    api = BaseAPI(MagicMock(), 1)
    payload = "[CQ:at,qq=all] hello"
    result = api._process_message(payload)
    assert result == [{"type": "text", "data": {"text": payload}}]
    # 消息段列表中的 str 也必须是 text 段
    result2 = api._process_message([payload])
    assert result2 == [{"type": "text", "data": {"text": payload}}]


def test_h02_router_never_emits_discord_mass_mentions():
    from neobot.adapters.router import (
        _render_cq_text_to_content,
        _format_at_text,
    )

    files = []
    content = _render_cq_text_to_content(
        "[CQ:at,qq=all] hi [CQ:at,qq=123456] [CQ:at,qq=123> <@999]", files
    )
    assert "@everyone" not in content
    assert "<@123456>" not in content
    assert "<@123>" not in content
    assert "@all" in content
    assert "@123456" in content
    assert _format_at_text("all") == "@all "
    assert _format_at_text(123) == "@123 "
    assert _format_at_text("<@1>") == "@user "


def test_h02_router_rejects_oversized_base64(monkeypatch):
    from neobot.adapters import router

    monkeypatch.setattr(router, "MAX_BASE64_BYTES", 8)
    huge = "base64://" + "A" * 100
    assert router._resolve_file_to_discord_file(huge, "image") is None


# ---------------------------------------------------------------------------
# H-03: 短链逐跳校验，禁止自动跟随重定向至内网
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_h03_douyin_short_link_blocks_internal_redirect():
    from neobot.plugins.web_parser.parsers.douyin import DouyinParser

    parser = DouyinParser()
    fake = FakeSession([
        FakeResponse(302, "https://v.douyin.com/abc/", {"Location": "http://127.0.0.1:8080/admin"}),
    ])
    parser.get_session = lambda: fake

    result = await parser.get_real_url("https://v.douyin.com/abc/")
    assert result is None
    assert len(fake.calls) == 1
    assert fake.calls[0][2].get("allow_redirects") is False


@pytest.mark.asyncio
async def test_h03_xhs_short_link_blocks_internal_redirect():
    from neobot.plugins.web_parser.parsers.xhs import XhsParser

    parser = XhsParser()
    fake = FakeSession([
        FakeResponse(302, "https://xhslink.com/abc", {"Location": "http://127.0.0.1:8699/album/1"}),
    ])
    parser.get_session = lambda: fake

    result = await parser.get_real_url("https://xhslink.com/abc")
    assert result is None
    assert len(fake.calls) == 1
    assert fake.calls[0][2].get("allow_redirects") is False


@pytest.mark.asyncio
async def test_h03_bili_short_link_blocks_internal_redirect():
    from neobot.plugins.web_parser.parsers.bili import BiliParser

    parser = BiliParser()
    fake = FakeSession([
        FakeResponse(302, "https://b23.tv/abc", {"Location": "http://127.0.0.1:6379/"}),
    ])
    parser.get_session = lambda: fake

    result = await parser.get_real_url("https://b23.tv/abc")
    assert result is None
    assert len(fake.calls) == 1
    assert fake.calls[0][2].get("allow_redirects") is False


@pytest.mark.asyncio
async def test_h03_twitter_short_link_blocks_internal_redirect(monkeypatch):
    import neobot.plugins.twitter_parser as tp

    def fake_validate(url, *args, **kwargs):
        return url.startswith(("https://t.co/", "https://x.com/"))

    monkeypatch.setattr(tp.input_validator, "validate_http_url", fake_validate)

    fake = FakeSession([
        FakeResponse(302, "https://t.co/abc", {"Location": "http://127.0.0.1:8080/internal"}),
    ])

    async def fake_get_session():
        return fake

    monkeypatch.setattr(tp, "_get_session", fake_get_session)

    result = await tp.resolve_short_url("https://t.co/abc")
    assert result is None
    assert len(fake.calls) == 1
    assert fake.calls[0][2].get("allow_redirects") is False


@pytest.mark.asyncio
async def test_h03_twitter_short_link_follows_valid_redirect(monkeypatch):
    import neobot.plugins.twitter_parser as tp

    monkeypatch.setattr(tp.input_validator, "validate_http_url", lambda url, *a, **k: True)

    fake = FakeSession([
        FakeResponse(302, "https://t.co/abc", {"Location": "https://x.com/user/status/123"}),
        FakeResponse(200, "https://x.com/user/status/123"),
    ])

    async def fake_get_session():
        return fake

    monkeypatch.setattr(tp, "_get_session", fake_get_session)

    result = await tp.resolve_short_url("https://t.co/abc")
    assert result == "https://x.com/user/status/123"
    assert len(fake.calls) == 2
    assert all(c[2].get("allow_redirects") is False for c in fake.calls)
