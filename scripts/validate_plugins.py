#!/usr/bin/env python3
"""插件清单与 API 契约校验工具（CI / 本地排查）。

校验内容：
  - 内置插件：``plugin_manifest = define_plugin(...)`` 字段、``api_version``、契约边界；
  - 外部独立插件包：``manifest.json`` 合法性、接口版本、插件依赖、Python 依赖、整包契约边界；
  - 示例模板：``examples/plugin_template`` 作为外部包一并校验。

示例：
  python scripts/validate_plugins.py
  python scripts/validate_plugins.py --dir plugins --verbose
  python scripts/validate_plugins.py --json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import List, Optional

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from neobot.core.managers.plugin_compat import (  # noqa: E402
    CompatIssue,
    check_installed_plugins,
)


def _default_external_dirs() -> List[Path]:
    env_dirs = os.environ.get("NEOBOT_PLUGIN_DIRS", "").strip()
    if env_dirs:
        items = [item.strip() for item in env_dirs.split(",") if item.strip()]
    else:
        items = ["plugins"]
    result: List[Path] = []
    for item in items:
        path = Path(item).expanduser()
        if not path.is_absolute():
            path = ROOT_DIR / path
        result.append(path)
    return result


def _format_issue(issue: CompatIssue) -> str:
    location = f" ({issue.path})" if issue.path else ""
    return f"[{issue.severity.upper()}] {issue.plugin}: {issue.code} - {issue.message}{location}"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="校验 NeoBot 内置与外部插件的 manifest 与 API 契约")
    parser.add_argument(
        "--dir",
        action="append",
        dest="dirs",
        help="外部插件根目录（可多次指定；默认读取 NEOBOT_PLUGIN_DIRS 或 plugins/）",
    )
    parser.add_argument("--builtin-dir", help="覆盖内置插件目录")
    parser.add_argument("--no-builtin", action="store_true", help="跳过内置插件校验")
    parser.add_argument("--no-examples", action="store_true", help="跳过 examples 示例模板校验")
    parser.add_argument("--no-python-deps", action="store_true", help="跳过 Python 依赖检查")
    parser.add_argument(
        "--require-builtin-manifest",
        action="store_true",
        help="要求所有内置插件都声明 plugin_manifest（默认仅对缺失清单告警）",
    )
    parser.add_argument("--json", action="store_true", help="以 JSON 输出报告")
    parser.add_argument("-v", "--verbose", action="store_true", help="同时输出告警")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    external_dirs = (
        [Path(item).expanduser().resolve() for item in args.dirs]
        if args.dirs
        else _default_external_dirs()
    )
    builtin_dir = Path(args.builtin_dir).expanduser().resolve() if args.builtin_dir else None

    report = check_installed_plugins(
        external_dirs,
        builtin_plugins_dir=builtin_dir,
        include_builtin=not args.no_builtin,
        include_examples=not args.no_examples,
        require_builtin_manifest=args.require_builtin_manifest,
        check_python_deps=not args.no_python_deps,
    )

    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        return 0 if report.ok else 1

    for issue in report.errors:
        print(_format_issue(issue))
    if args.verbose:
        for issue in report.warnings:
            print(_format_issue(issue))

    status = "OK" if report.ok else "FAILED"
    print(
        f"[{status}] 已校验 {report.checked} 个插件；"
        f"错误 {len(report.errors)}，告警 {len(report.warnings)}"
    )
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
