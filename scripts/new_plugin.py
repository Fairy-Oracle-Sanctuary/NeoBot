#!/usr/bin/env python3
"""从示例模板生成一个新的外部独立插件包（含 manifest.json、入口、README 与最小测试）。

示例：
  python scripts/new_plugin.py my_plugin --dest plugins
  python scripts/new_plugin.py weather --command 天气 --description "天气查询" --author alice
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from pathlib import Path
from typing import List, Optional

ROOT_DIR = Path(__file__).resolve().parents[1]
TEMPLATE_DIR = ROOT_DIR / "examples" / "plugin_template"

_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$")
_COMMAND_RE = re.compile(r"^[A-Za-z0-9_\-\u4e00-\u9fff]{1,32}$")
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")

_IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache")


def _py_literal(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _default_command(name: str) -> str:
    return name.lower().replace("_", "-")


def _render_plugin_source(
    source: str,
    *,
    name: str,
    command: str,
    description: str,
    usage: str,
    version: str,
    author: str,
) -> str:
    replacements = {
        'name="hello_world"': f"name={_py_literal(name)}",
        'description="一个示例外部插件"': f"description={_py_literal(description)}",
        'usage="/hello - 打招呼"': f"usage={_py_literal(usage)}",
        'version="1.0.0"': f"version={_py_literal(version)}",
        'author="your-name"': f"author={_py_literal(author)}",
        '@platform_command("*", "hello")': f'@platform_command("*", {_py_literal(command)})',
        'plugin_config.get("hello_world"': f"plugin_config.get({_py_literal(name)}",
        "plugins/hello_world/": f"plugins/{name}/",
    }
    rendered = source
    for old, new in replacements.items():
        rendered = rendered.replace(old, new)
    if name not in rendered:
        raise RuntimeError("模板替换失败：未找到插件清单中的占位内容，请检查 examples/plugin_template/plugin.py")
    return rendered


def _render_readme(source: str, name: str) -> str:
    return (
        source.replace("# hello_world 插件", f"# {name} 插件")
        .replace("plugins/hello_world/", f"plugins/{name}/")
        .replace("my_plugin", name)
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="从模板生成新的外部插件包")
    parser.add_argument("name", help="插件名（字母开头，1-64 位字母/数字/下划线/连字符）")
    parser.add_argument("--dest", default=str(ROOT_DIR / "plugins"), help="外部插件根目录（默认 plugins/）")
    parser.add_argument("--command", help="主指令名（默认由插件名派生）")
    parser.add_argument("--description", help="插件描述")
    parser.add_argument("--usage", help="用法说明（默认 /<command> - <name>）")
    parser.add_argument("--author", default="your-name", help="作者")
    parser.add_argument("--version", default="0.1.0", help="semver 版本号")
    parser.add_argument("--license", default="MIT", help="许可证")
    parser.add_argument("--trust", choices=["low", "high"], default="low", help="声明的信任级别")
    parser.add_argument(
        "--isolation",
        choices=["process", "inprocess", ""],
        default="process",
        help="隔离模式（默认 process；inprocess 为进程内能力守卫）",
    )
    return parser


def create_plugin(args: argparse.Namespace) -> Path:
    name = args.name
    if not _NAME_RE.match(name):
        raise ValueError(
            f"插件名不合法: {name!r}（需为 1-64 位字母/数字/下划线/连字符，字母开头）"
        )
    command = args.command or _default_command(name)
    if not _COMMAND_RE.match(command):
        raise ValueError(f"指令名不合法: {command!r}（仅允许字母/数字/中文/下划线/连字符，1-32 位）")
    if not _VERSION_RE.match(args.version):
        raise ValueError(f"版本号不合法: {args.version!r}（需为 semver，如 0.1.0）")
    if not TEMPLATE_DIR.is_dir():
        raise FileNotFoundError(f"模板目录不存在: {TEMPLATE_DIR}")

    dest_root = Path(args.dest).expanduser()
    if not dest_root.is_absolute():
        dest_root = ROOT_DIR / dest_root
    target = dest_root / name
    if target.exists():
        raise FileExistsError(f"目标已存在，拒绝覆盖: {target}")

    description = args.description or f"{name} 插件"
    usage = args.usage or f"/{command} - {name}"

    dest_root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(TEMPLATE_DIR, target, ignore=_IGNORE)

    manifest_path = target / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.update(
        {
            "name": name,
            "version": args.version,
            "description": description,
            "usage": usage,
            "author": args.author,
            "license": args.license,
            "trust": args.trust,
            "isolation": args.isolation,
        }
    )
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    plugin_path = target / "plugin.py"
    plugin_source = plugin_path.read_text(encoding="utf-8")
    plugin_path.write_text(
        _render_plugin_source(
            plugin_source,
            name=name,
            command=command,
            description=description,
            usage=usage,
            version=args.version,
            author=args.author,
        ),
        encoding="utf-8",
    )

    readme_path = target / "README.md"
    if readme_path.is_file():
        readme_path.write_text(
            _render_readme(readme_path.read_text(encoding="utf-8"), name),
            encoding="utf-8",
        )
    return target


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        target = create_plugin(args)
    except (ValueError, FileExistsError, FileNotFoundError, RuntimeError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    print(f"已生成插件 {args.name} -> {target}")
    print("下一步：")
    print(f"  1. 运行测试: python -m pytest -q {target / 'tests'}")
    print(f"  2. 校验清单: python scripts/validate_plugins.py --dir {target.parent}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
