"""
外部插件包（独立目录 + ``manifest.json``）的读取、校验、打包与状态持久化。

插件包目录约定::

    plugins/
      my_plugin/
        manifest.json      # 必填，见 ExternalPluginManifest
        plugin.py          # manifest.entry 指定的入口（默认 __init__.py 也可）
        ...

框架只负责发现、校验和加载；插件代码本身与框架同进程运行，
因此所有外部插件都强制通过 ``plugin_api`` 契约边界检查。
"""
from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import re
import shutil
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set, Tuple

from ..isolation.policy import (
    TRUST_LOW,
    IsolationLimits,
    normalize_permissions,
    validate_isolation,
    validate_trust,
)
from ..utils.logger import ModuleLogger

logger = ModuleLogger("PluginPackage")

MANIFEST_FILENAME = "manifest.json"
MAX_MANIFEST_BYTES = 64 * 1024
MAX_PACKAGE_FILES = 2000
MAX_PACKAGE_BYTES = 100 * 1024 * 1024

_IGNORED_DIRS = {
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
_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$")
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class PluginPackageError(Exception):
    """插件包处理失败基类。"""


class PluginManifestError(PluginPackageError):
    """manifest.json 缺失或不合法。"""


class PluginDigestError(PluginPackageError):
    """文件完整性校验失败。"""


class PluginDependencyError(PluginPackageError):
    """插件依赖（插件或 Python 依赖）不满足。"""


class PluginPackageConflictError(PluginPackageError):
    """插件名冲突或重复安装。"""


def _validate_entry(entry: Any) -> str:
    if not isinstance(entry, str) or not entry.strip():
        raise PluginManifestError("manifest.entry 不能为空")
    entry = entry.strip()
    if "\\" in entry or "\x00" in entry:
        raise PluginManifestError(f"manifest.entry 路径不合法: {entry!r}")
    posix = PurePosixPath(entry)
    if posix.is_absolute() or any(part in ("", ".", "..") for part in posix.parts):
        raise PluginManifestError(f"manifest.entry 必须是包内相对路径: {entry!r}")
    if posix.suffix != ".py":
        raise PluginManifestError(f"manifest.entry 必须是 .py 文件: {entry!r}")
    return posix.as_posix()


def _string_list(raw: Any, field_name: str, *, validate_names: bool = False) -> List[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise PluginManifestError(f"manifest.{field_name} 必须是字符串数组")
    result: List[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise PluginManifestError(f"manifest.{field_name} 含非法条目: {item!r}")
        value = item.strip()
        if validate_names and not _NAME_RE.match(value):
            raise PluginManifestError(f"manifest.{field_name} 插件名不合法: {value!r}")
        result.append(value)
    return result


@dataclass
class ExternalPluginManifest:
    """外部插件包 manifest.json 的强类型表示。"""

    name: str
    entry: str
    version: str = "0.1.0"
    api_version: str = "1"
    description: str = ""
    usage: str = ""
    author: str = ""
    license: str = ""
    dependencies: List[str] = field(default_factory=list)
    python_dependencies: List[str] = field(default_factory=list)
    #: 插件申请的信任级别（low/high）；低信任插件默认降权运行
    trust: str = TRUST_LOW
    #: 插件申请的能力清单（需高信任度生效）
    permissions: List[str] = field(default_factory=list)
    #: 插件期望的隔离模式（inprocess/process），留空跟随全局配置
    isolation: str = ""
    #: 进程隔离资源限制（可选，覆盖全局默认）
    limits: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: Any) -> "ExternalPluginManifest":
        from ...plugin_api.manifest import API_VERSION

        if not isinstance(raw, dict):
            raise PluginManifestError("manifest.json 顶层必须是对象")
        name = raw.get("name")
        if not isinstance(name, str) or not _NAME_RE.match(name):
            raise PluginManifestError(
                f"manifest.name 不合法: {name!r} (需为 1-64 位字母/数字/下划线/连字符,以字母开头)"
            )
        version = raw.get("version", "0.1.0")
        if not isinstance(version, str) or not _VERSION_RE.match(version):
            raise PluginManifestError(f"manifest.version 不合法: {version!r} (需为 semver)")
        api_version = raw.get("api_version", API_VERSION)
        if api_version != API_VERSION:
            raise PluginManifestError(
                f"不支持的插件 API 契约版本: {api_version!r} (当前框架支持 {API_VERSION!r})"
            )
        entry = _validate_entry(raw.get("entry"))
        for key in ("description", "usage", "author", "license"):
            value = raw.get(key, "")
            if value is None:
                value = ""
            if not isinstance(value, str):
                raise PluginManifestError(f"manifest.{key} 必须是字符串")
        try:
            trust = validate_trust(raw.get("trust", TRUST_LOW), field_name="manifest.trust")
        except ValueError as exc:
            raise PluginManifestError(str(exc)) from exc
        try:
            permissions = normalize_permissions(
                raw.get("permissions"), field_name="manifest.permissions"
            )
        except ValueError as exc:
            raise PluginManifestError(str(exc)) from exc
        raw_isolation = raw.get("isolation", "")
        if raw_isolation in (None, ""):
            isolation = ""
        else:
            try:
                isolation = validate_isolation(raw_isolation, field_name="manifest.isolation")
            except ValueError as exc:
                raise PluginManifestError(str(exc)) from exc
        raw_limits = raw.get("limits", {})
        if raw_limits is None:
            raw_limits = {}
        if not isinstance(raw_limits, dict):
            raise PluginManifestError("manifest.limits 必须是对象")
        limits = IsolationLimits.from_dict(raw_limits).to_dict()
        return cls(
            name=name,
            entry=entry,
            version=version,
            api_version=api_version,
            description=str(raw.get("description") or ""),
            usage=str(raw.get("usage") or ""),
            author=str(raw.get("author") or ""),
            license=str(raw.get("license") or ""),
            dependencies=_string_list(
                raw.get("dependencies"), "dependencies", validate_names=True
            ),
            python_dependencies=_string_list(
                raw.get("python_dependencies"), "python_dependencies"
            ),
            trust=trust,
            permissions=permissions,
            isolation=isolation,
            limits=limits,
        )

    def to_stored_dict(self) -> Dict[str, Any]:
        """转为 CommandManager/help 使用的元信息字典。"""
        return {
            "name": self.name,
            "description": self.description,
            "usage": self.usage,
            "version": self.version,
            "author": self.author,
            "api_version": self.api_version,
            "license": self.license,
            "entry": self.entry,
            "dependencies": list(self.dependencies),
            "permissions": list(self.permissions),
            "trust": self.trust,
            "isolation": self.isolation or "inprocess",
        }


@dataclass
class PluginPackage:
    """一个已发现的外部插件包。"""

    name: str
    root_dir: Path
    manifest: ExternalPluginManifest
    entry_path: Path

    @property
    def module_name(self) -> str:
        return f"neobot.plugins.{self.name}"

    def stored_manifest(self) -> Dict[str, Any]:
        return self.manifest.to_stored_dict()


def read_manifest(package_dir: Path) -> ExternalPluginManifest:
    """读取并校验 ``<package_dir>/manifest.json``。"""
    package_dir = Path(package_dir)
    manifest_file = package_dir / MANIFEST_FILENAME
    if not manifest_file.is_file():
        raise PluginManifestError(f"缺少 {MANIFEST_FILENAME}: {package_dir}")
    try:
        size = manifest_file.stat().st_size
    except OSError as exc:
        raise PluginManifestError(f"读取 {MANIFEST_FILENAME} 失败: {exc}") from exc
    if size > MAX_MANIFEST_BYTES:
        raise PluginManifestError(
            f"{MANIFEST_FILENAME} 过大 ({size} bytes > {MAX_MANIFEST_BYTES})"
        )
    try:
        raw = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PluginManifestError(f"{MANIFEST_FILENAME} 解析失败: {exc}") from exc
    return ExternalPluginManifest.from_dict(raw)


def resolve_entry(package_dir: Path, manifest: ExternalPluginManifest) -> Path:
    """解析入口文件并确保它位于插件包目录内。"""
    root = Path(package_dir).resolve()
    entry = Path(package_dir) / Path(*PurePosixPath(manifest.entry).parts)
    if entry.is_symlink():
        raise PluginManifestError(f"manifest.entry 不能是符号链接: {manifest.entry}")
    try:
        resolved = entry.resolve(strict=True)
    except OSError as exc:
        raise PluginManifestError(f"入口文件不存在: {manifest.entry}") from exc
    if not resolved.is_file():
        raise PluginManifestError(f"入口文件不是普通文件: {manifest.entry}")
    try:
        if os.path.commonpath([str(resolved), str(root)]) != str(root):
            raise PluginManifestError(f"入口文件越出插件包目录: {manifest.entry}")
    except ValueError as exc:
        raise PluginManifestError(f"入口文件路径非法: {manifest.entry}") from exc
    return entry


def load_package(package_dir: Path) -> PluginPackage:
    """读取清单并解析入口，返回 :class:`PluginPackage`。"""
    package_dir = Path(package_dir)
    manifest = read_manifest(package_dir)
    entry_path = resolve_entry(package_dir, manifest)
    return PluginPackage(
        name=manifest.name,
        root_dir=package_dir,
        manifest=manifest,
        entry_path=entry_path,
    )


def scan_packages(
    roots: Iterable[Path],
) -> Tuple[Dict[str, PluginPackage], List[Tuple[Path, str]]]:
    """扫描外部插件根目录下的独立插件包。

    Returns:
        (按插件名索引的包字典, [(出错目录, 错误信息), ...])
    """
    packages: Dict[str, PluginPackage] = {}
    errors: List[Tuple[Path, str]] = []
    seen_roots: Set[Path] = set()
    for root in roots:
        root_path = Path(root)
        try:
            root_key = root_path.resolve()
        except OSError:
            root_key = root_path
        if root_key in seen_roots:
            continue
        seen_roots.add(root_key)
        if not root_path.is_dir():
            continue
        try:
            children = sorted(root_path.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            errors.append((root_path, f"无法读取插件目录: {exc}"))
            continue
        for child in children:
            if not child.is_dir() or child.name.startswith("."):
                continue
            if child.name in _IGNORED_DIRS:
                continue
            if not (child / MANIFEST_FILENAME).is_file():
                continue
            try:
                package = load_package(child)
            except PluginPackageError as exc:
                errors.append((child, str(exc)))
                continue
            if package.name in packages:
                errors.append(
                    (
                        child,
                        f"插件名重复: {package.name!r} 已由 {packages[package.name].root_dir} 提供",
                    )
                )
                continue
            packages[package.name] = package
    return packages, errors


def check_python_dependencies(manifest: ExternalPluginManifest) -> None:
    """检查 manifest.python_dependencies 中的 Python 发行包是否已安装。"""
    missing: List[str] = []
    for requirement in manifest.python_dependencies:
        distribution = re.split(r"[<>=!~;\[\s]", requirement, maxsplit=1)[0].strip()
        if not distribution:
            continue
        try:
            importlib.metadata.version(distribution)
        except importlib.metadata.PackageNotFoundError:
            missing.append(requirement)
        except Exception:
            missing.append(requirement)
    if missing:
        raise PluginDependencyError(
            f"插件 {manifest.name} 缺少 Python 依赖: {', '.join(missing)}"
        )


# ── 文件完整性校验 ────────────────────────────────────────────────


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as file_obj:
        for chunk in iter(lambda: file_obj.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalize_rel_path(value: str) -> str:
    path = str(value).replace("\\", "/").strip()
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")


def compute_package_digests(package_dir: Path, prefix: str = "") -> Dict[str, str]:
    """计算插件包内所有文件的 SHA256（key 为相对路径，可带前缀）。"""
    package_dir = Path(package_dir)
    digests: Dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(package_dir):
        dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_DIRS)
        for filename in sorted(filenames):
            full = Path(dirpath) / filename
            if full.is_symlink() or not full.is_file():
                continue
            rel = full.relative_to(package_dir).as_posix()
            digests[f"{prefix}{rel}"] = sha256_file(full)
    return digests


def verify_package_digests(
    package_dir: Path,
    digests: Mapping[str, str],
    plugin_name: str = "",
) -> None:
    """严格校验插件包内每个文件都与提供的 SHA256 清单一致。

    ``digests`` 可以是插件内相对路径映射，也可以是带 ``<plugin_name>/`` 前缀的
    Registry 索引片段；提供时必须与包内文件集合完全一致。
    """
    package_dir = Path(package_dir)
    normalized: Dict[str, str] = {}
    for key, value in digests.items():
        rel = _normalize_rel_path(key)
        expected = str(value).strip().lower()
        if not _SHA256_RE.match(expected):
            raise PluginDigestError(f"非法 SHA256 值: {key}={value!r}")
        normalized[rel] = expected

    prefix = f"{plugin_name}/" if plugin_name else ""
    if prefix and any(key.startswith(prefix) for key in normalized):
        expected_map = {
            key[len(prefix):]: value
            for key, value in normalized.items()
            if key.startswith(prefix)
        }
    else:
        expected_map = normalized

    if not expected_map:
        raise PluginDigestError("未提供任何可用于校验的文件摘要")

    actual: Dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(package_dir):
        dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_DIRS)
        for filename in sorted(filenames):
            full = Path(dirpath) / filename
            if full.is_symlink() or not full.is_file():
                raise PluginDigestError(f"插件包不允许符号链接文件: {full}")
            rel = full.relative_to(package_dir).as_posix()
            actual[rel] = sha256_file(full)

    missing_digest = sorted(set(actual) - set(expected_map))
    if missing_digest:
        raise PluginDigestError(f"以下文件缺少 SHA256 校验项: {', '.join(missing_digest)}")
    missing_file = sorted(set(expected_map) - set(actual))
    if missing_file:
        raise PluginDigestError(f"校验清单中的文件不存在: {', '.join(missing_file)}")
    for rel, expected_digest in expected_map.items():
        if actual[rel] != expected_digest:
            raise PluginDigestError(f"文件校验失败（内容被篡改或版本不符）: {rel}")


# ── 安全解包/复制到 staging ────────────────────────────────────────


def _copy_directory_safe(source: Path, destination: Path) -> None:
    file_count = 0
    total_bytes = 0
    for dirpath, dirnames, filenames in os.walk(source, followlinks=False):
        current = Path(dirpath)
        kept_dirs = []
        for dirname in sorted(dirnames):
            candidate = current / dirname
            if candidate.is_symlink():
                raise PluginPackageError(f"插件目录不允许符号链接: {candidate}")
            if dirname in _IGNORED_DIRS:
                continue
            kept_dirs.append(dirname)
        dirnames[:] = kept_dirs
        rel_dir = current.relative_to(source)
        for filename in sorted(filenames):
            full = current / filename
            if full.is_symlink():
                raise PluginPackageError(f"插件目录不允许符号链接: {full}")
            if not full.is_file() or filename.endswith((".pyc", ".pyo")):
                continue
            file_count += 1
            if file_count > MAX_PACKAGE_FILES:
                raise PluginPackageError(f"插件包文件数超过上限 {MAX_PACKAGE_FILES}")
            try:
                total_bytes += full.stat().st_size
            except OSError as exc:
                raise PluginPackageError(f"读取文件信息失败: {full}: {exc}") from exc
            if total_bytes > MAX_PACKAGE_BYTES:
                raise PluginPackageError("插件包体积超过上限")
            target = destination / rel_dir / filename
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(full, target)


def _extract_zip_safe(zip_path: Path, destination: Path) -> None:
    try:
        archive = zipfile.ZipFile(zip_path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise PluginPackageError(f"无法打开 zip 插件包: {exc}") from exc
    with archive:
        entries: Dict[str, zipfile.ZipInfo] = {}
        for info in archive.infolist():
            if info.is_dir():
                continue
            name = info.filename.replace("\\", "/")
            if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
                raise PluginPackageError(f"zip 包含绝对路径条目: {info.filename!r}")
            parts = [part for part in name.split("/") if part not in ("", ".")]
            if not parts or any(part == ".." for part in parts):
                raise PluginPackageError(f"zip 包含路径穿越条目: {info.filename!r}")
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise PluginPackageError(f"zip 不允许包含符号链接: {info.filename!r}")
            if info.flag_bits & 0x1:
                raise PluginPackageError(f"不支持加密的 zip 条目: {info.filename!r}")
            entries["/".join(parts)] = info
        if len(entries) > MAX_PACKAGE_FILES:
            raise PluginPackageError(f"插件包文件数超过上限 {MAX_PACKAGE_FILES}")
        if not entries:
            raise PluginPackageError("zip 插件包为空")
        if MANIFEST_FILENAME in entries:
            prefix = ""
        else:
            top_levels = {name.split("/", 1)[0] for name in entries}
            if len(top_levels) != 1:
                raise PluginPackageError(
                    f"zip 根目录缺少 {MANIFEST_FILENAME}（或包含多个顶层目录）"
                )
            top = next(iter(top_levels))
            if f"{top}/{MANIFEST_FILENAME}" not in entries:
                raise PluginPackageError(f"zip 中未找到 {MANIFEST_FILENAME}")
            prefix = f"{top}/"

        total_bytes = 0
        for name, info in sorted(entries.items()):
            if prefix:
                if not name.startswith(prefix):
                    raise PluginPackageError("zip 包含顶层目录之外的文件")
                rel = name[len(prefix):]
            else:
                rel = name
            parts = [part for part in rel.split("/") if part]
            if not parts or any(part == ".." for part in parts):
                raise PluginPackageError(f"zip 条目路径非法: {name!r}")
            if any(part in _IGNORED_DIRS for part in parts):
                continue
            destination_file = destination.joinpath(*parts)
            destination_file.parent.mkdir(parents=True, exist_ok=True)
            try:
                with archive.open(info) as source_file, open(destination_file, "wb") as out_file:
                    while True:
                        chunk = source_file.read(65536)
                        if not chunk:
                            break
                        total_bytes += len(chunk)
                        if total_bytes > MAX_PACKAGE_BYTES:
                            raise PluginPackageError("zip 解压体积超过上限")
                        out_file.write(chunk)
            except PluginPackageError:
                raise
            except (OSError, zipfile.BadZipFile) as exc:
                raise PluginPackageError(f"zip 解压失败: {exc}") from exc


def stage_package_source(source: Path, root_dir: Path) -> Path:
    """将目录或 zip 插件包安全复制/解包到 ``root_dir`` 下的临时 staging 目录。"""
    source = Path(source)
    root_dir = Path(root_dir)
    root_dir.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=root_dir))
    try:
        if source.is_dir():
            _copy_directory_safe(source, staging)
        elif source.is_file() and zipfile.is_zipfile(source):
            _extract_zip_safe(source, staging)
        else:
            raise PluginPackageError(f"不支持的插件包来源（需目录或 zip）: {source}")
        if not (staging / MANIFEST_FILENAME).is_file():
            raise PluginPackageError(f"插件包缺少 {MANIFEST_FILENAME}")
        return staging
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


# ── 持久化状态（启用/禁用） ────────────────────────────────────────


class PluginStateStore:
    """记录外部插件的启用/禁用与信任级别覆盖（原子写入 JSON，0600）。"""

    def __init__(self, path: Path):
        self.path = Path(path)

    @staticmethod
    def _empty() -> Dict[str, Any]:
        return {"version": 2, "disabled": [], "trust": {}}

    def _load_data(self) -> Dict[str, Any]:
        if not self.path.is_file():
            return self._empty()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            logger.warning(f"插件状态文件损坏，按空状态处理: {self.path} ({exc})")
            return self._empty()
        if not isinstance(data, dict):
            return self._empty()
        disabled = data.get("disabled")
        disabled_list = (
            sorted({str(item) for item in disabled if isinstance(item, str) and item})
            if isinstance(disabled, list)
            else []
        )
        trust_raw = data.get("trust")
        trust: Dict[str, str] = {}
        if isinstance(trust_raw, dict):
            for name, level in trust_raw.items():
                if not isinstance(name, str) or not name:
                    continue
                if isinstance(level, str) and level in ("low", "high"):
                    trust[name] = level
        return {"version": 2, "disabled": disabled_list, "trust": trust}

    def _save_data(self, data: Dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {
                "version": 2,
                "disabled": sorted(set(data.get("disabled", []))),
                "trust": {
                    name: level
                    for name, level in sorted((data.get("trust") or {}).items())
                    if level in ("low", "high")
                },
            },
            ensure_ascii=False,
            indent=2,
        )
        fd, tmp_name = tempfile.mkstemp(
            prefix=self.path.name + ".", suffix=".tmp", dir=str(self.path.parent)
        )
        tmp_path = Path(tmp_name)
        try:
            os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as file_obj:
                file_obj.write(payload)
                file_obj.flush()
                os.fsync(file_obj.fileno())
            os.replace(tmp_path, self.path)
        except Exception:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            raise

    def disabled(self) -> Set[str]:
        return set(self._load_data()["disabled"])

    def is_disabled(self, plugin_name: str) -> bool:
        return plugin_name in self.disabled()

    def set_disabled(self, plugin_name: str, disabled: bool) -> None:
        data = self._load_data()
        current = set(data["disabled"])
        changed = (plugin_name not in current) if disabled else (plugin_name in current)
        if disabled:
            current.add(plugin_name)
        else:
            current.discard(plugin_name)
        if changed:
            data["disabled"] = sorted(current)
            self._save_data(data)

    def clear_disabled(self, plugin_name: str) -> None:
        """清除禁用标记，但保留管理员信任覆盖。"""
        data = self._load_data()
        current = set(data["disabled"])
        if plugin_name in current:
            current.discard(plugin_name)
            data["disabled"] = sorted(current)
            self._save_data(data)

    def trust_overrides(self) -> Dict[str, str]:
        return dict(self._load_data()["trust"])

    def trust_override(self, plugin_name: str) -> Optional[str]:
        return self._load_data()["trust"].get(plugin_name)

    def set_trust(self, plugin_name: str, trust: Optional[str]) -> None:
        """设置/清除管理员信任级别覆盖。``trust=None`` 清除覆盖。"""
        if trust is not None and trust not in ("low", "high"):
            raise ValueError(f"trust 必须是 'low'、'high' 或 None: {trust!r}")
        data = self._load_data()
        trust_map = dict(data.get("trust") or {})
        if trust is None:
            if plugin_name in trust_map:
                del trust_map[plugin_name]
                data["trust"] = trust_map
                self._save_data(data)
            return
        if trust_map.get(plugin_name) != trust:
            trust_map[plugin_name] = trust
            data["trust"] = trust_map
            self._save_data(data)

    def remove(self, plugin_name: str) -> None:
        data = self._load_data()
        changed = False
        current = set(data["disabled"])
        if plugin_name in current:
            current.discard(plugin_name)
            data["disabled"] = sorted(current)
            changed = True
        trust_map = dict(data.get("trust") or {})
        if plugin_name in trust_map:
            del trust_map[plugin_name]
            data["trust"] = trust_map
            changed = True
        if changed:
            self._save_data(data)
