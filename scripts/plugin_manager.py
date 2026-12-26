#!/usr/bin/env python3
"""外部插件包离线管理工具。

用于在服务器上（或 CI 中）安装/更新/卸载/启用/禁用独立插件包：
  plugins/<name>/manifest.json + 入口文件

运行中的机器人会通过 watchdog 监听外部插件目录（文件变化自动重新加载），
也可以通过机器人管理指令 /plugin ... 直接热插拔。

示例：
  python scripts/plugin_manager.py list
  python scripts/plugin_manager.py install ./dist/hello_plugin
  python scripts/plugin_manager.py install ./hello.zip --index index.json
  python scripts/plugin_manager.py update hello ./hello_v2
  python scripts/plugin_manager.py disable hello
  python scripts/plugin_manager.py uninstall hello
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from neobot.core.managers.plugin_package import (  # noqa: E402
    PluginPackage,
    PluginPackageConflictError,
    PluginPackageError,
    PluginStateStore,
    check_python_dependencies,
    compute_package_digests,
    load_package,
    scan_packages,
    stage_package_source,
    verify_package_digests,
)


def _default_state_file() -> Path:
    return SRC_DIR / "neobot" / "core" / "data" / "plugins_state.json"


def _load_config_dirs() -> List[str]:
    try:
        import tomllib

        config_path = Path(os.environ.get("NEOBOT_CONFIG_FILE", "config.toml"))
        raw = tomllib.loads(config_path.read_text(encoding="utf-8"))
        section = raw.get("plugins") or {}
        dirs = section.get("dirs") or ["plugins"]
        if isinstance(dirs, list):
            return [str(item) for item in dirs if str(item).strip()]
    except Exception:
        pass
    env_dirs = os.environ.get("NEOBOT_PLUGIN_DIRS", "").strip()
    if env_dirs:
        return [item.strip() for item in env_dirs.split(",") if item.strip()]
    return ["plugins"]


def _resolve_dirs(override: Optional[List[str]]) -> List[Path]:
    raw = override if override else _load_config_dirs()
    result: List[Path] = []
    for item in raw:
        path = Path(item).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        path = path.resolve()
        if path not in result:
            result.append(path)
    return result


def _resolve_state_file(override: Optional[str]) -> Path:
    if override:
        path = Path(override).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        return path
    try:
        import tomllib

        config_path = Path(os.environ.get("NEOBOT_CONFIG_FILE", "config.toml"))
        raw = tomllib.loads(config_path.read_text(encoding="utf-8"))
        configured = str((raw.get("plugins") or {}).get("state_file") or "").strip()
        if configured:
            path = Path(configured).expanduser()
            if not path.is_absolute():
                path = Path.cwd() / path
            return path
    except Exception:
        pass
    return _default_state_file()


def _builtin_plugin_names() -> set[str]:
    plugin_dir = SRC_DIR / "neobot" / "plugins"
    names: set[str] = set()
    if plugin_dir.is_dir():
        for child in plugin_dir.iterdir():
            if child.name.startswith(("_", ".")):
                continue
            if child.is_file() and child.suffix == ".py":
                names.add(child.stem)
            elif child.is_dir() and (child / "__init__.py").is_file():
                names.add(child.name)
    return names


def _load_index(path: str) -> Dict[str, str]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise PluginPackageError("索引文件必须是 {path: sha256} JSON 对象")
    return {str(k): str(v) for k, v in data.items()}


def _check_plugin_dependencies(
    package: PluginPackage, packages: Dict[str, PluginPackage], roots: List[Path]
) -> None:
    available = set(_builtin_plugin_names()) | set(packages) | {p.name for p in packages.values()}
    missing = [dep for dep in package.manifest.dependencies if dep != package.name and dep not in available]
    if missing:
        raise PluginPackageError(f"缺少依赖插件: {', '.join(missing)}")


def _print_packages(roots: List[Path], state: PluginStateStore) -> None:
    packages, errors = scan_packages(roots)
    for path, message in errors:
        print(f"[错误] {path}: {message}", file=sys.stderr)
    if not packages:
        print("没有已安装的外部插件。目录：" + ", ".join(str(p) for p in roots))
        return
    dual_disabled = state.disabled()
    for name in sorted(packages):
        package = packages[name]
        status = "禁用" if name in dual_disabled else "启用"
        iso = package.manifest.isolation or "default"
        print(
            f"{package.name:<24} v{package.manifest.version:<10} [{status}] "
            f"trust={package.manifest.trust} isolation={iso} "
            f"{package.manifest.entry}  {package.root_dir}"
        )


def cmd_list(args) -> int:
    roots = _resolve_dirs(args.dir)
    _print_packages(roots, PluginStateStore(_resolve_state_file(args.state_file)))
    return 0


def cmd_info(args) -> int:
    roots = _resolve_dirs(args.dir)
    packages, _ = scan_packages(roots)
    package = packages.get(args.name)
    if package is None:
        print(f"未安装外部插件: {args.name}", file=sys.stderr)
        return 1
    state = PluginStateStore(_resolve_state_file(args.state_file))
    disabled = state.is_disabled(args.name)
    effective_trust = state.trust_override(args.name) or package.manifest.trust
    info = {
        "name": package.name,
        "version": package.manifest.version,
        "author": package.manifest.author,
        "license": package.manifest.license,
        "api_version": package.manifest.api_version,
        "entry": package.manifest.entry,
        "dependencies": package.manifest.dependencies,
        "python_dependencies": package.manifest.python_dependencies,
        "trust_requested": package.manifest.trust,
        "trust_override": state.trust_override(args.name),
        "trust_effective": effective_trust,
        "permissions": package.manifest.permissions,
        "capabilities": package.manifest.permissions if effective_trust == "high" else [],
        "isolation": package.manifest.isolation or "inprocess",
        "limits": package.manifest.limits,
        "disabled": disabled,
        "root_dir": str(package.root_dir),
    }
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def cmd_install(args) -> int:
    roots = _resolve_dirs(args.dir)
    root = roots[0]
    root.mkdir(parents=True, exist_ok=True)
    digests = _load_index(args.index) if args.index else None
    staging: Optional[Path] = stage_package_source(Path(args.source), root)
    try:
        package = load_package(staging)
        if digests:
            verify_package_digests(staging, digests, package.name)
        check_python_dependencies(package.manifest)
        if package.name in _builtin_plugin_names():
            raise PluginPackageConflictError(f"插件名与内置插件冲突: {package.name}")
        scanned, _ = scan_packages(roots)
        _check_plugin_dependencies(package, scanned, roots)
        target = root / package.name
        if target.exists() or package.name in scanned:
            raise PluginPackageConflictError(f"外部插件 {package.name} 已安装，请使用 update")
        staging.replace(target)
        staging = None
        PluginStateStore(_resolve_state_file(args.state_file)).clear_disabled(package.name)
        print(f"已安装 {package.name} v{package.manifest.version} -> {target}")
        print("运行中的机器人会自动检测并加载该插件；离线环境下重启后生效。")
        return 0
    finally:
        if staging is not None and staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def cmd_update(args) -> int:
    roots = _resolve_dirs(args.dir)
    packages, _ = scan_packages(roots)
    old = packages.get(args.name)
    if old is None:
        print(f"未安装外部插件: {args.name}", file=sys.stderr)
        return 1
    root = old.root_dir.parent
    digests = _load_index(args.index) if args.index else None
    staging: Optional[Path] = stage_package_source(Path(args.source), root)
    backup: Optional[Path] = None
    try:
        package = load_package(staging)
        if package.name != old.name:
            raise PluginPackageError(
                f"更新包插件名 {package.name!r} 与已安装插件 {old.name!r} 不一致"
            )
        if digests:
            verify_package_digests(staging, digests, package.name)
        check_python_dependencies(package.manifest)
        backup = root / f".backup-{old.name}-{time.time_ns()}"
        old.root_dir.replace(backup)
        try:
            staging.replace(old.root_dir)
            staging = None
        except Exception:
            backup.replace(old.root_dir)
            backup = None
            raise
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
            backup = None
        print(f"已更新 {old.name} -> v{package.manifest.version}")
        print("运行中的机器人会自动检测文件变化并重载；离线环境重启后生效。")
        return 0
    finally:
        if staging is not None and staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        if backup is not None and backup.exists():
            if not old.root_dir.exists():
                backup.replace(old.root_dir)
            else:
                pass


def cmd_uninstall(args) -> int:
    roots = _resolve_dirs(args.dir)
    packages, _ = scan_packages(roots)
    package = packages.get(args.name)
    if package is None:
        print(f"未安装外部插件: {args.name}", file=sys.stderr)
        return 1
    trash = package.root_dir.parent / f".trash-{package.name}-{time.time_ns()}"
    package.root_dir.replace(trash)
    shutil.rmtree(trash, ignore_errors=True)
    PluginStateStore(_resolve_state_file(args.state_file)).remove(package.name)
    print(f"已卸载 {package.name}")
    print("运行中的机器人会自动检测到插件目录移除并卸载运行时。")
    return 0


def cmd_enable(args) -> int:
    roots = _resolve_dirs(args.dir)
    packages, _ = scan_packages(roots)
    if args.name not in packages:
        print(f"未安装外部插件: {args.name}", file=sys.stderr)
        return 1
    state = PluginStateStore(_resolve_state_file(args.state_file))
    state.set_disabled(args.name, False)
    print(f"已启用 {args.name}（运行中请执行 /plugin enable {args.name} 或 /plugin sync 使其生效）")
    return 0


def cmd_disable(args) -> int:
    roots = _resolve_dirs(args.dir)
    packages, _ = scan_packages(roots)
    if args.name not in packages:
        print(f"未安装外部插件: {args.name}", file=sys.stderr)
        return 1
    PluginStateStore(_resolve_state_file(args.state_file)).set_disabled(args.name, True)
    print(f"已禁用 {args.name}（运行中请执行 /plugin disable {args.name} 使其生效）")
    return 0


def cmd_trust(args) -> int:
    roots = _resolve_dirs(args.dir)
    packages, _ = scan_packages(roots)
    if args.name not in packages:
        print(f"未安装外部插件: {args.name}", file=sys.stderr)
        return 1
    level = args.level.lower()
    if level == "default":
        level = None
    state = PluginStateStore(_resolve_state_file(args.state_file))
    state.set_trust(args.name, level)
    effective = level or packages[args.name].manifest.trust
    print(f"已设置 {args.name} 信任级别覆盖为 {args.level}（生效信任={effective}）")
    print("运行中请执行 /plugin trust 或 /plugin reload 使其生效。")
    return 0


def cmd_verify(args) -> int:
    roots = _resolve_dirs(args.dir)
    packages, _ = scan_packages(roots)
    package = packages.get(args.name)
    if package is None:
        print(f"未安装外部插件: {args.name}", file=sys.stderr)
        return 1
    digests = _load_index(args.index)
    verify_package_digests(package.root_dir, digests, package.name)
    print(f"{package.name} 校验通过")
    if args.print_digests:
        print(json.dumps(compute_package_digests(package.root_dir, f"{package.name}/"), indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="NeoBot 外部插件包管理工具")
    parser.add_argument("--dir", action="append", help="覆盖外部插件目录（可多次指定）")
    parser.add_argument("--state-file", help="覆盖插件状态文件路径")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="列出已安装外部插件").set_defaults(func=cmd_list)

    p_info = sub.add_parser("info", help="查看插件信息")
    p_info.add_argument("name")
    p_info.set_defaults(func=cmd_info)

    p_install = sub.add_parser("install", help="安装目录或 zip 插件包")
    p_install.add_argument("source")
    p_install.add_argument("--index", help="SHA256 索引 JSON 文件")
    p_install.set_defaults(func=cmd_install)

    p_update = sub.add_parser("update", help="更新已安装插件")
    p_update.add_argument("name")
    p_update.add_argument("source")
    p_update.add_argument("--index", help="SHA256 索引 JSON 文件")
    p_update.set_defaults(func=cmd_update)

    p_uninstall = sub.add_parser("uninstall", help="卸载插件")
    p_uninstall.add_argument("name")
    p_uninstall.set_defaults(func=cmd_uninstall)

    p_enable = sub.add_parser("enable", help="启用插件")
    p_enable.add_argument("name")
    p_enable.set_defaults(func=cmd_enable)

    p_disable = sub.add_parser("disable", help="禁用插件")
    p_disable.add_argument("name")
    p_disable.set_defaults(func=cmd_disable)

    p_trust = sub.add_parser("trust", help="设置/清除插件信任级别覆盖")
    p_trust.add_argument("name")
    p_trust.add_argument("level", choices=["low", "high", "default"])
    p_trust.set_defaults(func=cmd_trust)

    p_verify = sub.add_parser("verify", help="按索引校验插件包完整性")
    p_verify.add_argument("name")
    p_verify.add_argument("--index", required=True, help="SHA256 索引 JSON 文件")
    p_verify.add_argument("--print-digests", action="store_true", help="输出当前文件摘要")
    p_verify.set_defaults(func=cmd_verify)
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except PluginPackageError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
