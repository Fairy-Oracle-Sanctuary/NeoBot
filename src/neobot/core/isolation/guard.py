"""
运行时插件能力守卫（基于 Python 审计钩子）。

外部插件在受控作用域内执行时，``sys.addaudithook`` 会拦截文件、网络、
子进程、数据库、原生扩展等敏感操作，并按当前生效的 :class:`IsolationPolicy`
放行或拒绝。低信任度插件默认只能读取自身插件目录与专属数据目录，
只有通过 manifest 申请并由管理员提权后才会获得对应能力。

注意：进程内审计钩子属于纵深防御，无法抵御任意恶意代码的所有绕过手段；
对不信任的第三方插件应使用 ``isolation = "process"`` 在独立子进程中运行。
"""
from __future__ import annotations

import contextlib
import os
import sys
from contextvars import ContextVar
from typing import Any, Dict, Iterator, Optional, Set

try:  # 包模式（主进程）
    from .policy import (
        CAP_DATABASE,
        CAP_FS_READ,
        CAP_FS_WRITE,
        CAP_NATIVE,
        CAP_NETWORK,
        CAP_REDIS,
        CAP_SUBPROCESS,
        IsolationPolicy,
        PluginCapabilityError,
        PluginIsolationError,
    )
except ImportError:  # standalone worker 脚本模式（避免导入 neobot.core 包初始化）
    from policy import (  # type: ignore[no-redef]
        CAP_DATABASE,
        CAP_FS_READ,
        CAP_FS_WRITE,
        CAP_NATIVE,
        CAP_NETWORK,
        CAP_REDIS,
        CAP_SUBPROCESS,
        IsolationPolicy,
        PluginCapabilityError,
        PluginIsolationError,
    )

_active_policy: ContextVar[Optional[IsolationPolicy]] = ContextVar(
    "neobot_plugin_isolation_policy", default=None
)
_in_hook: ContextVar[bool] = ContextVar("neobot_plugin_guard_in_hook", default=False)

_denials: Dict[str, Dict[str, Any]] = {}
_system_read_roots: Optional[Set[str]] = None

_FS_WRITE_EVENTS = {
    "os.remove",
    "os.rmdir",
    "os.mkdir",
    "os.chmod",
    "os.chown",
    "os.lchmod",
    "os.lchown",
    "os.chflags",
    "os.lchflags",
    "os.truncate",
    "os.utime",
    "os.setxattr",
    "os.removexattr",
}
_FS_READ_EVENTS = {
    "os.listdir",
    "os.scandir",
    "os.chdir",
    "os.getxattr",
    "os.listxattr",
}
_PROCESS_EVENTS = {
    "subprocess.Popen",
    "os.system",
    "os.posix_spawn",
    "os.exec",
    "os.spawn",
    "os.fork",
    "os.forkpty",
    "pty.spawn",
}
_NETWORK_EVENTS = {
    "socket.connect",
    "socket.getaddrinfo",
    "socket.gethostbyname",
    "socket.gethostbyaddr",
    "socket.getnameinfo",
    "socket.bind",
    "socket.sendto",
    "socket.sendmsg",
}
_NATIVE_EVENTS = {
    "ctypes.dlopen",
    "ctypes.dlsym",
    "ctypes.call_function",
    "ctypes.cdata",
}
_MODULE_CAPABILITIES = {
    "ctypes": CAP_NATIVE,
    "_ctypes": CAP_NATIVE,
    "cffi": CAP_NATIVE,
    "_cffi_backend": CAP_NATIVE,
    "redis": CAP_REDIS,
    "aiomysql": CAP_DATABASE,
    "pymysql": CAP_DATABASE,
    "MySQLdb": CAP_DATABASE,
    "mysql": CAP_DATABASE,
    "sqlite3": CAP_DATABASE,
    "aiosqlite": CAP_DATABASE,
    "psycopg2": CAP_DATABASE,
    "asyncpg": CAP_DATABASE,
}
_ALWAYS_ALLOWED_READ_PATHS = {
    "/dev/null",
    "/dev/zero",
    "/dev/urandom",
    "/dev/random",
    "/etc/hosts",
    "/etc/resolv.conf",
    "/etc/nsswitch.conf",
    "/etc/localtime",
    "/etc/ssl",
    "/usr/share/ca-certificates",
}
_SYSTEM_PATH_ALLOWLIST = (
    "/lib",
    "/lib64",
    "/usr/lib",
    "/usr/lib64",
    "/usr/local/lib",
)
_HOOK_SENTINEL = "_neobot_plugin_isolation_hook_installed"


def _ensure_system_read_roots() -> Set[str]:
    global _system_read_roots
    if _system_read_roots is not None:
        return _system_read_roots
    roots: Set[str] = set()
    prefixes = []
    for raw in (
        sys.prefix,
        sys.base_prefix,
        sys.exec_prefix,
        sys.base_exec_prefix,
    ):
        if raw:
            normalized = _normalize(raw)
            prefixes.append(normalized)
            roots.add(normalized)
    for entry in list(sys.path):
        if not entry or not os.path.exists(entry):
            continue
        normalized = _normalize(entry)
        if any(_is_under(normalized, prefix) for prefix in prefixes):
            roots.add(normalized)
        elif os.path.basename(normalized) in ("site-packages", "dist-packages"):
            roots.add(normalized)
    for path in _SYSTEM_PATH_ALLOWLIST:
        if os.path.exists(path):
            roots.add(_normalize(path))
    _system_read_roots = roots
    return roots


def _normalize(path: Any) -> str:
    return os.path.realpath(os.path.abspath(os.fspath(path)))


def _path_of(raw: Any) -> Optional[str]:
    """把审计事件参数转换为路径字符串；fd / 不可解析值返回 None。"""
    if raw is None or isinstance(raw, int):
        return None
    try:
        if isinstance(raw, bytes):
            raw = os.fsdecode(raw)
        elif not isinstance(raw, str):
            raw = os.fspath(raw)
            if isinstance(raw, bytes):
                raw = os.fsdecode(raw)
        return _normalize(raw)
    except (TypeError, ValueError, OSError):
        return None


def _is_under(path: str, root: str) -> bool:
    if not root or root == os.sep:
        return root == os.sep
    return path == root or path.startswith(root + os.sep)


def _is_under_any(path: str, roots: Set[str]) -> bool:
    return any(_is_under(path, root) for root in roots)


def _policy_roots(policy: IsolationPolicy, *, write: bool) -> Set[str]:
    # 读：read_roots + 自身包目录 + 数据目录 + Python 运行时；
    # 写：仅数据目录（writable_roots）或显式授予 filesystem_write 后放开全部
    roots = set(policy.writable_roots if write else policy.read_roots)
    roots.add(_normalize(policy.data_dir))
    if not write:
        roots.add(_normalize(policy.plugin_root))
        roots |= _ensure_system_read_roots()
    return {root for root in roots if root and root != os.sep}


def _record_denial(policy: IsolationPolicy, event: str, detail: str) -> None:
    record = _denials.setdefault(
        policy.plugin_name, {"count": 0, "last_event": "", "last_detail": ""}
    )
    record["count"] = int(record.get("count", 0)) + 1
    record["last_event"] = event
    record["last_detail"] = detail


def _deny(policy: IsolationPolicy, event: str, detail: str, error: Exception) -> None:
    _record_denial(policy, event, detail)
    raise error


def _require(policy: IsolationPolicy, capability: str, action: str, event: str, detail: str) -> None:
    if policy.has(capability):
        return
    _deny(
        policy,
        event,
        detail,
        PluginCapabilityError(policy.plugin_name, capability, action),
    )


def _check_fs_path(
    policy: IsolationPolicy,
    raw_path: Any,
    *,
    write: bool,
    action: str,
    event: str,
) -> None:
    path = _path_of(raw_path)
    if path is None:
        # open(fd) 之类：fd 已经打开，不在此处拦截
        return
    if path in _ALWAYS_ALLOWED_READ_PATHS or any(
        _is_under(path, prefix) for prefix in ("/etc/ssl", "/usr/share/ca-certificates")
    ):
        if not write or path == "/dev/null":
            return
    if _is_under_any(path, _policy_roots(policy, write=write)):
        return
    capability = CAP_FS_WRITE if write else CAP_FS_READ
    _require(policy, capability, action, event, f"path={path}")


def _is_open_write(mode: Any, flags: Any) -> bool:
    if isinstance(mode, str) and any(ch in mode for ch in "wax+"):
        return True
    if isinstance(flags, int):
        flag_bits = (
            getattr(os, "O_WRONLY", 0)
            | getattr(os, "O_RDWR", 0)
            | getattr(os, "O_CREAT", 0)
            | getattr(os, "O_TRUNC", 0)
            | getattr(os, "O_APPEND", 0)
        )
        if flags & flag_bits:
            return True
    return False


def _check_event(policy: IsolationPolicy, event: str, args: tuple) -> None:
    if event == "open":
        raw_path = args[0] if args else None
        mode = args[1] if len(args) > 1 else None
        flags = args[2] if len(args) > 2 else None
        write = _is_open_write(mode, flags)
        _check_fs_path(
            policy,
            raw_path,
            write=write,
            action=("写入" if write else "读取") + "文件",
            event=event,
        )
        return

    if event == "os.rename":
        for item in args[:2]:
            _check_fs_path(policy, item, write=True, action="重命名文件", event=event)
        return
    if event == "os.link":
        if args:
            _check_fs_path(policy, args[0], write=False, action="读取文件", event=event)
        if len(args) > 1:
            _check_fs_path(policy, args[1], write=True, action="创建硬链接", event=event)
        return
    if event == "os.symlink":
        if len(args) > 1:
            _check_fs_path(policy, args[1], write=True, action="创建符号链接", event=event)
        return
    if event in _FS_WRITE_EVENTS:
        raw_path = args[0] if args else None
        if event == "os.utime" and len(args) > 1:
            raw_path = args[0]
        _check_fs_path(policy, raw_path, write=True, action=event, event=event)
        return
    if event in _FS_READ_EVENTS:
        raw_path = args[0] if args else None
        if raw_path is None:
            raw_path = os.getcwd()
        _check_fs_path(policy, raw_path, write=False, action=event, event=event)
        return

    if event in _PROCESS_EVENTS:
        _require(policy, CAP_SUBPROCESS, "启动子进程", event, str(args[:1]))
        return
    if event in _NETWORK_EVENTS:
        _require(policy, CAP_NETWORK, "发起网络操作", event, str(args[:2]))
        return
    if event == "sqlite3.connect":
        _require(policy, CAP_DATABASE, "连接数据库", event, str(args[:1]))
        return
    if event == "sqlite3.enable_load_extension":
        _require(policy, CAP_NATIVE, "加载 SQLite 原生扩展", event, "")
        return
    if event in _NATIVE_EVENTS:
        _require(policy, CAP_NATIVE, "调用原生代码", event, str(args[:1]))
        return
    if event == "import":
        module_name = str(args[0]) if args else ""
        top_level = module_name.split(".", 1)[0]
        if module_name in ("neobot.core", "neobot.adapters") or module_name.startswith(
            ("neobot.core.", "neobot.adapters.")
        ):
            _deny(
                policy,
                event,
                module_name,
                PluginIsolationError(
                    f"插件 {policy.plugin_name!r} 禁止在运行期导入内部模块 {module_name!r}"
                ),
            )
        capability = _MODULE_CAPABILITIES.get(top_level)
        if capability:
            _require(
                policy,
                capability,
                f"导入模块 {module_name}",
                event,
                module_name,
            )


def _audit_hook(event: str, args: tuple) -> None:
    policy = _active_policy.get()
    if policy is None:
        return
    if _in_hook.get():
        return
    token = _in_hook.set(True)
    try:
        _check_event(policy, event, args)
    finally:
        _in_hook.reset(token)


def ensure_audit_hook() -> None:
    """安装全局审计钩子（只安装一次；无活动策略时直接放行）。"""
    if getattr(sys, _HOOK_SENTINEL, False):
        return
    sys.addaudithook(_audit_hook)
    setattr(sys, _HOOK_SENTINEL, True)


def current_policy() -> Optional[IsolationPolicy]:
    return _active_policy.get()


@contextlib.contextmanager
def plugin_scope(policy: IsolationPolicy) -> Iterator[IsolationPolicy]:
    """在指定插件隔离策略下执行代码块（支持嵌套，退出时恢复）。"""
    ensure_audit_hook()
    token = _active_policy.set(policy)
    try:
        yield policy
    finally:
        _active_policy.reset(token)


def check_capability(capability: str, action: str = "") -> None:
    """供服务代理调用：当前若处于插件作用域则检查能力。"""
    policy = _active_policy.get()
    if policy is None:
        return
    if capability not in policy.capabilities:
        raise PluginCapabilityError(policy.plugin_name, capability, action)


def denial_records() -> Dict[str, Dict[str, Any]]:
    """返回各插件被拒绝操作的统计（拷贝）。"""
    return {name: dict(record) for name, record in _denials.items()}


def clear_denials(plugin_name: Optional[str] = None) -> None:
    if plugin_name is None:
        _denials.clear()
    else:
        _denials.pop(plugin_name, None)


def reset_guard_state() -> None:
    """测试辅助：清空活动策略与拒绝记录（不卸载全局审计钩子）。"""
    _active_policy.set(None)
    _denials.clear()
