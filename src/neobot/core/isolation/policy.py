"""
插件隔离策略（Plugin Isolation Policy）。

外部插件默认按低信任度降权运行：只能访问自身插件目录与专属数据目录的只读内容，
不能写文件、发起网络请求、执行子进程或访问 Redis/MySQL 等核心资源。
插件可在 ``manifest.json`` 中通过 ``permissions`` 申请能力、通过 ``trust`` 声明
希望以高信任度运行；最终生效的信任级别由管理员配置与状态覆盖决定。

本模块只依赖标准库，可同时被父进程、插件管理器与隔离 worker 使用。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Tuple

# ── 能力常量 ────────────────────────────────────────────────────────

CAP_NETWORK = "network"
CAP_REDIS = "redis"
CAP_DATABASE = "database"
CAP_FS_READ = "filesystem_read"
CAP_FS_WRITE = "filesystem_write"
CAP_SUBPROCESS = "subprocess"
CAP_NATIVE = "native"
CAP_PLUGIN_MANAGE = "plugin_manage"
CAP_SECRETS = "secrets"

ALL_CAPABILITIES: Tuple[str, ...] = (
    CAP_NETWORK,
    CAP_REDIS,
    CAP_DATABASE,
    CAP_FS_READ,
    CAP_FS_WRITE,
    CAP_SUBPROCESS,
    CAP_NATIVE,
    CAP_PLUGIN_MANAGE,
    CAP_SECRETS,
)

CAPABILITY_DESCRIPTIONS: Dict[str, str] = {
    CAP_NETWORK: "发起网络连接 / DNS 解析",
    CAP_REDIS: "通过插件 API 访问 Redis 客户端",
    CAP_DATABASE: "访问数据库驱动（MySQL / SQLite 等）",
    CAP_FS_READ: "读取插件目录与专属数据目录之外的文件",
    CAP_FS_WRITE: "写入插件专属数据目录之外的文件",
    CAP_SUBPROCESS: "启动子进程 / 执行外部命令",
    CAP_NATIVE: "加载原生扩展 / ctypes / cffi",
    CAP_PLUGIN_MANAGE: "调用插件管理器安装、卸载或修改其他插件",
    CAP_SECRETS: "读取全局配置中的令牌、密码等敏感字段",
}

# 低信任度插件默认能力集合：空（仅允许读自身包目录与读写专属数据目录）
LOW_TRUST_DEFAULT_CAPABILITIES: FrozenSet[str] = frozenset()

# ── 信任与隔离模式 ──────────────────────────────────────────────────

TRUST_LOW = "low"
TRUST_HIGH = "high"
TRUST_LEVELS: Tuple[str, ...] = (TRUST_LOW, TRUST_HIGH)

ISOLATION_INPROCESS = "inprocess"
ISOLATION_PROCESS = "process"
ISOLATION_MODES: Tuple[str, ...] = (ISOLATION_INPROCESS, ISOLATION_PROCESS)


class PluginIsolationError(PermissionError):
    """插件隔离策略拒绝了一次受保护操作。"""


class PluginCapabilityError(PluginIsolationError):
    """插件缺少完成该操作所需的权限能力。"""

    def __init__(self, plugin_name: str, capability: str, action: str = "") -> None:
        self.plugin_name = plugin_name
        self.capability = capability
        self.action = action
        target = f"执行 {action}" if action else "执行该操作"
        super().__init__(
            f"插件 {plugin_name!r} 缺少权限 {capability!r}，拒绝{target}。"
            f"可在 manifest.json 的 permissions 中申请并由管理员提权。"
        )


def validate_trust(value: Any, *, field_name: str = "trust") -> str:
    if value in (None, ""):
        return TRUST_LOW
    if not isinstance(value, str) or value not in TRUST_LEVELS:
        raise ValueError(
            f"{field_name} 不合法: {value!r}（可选: {', '.join(TRUST_LEVELS)}）"
        )
    return value


def validate_isolation(value: Any, *, field_name: str = "isolation") -> str:
    if value in (None, ""):
        return ISOLATION_INPROCESS
    if not isinstance(value, str) or value not in ISOLATION_MODES:
        raise ValueError(
            f"{field_name} 不合法: {value!r}（可选: {', '.join(ISOLATION_MODES)}）"
        )
    return value


def normalize_permissions(raw: Any, *, field_name: str = "permissions") -> List[str]:
    """校验并归一化能力声明（去重、保序）。"""
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"{field_name} 必须是字符串数组")
    result: List[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{field_name} 含非法条目: {item!r}")
        cap = item.strip()
        if cap == "*":
            return list(ALL_CAPABILITIES)
        if cap not in ALL_CAPABILITIES:
            raise ValueError(
                f"{field_name} 含未知权限: {cap!r}（可选: {', '.join(ALL_CAPABILITIES)}）"
            )
        if cap not in result:
            result.append(cap)
    return result


def validate_permission_names(raw: Any, *, field_name: str = "permissions") -> List[str]:
    """同 :func:`normalize_permissions`（供 manifest 校验使用）。"""
    return normalize_permissions(raw, field_name=field_name)


@dataclass(frozen=True)
class IsolationLimits:
    """进程隔离插件的资源与调用限制。"""

    timeout_seconds: float = 10.0
    start_timeout_seconds: float = 15.0
    memory_mb: int = 512
    cpu_seconds: int = 30
    open_files: int = 128

    def to_dict(self) -> Dict[str, Any]:
        return {
            "timeout_seconds": self.timeout_seconds,
            "start_timeout_seconds": self.start_timeout_seconds,
            "memory_mb": self.memory_mb,
            "cpu_seconds": self.cpu_seconds,
            "open_files": self.open_files,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "IsolationLimits":
        if not isinstance(raw, dict):
            return cls()
        def _num(key: str, default: float, *, minimum: float, maximum: float, cast=float):
            value = raw.get(key, default)
            try:
                value = cast(value)
            except (TypeError, ValueError):
                return cast(default)
            return cast(max(minimum, min(maximum, value)))

        return cls(
            timeout_seconds=_num("timeout_seconds", 10.0, minimum=0.5, maximum=300.0),
            start_timeout_seconds=_num("start_timeout_seconds", 15.0, minimum=0.5, maximum=120.0),
            memory_mb=int(_num("memory_mb", 512, minimum=64, maximum=16384, cast=int)),
            cpu_seconds=int(_num("cpu_seconds", 30, minimum=1, maximum=600, cast=int)),
            open_files=int(_num("open_files", 128, minimum=16, maximum=4096, cast=int)),
        )


def _dedupe_paths(paths: Iterable[str]) -> Tuple[str, ...]:
    result: List[str] = []
    for item in paths:
        if item and item not in result:
            result.append(item)
    return tuple(result)


@dataclass(frozen=True)
class IsolationPolicy:
    """某个外部插件生效的隔离策略。"""

    plugin_name: str
    plugin_root: str
    data_dir: str
    trust: str = TRUST_LOW
    requested_permissions: Tuple[str, ...] = ()
    capabilities: FrozenSet[str] = field(default_factory=lambda: LOW_TRUST_DEFAULT_CAPABILITIES)
    isolation: str = ISOLATION_INPROCESS
    limits: IsolationLimits = field(default_factory=IsolationLimits)
    #: 免文件系统读权限即可读取的根目录（自身包目录、数据目录、Python 运行时等）
    read_roots: Tuple[str, ...] = ()
    #: 免 filesystem_write 也可写入的根目录（仅专属数据目录）
    writable_roots: Tuple[str, ...] = ()

    def has(self, capability: str) -> bool:
        return capability in self.capabilities

    def is_low_trust(self) -> bool:
        return self.trust != TRUST_HIGH

    def to_dict(self) -> Dict[str, Any]:
        return {
            "plugin_name": self.plugin_name,
            "plugin_root": self.plugin_root,
            "data_dir": self.data_dir,
            "trust": self.trust,
            "requested_permissions": list(self.requested_permissions),
            "capabilities": sorted(self.capabilities),
            "isolation": self.isolation,
            "limits": self.limits.to_dict(),
            "read_roots": list(self.read_roots),
            "writable_roots": list(self.writable_roots),
        }


def build_policy(
    *,
    plugin_name: str,
    plugin_root: str,
    data_dir: str,
    manifest_trust: str,
    manifest_permissions: Iterable[str],
    manifest_isolation: str,
    trust_override: Optional[str] = None,
    require_trust_approval: bool = False,
    config_isolation: str = ISOLATION_INPROCESS,
    limits: Optional[IsolationLimits] = None,
    read_roots: Optional[Iterable[str]] = None,
    writable_roots: Optional[Iterable[str]] = None,
) -> IsolationPolicy:
    """根据 manifest 声明、管理员覆盖与全局配置计算最终生效策略。"""
    requested = tuple(manifest_permissions)
    override = trust_override if trust_override in TRUST_LEVELS else None
    if override is not None:
        effective_trust = override
    elif require_trust_approval:
        # 要求显式审批：manifest 声明 high 仅作为申请，审批前按低信任运行
        effective_trust = TRUST_LOW
    else:
        effective_trust = validate_trust(manifest_trust)

    capabilities = (
        frozenset(requested) if effective_trust == TRUST_HIGH else LOW_TRUST_DEFAULT_CAPABILITIES
    )

    manifest_mode = validate_isolation(manifest_isolation)
    configured_mode = validate_isolation(config_isolation)
    # 管理员配置的默认隔离模式优先：配置为 process 时不能由 manifest 降回 inprocess
    isolation = ISOLATION_PROCESS if ISOLATION_PROCESS in (manifest_mode, configured_mode) else ISOLATION_INPROCESS

    extra_read = [plugin_root, data_dir]
    if read_roots:
        extra_read.extend(path for path in read_roots if path)
    extra_write = [data_dir]
    if writable_roots:
        extra_write.extend(path for path in writable_roots if path)

    return IsolationPolicy(
        plugin_name=plugin_name,
        plugin_root=plugin_root,
        data_dir=data_dir,
        trust=effective_trust,
        requested_permissions=requested,
        capabilities=capabilities,
        isolation=isolation,
        limits=limits or IsolationLimits(),
        read_roots=_dedupe_paths(extra_read),
        writable_roots=_dedupe_paths(extra_write),
    )
