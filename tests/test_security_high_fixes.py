"""高危安全漏洞修复回归测试（H-1 ~ H-4）。"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest


# ---------------------------------------------------------------------------
# H-1: router.py 跨平台消息路由任意本地文件读取防护
# ---------------------------------------------------------------------------

def test_h1_cq_text_blocks_arbitrary_local_file_read():
    from neobot.adapters.router import _render_cq_text_to_content

    files = []
    content = _render_cq_text_to_content("[CQ:image,file=/etc/passwd]", files)
    assert files == []
    assert content == ""


def test_h1_resolve_file_blocks_outside_whitelist_even_when_allowed(tmp_path):
    from neobot.adapters.router import _resolve_file_to_discord_file

    secret = tmp_path / "secret.txt"
    secret.write_text("top-secret", encoding="utf-8")

    # 未显式允许时拒绝
    assert _resolve_file_to_discord_file(str(secret), "image", allow_local_path=False) is None
    # 即使显式允许本地路径，不在白名单目录内也拒绝
    assert _resolve_file_to_discord_file(str(secret), "image", allow_local_path=True) is None
    # file:// 协议也拒绝
    assert _resolve_file_to_discord_file(f"file://{secret}", "image", allow_local_path=True) is None


def test_h1_resolve_file_allows_whitelisted_dir_only(monkeypatch, tmp_path):
    from neobot.adapters import router

    allowed_dir = tmp_path / "neobot_images"
    allowed_dir.mkdir()
    ok_file = allowed_dir / "ok.png"
    ok_file.write_bytes(b"\x89PNG\r\n\x1a\n")

    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("secret", encoding="utf-8")
    symlink_escape = allowed_dir / "escape.png"
    symlink_escape.symlink_to(outside_file)

    monkeypatch.setattr(router, "_get_allowed_local_dirs", lambda: [os.path.realpath(str(allowed_dir))])

    # 符号链接逃逸必须被拦截
    assert router._is_safe_local_file(str(symlink_escape)) is False
    # 白名单目录内的普通文件允许通过校验
    assert router._is_safe_local_file(str(ok_file)) is True


# ---------------------------------------------------------------------------
# H-2: 仓库不再包含硬编码默认特权账号
# ---------------------------------------------------------------------------

def test_h2_no_hardcoded_privileged_accounts_in_repo():
    repo_root = Path(__file__).resolve().parents[1]
    data_dir = repo_root / "src" / "neobot" / "core" / "data"
    assert not (data_dir / "permissions.json").exists()
    assert not (data_dir / "admin.json").exists()
    example_file = data_dir / "permissions.example.json"
    assert example_file.exists()
    assert '"users": {}' in example_file.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# H-3: ImageManager Jinja2 自动转义、路径穿越校验与 Playwright SSRF 防护
# ---------------------------------------------------------------------------

def test_h3_image_manager_autoescape_and_path_traversal():
    from neobot.core.managers.image_manager import ImageManager

    mgr = ImageManager()
    # 路径穿越校验
    assert mgr._resolve_safe_path(mgr.template_dir, "../core/data/permissions.json") is None
    assert mgr._resolve_safe_path(mgr.temp_dir, "../../etc/passwd") is None
    assert mgr._resolve_safe_path(mgr.temp_dir, "output.png") is not None

    # Jinja2 自动转义验证
    tmpl = mgr._jinja_env.get_template("github_repo.html")
    rendered = tmpl.render(
        full_name="owner/<script>alert(1)</script>",
        description='<img src="http://127.0.0.1:8080/leak" onerror="alert(1)">',
        owner_avatar="",
        stargazers_count=1,
        forks_count=0,
        open_issues_count=0,
        watchers_count=1,
    )
    assert "<script>alert(1)</script>" not in rendered
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered
    assert '<img src="http://127.0.0.1:8080/leak"' not in rendered


@pytest.mark.asyncio
async def test_h3_playwright_route_guard_blocks_private_and_file_urls():
    from neobot.core.managers.image_manager import ImageManager

    def _make_route(url: str):
        route = MagicMock()
        route.request = MagicMock(url=url)
        route.continue_ = AsyncMock()
        route.abort = AsyncMock()
        return route

    # 拦截 file:// 与内网/回环地址
    for blocked_url in (
        "file:///etc/passwd",
        "http://127.0.0.1:6379/",
        "http://169.254.169.254/latest/meta-data/",
        "http://localhost:8080/admin",
    ):
        r = _make_route(blocked_url)
        await ImageManager._guard_page_request(r)
        r.abort.assert_awaited_once()
        r.continue_.assert_not_awaited()

    # 放行 about:blank 与 data: URL
    for allowed_url in ("about:blank", "data:image/png;base64,AAAA"):
        r = _make_route(allowed_url)
        await ImageManager._guard_page_request(r)
        r.continue_.assert_awaited_once()
        r.abort.assert_not_awaited()


# ---------------------------------------------------------------------------
# H-4: _dispatch_platform_commands 权限检查不再硬编码 permission_granted=True
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_h4_override_permission_check_passes_real_permission_result(monkeypatch):
    from neobot.core.handlers.event_handler import MessageHandler
    from neobot.core.permission import Permission

    handler = MessageHandler(("/",))
    received = []

    @handler.platform_command(["qq"], "赞我", permission=Permission.OP, override_permission_check=True)
    async def fake_poke(bot, ctx, permission_granted: bool):
        received.append(permission_granted)

    mock_pm = MagicMock()
    mock_pm.check_permission = AsyncMock(return_value=False)
    monkeypatch.setattr("neobot.core.handlers.event_handler.permission_manager", mock_pm)

    ctx = MagicMock()
    ctx.platform = "qq"
    ctx.user_id = 10001
    ctx.bot = MagicMock()
    ctx.reply = AsyncMock()

    await handler._dispatch_platform_commands(ctx, raw_text="/赞我", prefix_found="/")
    assert received == [False]
    mock_pm.check_permission.assert_awaited_once_with(10001, Permission.OP)

    # 有权限时传入 True
    mock_pm.check_permission = AsyncMock(return_value=True)
    await handler._dispatch_platform_commands(ctx, raw_text="/赞我", prefix_found="/")
    assert received == [False, True]
