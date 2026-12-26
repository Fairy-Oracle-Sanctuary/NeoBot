"""
外部插件包管理指令（管理员专用）。

/plugin list                      查看外部插件及加载/禁用状态
/plugin info <name>               查看插件详细信息
/plugin install <目录|zip>        安装并热加载外部插件包
/plugin update <name> <目录|zip>  更新外部插件（失败自动回滚）
/plugin uninstall <name>          卸载外部插件（停止运行并删除目录）
/plugin enable <name>             启用外部插件（持久化）
/plugin disable <name>            禁用外部插件（持久化）
/plugin reload <name>             热重载外部插件（或内置插件）
/plugin trust <name> <low|high|default>  设置/清除插件信任级别（热重载生效）
/plugin sync                      重新同步外部插件目录
"""
from __future__ import annotations

from neobot.plugin_api import (
    Bot,
    MessageEvent,
    ModuleLogger,
    Permission,
    define_plugin,
    platform_command,
    plugin_manager,
)

logger = ModuleLogger("PluginAdmin")

plugin_manifest = define_plugin(
    name="plugin_admin",
    description="管理外部独立插件包（安装/更新/卸载/启停/重载）",
    usage=(
        "/plugin list\n"
        "/plugin info <name>\n"
        "/plugin install <目录或zip>\n"
        "/plugin update <name> <目录或zip>\n"
        "/plugin uninstall <name>\n"
        "/plugin enable <name>\n"
        "/plugin disable <name>\n"
        "/plugin reload <name>\n"
        "/plugin trust <name> <low|high|default>\n"
        "/plugin sync"
    ),
    version="0.2.0",
    author="NeoBot",
)


def _format_plugin_line(item: dict) -> str:
    state = "已加载" if item.get("loaded") else ("已禁用" if item.get("disabled") else "未加载")
    deps = f" 依赖={','.join(item['dependencies'])}" if item.get("dependencies") else ""
    trust = item.get("trust_effective", item.get("trust_requested", "low"))
    isolation = item.get("isolation", "inprocess")
    caps = ",".join(item.get("capabilities") or []) or "默认"
    return (
        f"- {item['name']} v{item['version']} [{state}]"
        f" [信任={trust} 隔离={isolation} 权限={caps}]"
        f" ({item.get('description') or '无描述'}){deps}"
    )


@platform_command(["qq", "discord"], "plugin", permission=Permission.ADMIN)
async def handle_plugin_command(bot: Bot, event: MessageEvent, args: list[str]):
    if not args:
        await event.reply("用法：/plugin list|info|install|update|uninstall|enable|disable|reload|sync ...")
        return
    sub = args[0].lower()
    rest = args[1:]

    if sub == "list":
        items = plugin_manager.list_external_plugins()
        if not items:
            await event.reply("当前没有已安装的外部插件。插件目录：" + ", ".join(
                str(p) for p in plugin_manager.get_external_dirs()
            ))
            return
        lines = ["外部插件列表："] + [_format_plugin_line(item) for item in items]
        await event.reply("\n".join(lines))
        return

    if sub == "info":
        if not rest:
            await event.reply("用法：/plugin info <name>")
            return
        item = next(
            (x for x in plugin_manager.list_external_plugins() if x["name"] == rest[0]),
            None,
        )
        if item is None:
            await event.reply(f"未安装外部插件：{rest[0]}")
            return
        await event.reply(
            f"插件：{item['name']} v{item['version']}\n"
            f"描述：{item['description'] or '无'}\n"
            f"作者：{item['author'] or '未知'}\n"
            f"许可：{item['license'] or '未声明'}\n"
            f"入口：{item['entry']}\n"
            f"契约版本：{item['api_version']}\n"
            f"插件依赖：{', '.join(item['dependencies']) or '无'}\n"
            f"Python 依赖：{', '.join(item['python_dependencies']) or '无'}\n"
            f"声明信任：{item.get('trust_requested', 'low')}"
            f"（管理员覆盖：{item.get('trust_override') or '无'}，"
            f"生效：{item.get('trust_effective', 'low')}）\n"
            f"申请权限：{', '.join(item.get('permissions') or []) or '无'}\n"
            f"已授予能力：{', '.join(item.get('capabilities') or []) or '无（仅自身目录只读+专属数据目录）'}\n"
            f"隔离模式：{item.get('isolation', 'inprocess')}"
            f"{'（独立进程运行中）' if item.get('process_alive') else ''}\n"
            f"状态：{'已加载' if item['loaded'] else '未加载'}"
            f"{'（已禁用）' if item['disabled'] else ''}\n"
            f"目录：{item['root_dir']}"
        )
        return

    if sub == "sync":
        await plugin_manager.sync_external_plugins()
        await event.reply("外部插件目录已同步。")
        return

    if sub == "install":
        if not rest:
            await event.reply("用法：/plugin install <目录或zip路径>")
            return
        source = " ".join(rest)
        try:
            package = await plugin_manager.install_plugin_package(source)
            await event.reply(f"✅ 已安装并加载 {package.name} v{package.manifest.version}")
        except Exception as exc:
            logger.error(f"安装外部插件失败: {type(exc).__name__}: {exc}")
            await event.reply(f"❌ 安装失败：{exc}")
        return

    if sub == "update":
        if len(rest) < 2:
            await event.reply("用法：/plugin update <name> <目录或zip路径>")
            return
        name, source = rest[0], " ".join(rest[1:])
        try:
            package = await plugin_manager.update_plugin_package(name, source)
            await event.reply(f"✅ 已更新 {package.name} 到 v{package.manifest.version}")
        except Exception as exc:
            logger.error(f"更新外部插件失败: {type(exc).__name__}: {exc}")
            await event.reply(f"❌ 更新失败（已尝试回滚）：{exc}")
        return

    if sub == "uninstall":
        if not rest:
            await event.reply("用法：/plugin uninstall <name>")
            return
        try:
            await plugin_manager.uninstall_plugin_package(rest[0])
            await event.reply(f"✅ 已卸载 {rest[0]}")
        except Exception as exc:
            await event.reply(f"❌ 卸载失败：{exc}")
        return

    if sub == "enable":
        if not rest:
            await event.reply("用法：/plugin enable <name>")
            return
        try:
            await plugin_manager.enable_plugin_package(rest[0])
            await event.reply(f"✅ 已启用 {rest[0]}")
        except Exception as exc:
            await event.reply(f"❌ 启用失败：{exc}")
        return

    if sub == "disable":
        if not rest:
            await event.reply("用法：/plugin disable <name>")
            return
        try:
            await plugin_manager.disable_plugin_package(rest[0])
            await event.reply(f"✅ 已禁用 {rest[0]}")
        except Exception as exc:
            await event.reply(f"❌ 禁用失败：{exc}")
        return

    if sub == "reload":
        if not rest:
            await event.reply("用法：/plugin reload <name>")
            return
        name = rest[0]
        package = plugin_manager.get_external_package(name)
        module_name = package.module_name if package else f"neobot.plugins.{name}"
        if package is None and module_name not in plugin_manager.loaded_plugins:
            await event.reply(f"未找到插件：{name}")
            return
        ok = await plugin_manager.reload_plugin_async(module_name)
        if ok:
            await event.reply(f"✅ 已重载 {name}")
        else:
            await event.reply(f"❌ 重载失败：{name}")
        return

    if sub == "trust":
        if len(rest) < 2:
            await event.reply("用法：/plugin trust <name> <low|high|default>")
            return
        name, level = rest[0], rest[1].lower()
        if level not in ("low", "high", "default"):
            await event.reply("信任级别只能是 low、high 或 default（清除覆盖）")
            return
        try:
            await plugin_manager.set_plugin_trust(name, None if level == "default" else level)
            await event.reply(
                f"✅ 已将 {name} 的信任级别设置为 {level}"
                + ("（已热重载生效）" if level else "")
            )
        except Exception as exc:
            await event.reply(f"❌ 设置信任级别失败：{exc}")
        return

    await event.reply(
        f"未知子命令：{sub}（可用：list/info/install/update/uninstall/enable/disable/reload/trust/sync）"
    )
