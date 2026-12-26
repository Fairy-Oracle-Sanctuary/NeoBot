"""
插件 API 兼容性与清单校验（框架升级 / CI / 离线排查共用）。

覆盖两类插件来源：

- 内置插件（``src/neobot/plugins/``）：静态解析 ``plugin_manifest = define_plugin(...)``
  或 ``__plugin_meta__``，校验清单字段与 ``api_version``，并扫描契约边界；
- 外部独立插件包（``plugins/<name>/manifest.json``）：复用 :mod:`plugin_package`
  的清单解析规则，另外校验接口版本、依赖可用性、Python 依赖与整包契约边界。

校验只做静态分析与清单解析，不导入/执行插件代码，可在 CI 与离线环境安全运行。
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from ...plugin_api._checker import scan_module_file, scan_plugin_directory
from ...plugin_api.manifest import API_VERSION
from .plugin_package import (
    MANIFEST_FILENAME,
    PluginDependencyError,
    PluginPackage,
    check_python_dependencies,
    scan_packages,
)

_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$")
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")

_IGNORED_DIR_NAMES = {
    "__pycache__",
    ".git",
    ".hg",
    ".svn",
    ".idea",
    ".vscode",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
}


@dataclass(frozen=True)
class CompatIssue:
    """一条兼容性/清单校验问题。"""

    plugin: str
    code: str
    message: str
    path: str = ""
    severity: str = "error"  # error | warning

    def to_dict(self) -> Dict[str, str]:
        return {
            "plugin": self.plugin,
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "path": self.path,
        }


@dataclass
class CompatReport:
    """聚合校验结果。"""

    checked: int = 0
    issues: List[CompatIssue] = field(default_factory=list)

    @property
    def errors(self) -> List[CompatIssue]:
        return [issue for issue in self.issues if issue.severity == "error"]

    @property
    def warnings(self) -> List[CompatIssue]:
        return [issue for issue in self.issues if issue.severity == "warning"]

    @property
    def ok(self) -> bool:
        return not self.errors

    def add(
        self,
        plugin: str,
        code: str,
        message: str,
        *,
        path: str = "",
        severity: str = "error",
    ) -> None:
        self.issues.append(
            CompatIssue(
                plugin=plugin,
                code=code,
                message=message,
                path=path,
                severity=severity,
            )
        )

    def extend(self, other: "CompatReport") -> None:
        self.checked += other.checked
        self.issues.extend(other.issues)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "checked": self.checked,
            "errors": [issue.to_dict() for issue in self.errors],
            "warnings": [issue.to_dict() for issue in self.warnings],
        }


def default_builtin_plugins_dir() -> Path:
    """返回内置插件目录（``src/neobot/plugins``）。"""
    return Path(__file__).resolve().parents[2] / "plugins"


def plugin_api_surface() -> Dict[str, Any]:
    """返回当前插件 API 契约公开面，供兼容性快照测试与报告使用。"""
    from ... import plugin_api

    return {
        "api_version": plugin_api.API_VERSION,
        "contract_version": plugin_api.__version__,
        "names": sorted(plugin_api.__all__),
    }


# ── 内置插件静态解析 ────────────────────────────────────────────


@dataclass
class _StaticManifest:
    kind: str = ""  # new | legacy | ""
    data: Dict[str, Any] = field(default_factory=dict)
    dynamic: bool = False


def _literal(node: ast.AST) -> tuple[bool, Any]:
    try:
        return True, ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return False, None


def _extract_static_manifest(tree: ast.Module) -> _StaticManifest:
    """从模块顶层赋值语句中静态提取插件清单。"""
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        target_names = {
            target.id for target in node.targets if isinstance(target, ast.Name)
        }
        if "plugin_manifest" in target_names:
            value = node.value
            if isinstance(value, ast.Call):
                func = value.func
                func_name = (
                    func.id
                    if isinstance(func, ast.Name)
                    else (func.attr if isinstance(func, ast.Attribute) else "")
                )
                if func_name != "define_plugin":
                    return _StaticManifest(kind="new", dynamic=True)
                data: Dict[str, Any] = {}
                dynamic = False
                if value.args:
                    ok, literal = _literal(value.args[0])
                    if ok and isinstance(literal, str):
                        data["name"] = literal
                    else:
                        dynamic = True
                for keyword in value.keywords:
                    if keyword.arg is None:
                        dynamic = True
                        continue
                    ok, literal = _literal(keyword.value)
                    if ok:
                        data[keyword.arg] = literal
                    else:
                        dynamic = True
                return _StaticManifest(kind="new", data=data, dynamic=dynamic)
            if isinstance(value, ast.Dict):
                ok, literal = _literal(value)
                if ok and isinstance(literal, dict):
                    return _StaticManifest(kind="legacy", data=literal)
                return _StaticManifest(kind="legacy", dynamic=True)
            return _StaticManifest(kind="new", dynamic=True)
        if "__plugin_meta__" in target_names:
            value = node.value
            if isinstance(value, ast.Dict):
                ok, literal = _literal(value)
                if ok and isinstance(literal, dict):
                    return _StaticManifest(kind="legacy", data=literal)
                return _StaticManifest(kind="legacy", dynamic=True)
            return _StaticManifest(kind="legacy", dynamic=True)
    return _StaticManifest()


def _validate_static_manifest(
    plugin_name: str,
    manifest: _StaticManifest,
    path: Path,
    report: CompatReport,
) -> None:
    rel_path = str(path)
    if manifest.dynamic:
        report.add(
            plugin_name,
            "manifest_dynamic",
            "插件清单包含非字面量参数，静态校验只能跳过字段检查",
            path=rel_path,
            severity="warning",
        )
    name = manifest.data.get("name")
    if not isinstance(name, str) or not _NAME_RE.match(name):
        report.add(
            plugin_name,
            "manifest_invalid_name",
            f"清单 name 缺失或不合法: {name!r}",
            path=rel_path,
        )
    version = manifest.data.get("version", "0.1.0")
    if not isinstance(version, str) or not _VERSION_RE.match(version):
        report.add(
            plugin_name,
            "manifest_invalid_version",
            f"清单 version 不符合 semver: {version!r}",
            path=rel_path,
        )
    api_version = manifest.data.get("api_version", API_VERSION)
    if api_version != API_VERSION:
        report.add(
            plugin_name,
            "api_version_mismatch",
            f"清单 api_version={api_version!r} 与当前框架 API_VERSION={API_VERSION!r} 不兼容",
            path=rel_path,
        )


def _iter_builtin_entries(plugins_dir: Path) -> Iterable[tuple[str, Path]]:
    for child in sorted(plugins_dir.iterdir()):
        if child.name.startswith(("_", ".")) or child.name in _IGNORED_DIR_NAMES:
            continue
        if child.is_dir():
            init_file = child / "__init__.py"
            if init_file.is_file():
                yield child.name, init_file
        elif child.is_file() and child.suffix == ".py":
            yield child.stem, child


def check_builtin_plugins(
    plugins_dir: Optional[Path] = None,
    *,
    require_manifest: bool = False,
) -> CompatReport:
    """校验内置插件目录：契约边界、清单字段与接口版本。"""
    directory = Path(plugins_dir) if plugins_dir is not None else default_builtin_plugins_dir()
    report = CompatReport()
    if not directory.is_dir():
        report.add("builtin", "plugin_dir_missing", f"内置插件目录不存在: {directory}", path=str(directory))
        return report

    for name, entry in _iter_builtin_entries(directory):
        report.checked += 1
        try:
            source = entry.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            report.add(name, "plugin_unreadable", f"读取插件源码失败: {exc}", path=str(entry))
            continue

        violations = scan_module_file(str(entry))
        if violations:
            report.add(
                name,
                "contract_violation",
                "插件禁止 import 框架内部模块: " + ", ".join(violations),
                path=str(entry),
            )

        try:
            tree = ast.parse(source)
        except SyntaxError as exc:
            report.add(name, "plugin_syntax_error", f"插件源码语法错误: {exc}", path=str(entry))
            continue

        manifest = _extract_static_manifest(tree)
        if manifest.kind:
            _validate_static_manifest(name, manifest, entry, report)
        else:
            report.add(
                name,
                "manifest_missing",
                "插件未声明 plugin_manifest（低调/工具模块可忽略）",
                path=str(entry),
                severity="error" if require_manifest else "warning",
            )
    return report


# ── 外部插件包校验 ──────────────────────────────────────────────


def _has_python_sources(directory: Path) -> bool:
    try:
        return any(child.suffix == ".py" for child in directory.iterdir() if child.is_file())
    except OSError:
        return False


def check_external_plugins(
    roots: Sequence[Path],
    *,
    available_plugins: Optional[Iterable[str]] = None,
    check_python_deps: bool = True,
    allow_missing_dirs: bool = True,
) -> CompatReport:
    """校验外部独立插件包目录中的 manifest、依赖与契约边界。"""
    report = CompatReport()
    root_paths = [Path(root) for root in roots]
    packages: Dict[str, PluginPackage] = {}

    for root in root_paths:
        if not root.is_dir():
            if not allow_missing_dirs:
                report.add("external", "plugin_dir_missing", f"外部插件目录不存在: {root}", path=str(root))
            continue
        try:
            children = sorted(root.iterdir(), key=lambda item: item.name)
        except OSError as exc:
            report.add("external", "plugin_dir_unreadable", f"无法读取插件目录: {exc}", path=str(root))
            continue
        for child in children:
            if not child.is_dir() or child.name.startswith(".") or child.name in _IGNORED_DIR_NAMES:
                continue
            if not (child / MANIFEST_FILENAME).is_file() and _has_python_sources(child):
                report.add(
                    child.name,
                    "manifest_missing",
                    f"插件目录缺少 {MANIFEST_FILENAME}",
                    path=str(child),
                )

        scanned, errors = scan_packages([root])
        for error_path, message in errors:
            report.add(
                Path(error_path).name or "external",
                "package_invalid",
                message,
                path=str(error_path),
            )
        for name, package in scanned.items():
            existing = packages.get(name)
            if existing is not None and existing.root_dir != package.root_dir:
                report.add(
                    name,
                    "name_duplicate",
                    f"插件名重复: {existing.root_dir} 与 {package.root_dir}",
                    path=str(package.root_dir),
                )
                continue
            packages[name] = package

    names = set(packages) | set(available_plugins or ())
    for name, package in sorted(packages.items()):
        report.checked += 1
        root_dir = package.root_dir
        if package.manifest.api_version != API_VERSION:
            report.add(
                name,
                "api_version_mismatch",
                f"manifest.api_version={package.manifest.api_version!r} 与当前框架 "
                f"API_VERSION={API_VERSION!r} 不兼容",
                path=str(root_dir / MANIFEST_FILENAME),
            )

        violations = scan_plugin_directory(str(root_dir))
        if violations:
            report.add(
                name,
                "contract_violation",
                "插件包内存在禁止的内部 import: " + ", ".join(violations),
                path=str(root_dir),
            )

        if available_plugins is not None and name in set(available_plugins):
            report.add(
                name,
                "name_conflict",
                "外部插件名与内置插件冲突",
                path=str(root_dir),
            )

        for dependency in package.manifest.dependencies:
            if dependency == name:
                report.add(
                    name,
                    "dependency_self",
                    "插件不能依赖自身",
                    path=str(root_dir / MANIFEST_FILENAME),
                )
            elif dependency not in names:
                report.add(
                    name,
                    "dependency_missing",
                    f"缺少依赖插件: {dependency}",
                    path=str(root_dir / MANIFEST_FILENAME),
                )

        if check_python_deps:
            try:
                check_python_dependencies(package.manifest)
            except PluginDependencyError as exc:
                report.add(
                    name,
                    "python_dependency_missing",
                    str(exc),
                    path=str(root_dir / MANIFEST_FILENAME),
                )
    return report


def check_installed_plugins(
    external_dirs: Optional[Sequence[Path]] = None,
    *,
    builtin_plugins_dir: Optional[Path] = None,
    include_builtin: bool = True,
    include_examples: bool = False,
    require_builtin_manifest: bool = False,
    check_python_deps: bool = True,
    allow_missing_dirs: bool = True,
) -> CompatReport:
    """校验所有已安装插件（内置 + 外部目录，可选示例模板）。"""
    builtin_dir = Path(builtin_plugins_dir) if builtin_plugins_dir is not None else default_builtin_plugins_dir()
    report = CompatReport()
    builtin_names: set[str] = set()

    if include_builtin:
        builtin_report = check_builtin_plugins(
            builtin_dir,
            require_manifest=require_builtin_manifest,
        )
        report.extend(builtin_report)
        if builtin_dir.is_dir():
            builtin_names = {name for name, _ in _iter_builtin_entries(builtin_dir)}

    roots: List[Path] = [Path(item) for item in (external_dirs or [])]
    if include_examples:
        examples_parent = builtin_dir.parents[2] / "examples"
        if examples_parent.is_dir():
            roots.append(examples_parent)
    if roots:
        external_report = check_external_plugins(
            roots,
            available_plugins=builtin_names if include_builtin else None,
            check_python_deps=check_python_deps,
            allow_missing_dirs=allow_missing_dirs,
        )
        report.extend(external_report)

    # 示例模板作为外部包校验时，不应与内置插件重名检查冲突；内置名集合已包含全部内置插件
    return report
