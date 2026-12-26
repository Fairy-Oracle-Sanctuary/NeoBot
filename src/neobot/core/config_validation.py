"""
配置校验错误的人性化格式化与未知字段检查。

目标：把 Pydantic / TOML 的原始错误转换成「哪个字段、哪里错了、合法取值是什么、示例怎么写」，
同时避免在日志中泄露密码、Token 等敏感字段的值。
"""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Type

from pydantic import BaseModel, ValidationError

_SENSITIVE_KEY_RE = re.compile(
    r"(password|passwd|token|secret|api[_-]?key|apikey|cookie|sessdata|"
    r"bili_jct|dedeuserid|private_key|access_key|access_token|refresh_token|"
    r"client_secret|service_token|panel_token|auth_token|signing_secret)",
    re.IGNORECASE,
)

_MAX_VALUE_LEN = 80


@dataclass(frozen=True)
class FieldHint:
    description: str = ""
    allowed: tuple[str, ...] = field(default_factory=tuple)
    example: str = ""


#: 常见枚举/约束字段的提示：说明、合法取值与示例
FIELD_HINTS: Dict[str, FieldHint] = {
    "logging.level": FieldHint(
        "日志级别（全局）",
        ("TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"),
        'level = "INFO"',
    ),
    "logging.file_level": FieldHint(
        "写入日志文件的级别",
        ("TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"),
        'file_level = "INFO"',
    ),
    "logging.console_level": FieldHint(
        "控制台输出的级别",
        ("TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"),
        'console_level = "INFO"',
    ),
    "logging.retention_days": FieldHint(
        "日志文件保留天数（正整数）", (), "retention_days = 7"
    ),
    "plugins.default_isolation": FieldHint(
        "外部插件默认隔离模式",
        ("inprocess", "process"),
        'default_isolation = "inprocess"',
    ),
    "plugins.config_dir": FieldHint(
        "插件独立配置文件目录（相对 config.toml 所在目录）", (), 'config_dir = "plugins_config"'
    ),
    "plugins.dirs": FieldHint(
        "外部插件包目录列表", (), 'dirs = ["plugins"]'
    ),
    "plugins.require_trust_approval": FieldHint(
        "是否要求管理员显式审批高信任插件", (), "require_trust_approval = false"
    ),
    "music.api_style": FieldHint(
        "点歌服务 API 风格",
        ("ncm", "netease_url"),
        'api_style = "ncm"',
    ),
    "daily_news.sources.category": FieldHint(
        "早报来源分类",
        ("international", "domestic"),
        'category = "domestic"',
    ),
    "daily_news.time": FieldHint(
        "早报发送时间（HH:MM，24 小时制）", (), 'time = "08:00"'
    ),
    "daily_news.timezone": FieldHint(
        "早报时区（IANA 时区名）", (), 'timezone = "Asia/Shanghai"'
    ),
    "bot.command": FieldHint(
        "指令前缀列表（非空字符串数组）", (), 'command = ["/"]'
    ),
    "threading.max_workers": FieldHint(
        "线程池最大工作线程数（1-100）", (), "max_workers = 10"
    ),
    "threading.client_max_workers": FieldHint(
        "HTTP 客户端线程数（1-50）", (), "client_max_workers = 5"
    ),
    "telegram.poll_timeout": FieldHint(
        "Telegram 长轮询超时秒数（正整数）", (), "poll_timeout = 30"
    ),
    "telegram.api_base_url": FieldHint(
        "Telegram Bot API 基础地址", (), 'api_base_url = "https://api.telegram.org"'
    ),
    "redis.port": FieldHint("Redis 端口", (), "port = 6379"),
    "mysql.port": FieldHint("MySQL 端口", (), "port = 3306"),
    "reverse_ws.port": FieldHint("反向 WebSocket 端口", (), "port = 3002"),
    "local_file_server.port": FieldHint("本地文件服务端口", (), "port = 3003"),
    "local_file_server.host": FieldHint(
        "本地文件服务监听地址", (), 'host = "127.0.0.1"'
    ),
    "napcat_ws.uri": FieldHint(
        "NapCat WebSocket 地址", (), 'uri = "ws://localhost:8080"'
    ),
}


def is_sensitive_key(key: str) -> bool:
    return bool(_SENSITIVE_KEY_RE.search(str(key)))


def _format_display_path(loc: Iterable[Any]) -> str:
    parts = list(loc)
    if not parts:
        return "<root>"
    head = str(parts[0])
    rest_parts: List[str] = []
    for item in parts[1:]:
        if isinstance(item, int):
            if rest_parts:
                rest_parts[-1] = f"{rest_parts[-1]}[{item}]"
            else:
                rest_parts.append(f"[{item}]")
        else:
            rest_parts.append(str(item))
    if not rest_parts:
        return f"[{head}]"
    return f"[{head}] {'.'.join(rest_parts)}"


def _safe_value(value: Any, key: str) -> str:
    if is_sensitive_key(key):
        return "***（已脱敏）"
    text = repr(value)
    if len(text) > _MAX_VALUE_LEN:
        text = text[: _MAX_VALUE_LEN - 3] + "..."
    return text


def _translate_reason(error: Mapping[str, Any]) -> str:
    err_type = str(error.get("type") or "")
    msg = str(error.get("msg") or "").strip()
    ctx = error.get("ctx") or {}

    if err_type == "missing":
        return "缺少必填项"
    if err_type in ("int_type", "int_parsing"):
        return "应为整数"
    if err_type in ("float_type", "float_parsing"):
        return "应为数字"
    if err_type in ("bool_type", "bool_parsing"):
        return "应为布尔值 true / false"
    if err_type == "string_type":
        return "应为字符串"
    if err_type in ("list_type", "tuple_type"):
        return "应为数组"
    if err_type == "dict_type":
        return "应为表（table/对象）"
    if err_type == "greater_than_equal" and "ge" in ctx:
        return f"必须 >= {ctx['ge']}"
    if err_type == "greater_than" and "gt" in ctx:
        return f"必须 > {ctx['gt']}"
    if err_type == "less_than_equal" and "le" in ctx:
        return f"必须 <= {ctx['le']}"
    if err_type == "less_than" and "lt" in ctx:
        return f"必须 < {ctx['lt']}"
    if err_type == "literal_error" and ctx.get("expected"):
        return f"取值不在允许范围内（合法取值: {ctx['expected']}）"
    if err_type == "string_pattern_mismatch" and ctx.get("pattern"):
        return f"字符串格式不匹配（要求: {ctx['pattern']}）"
    if err_type == "value_error":
        if msg.startswith("Value error, "):
            msg = msg[len("Value error, ") :]
        return msg or "字段值不合法"
    return msg or err_type or "字段值不合法"


def _hint_for(loc: Iterable[Any]) -> Optional[FieldHint]:
    parts = [str(item) for item in loc]
    # 列表索引（如 daily_news.sources.0.category）按去掉数字后的路径查提示
    normalized = ".".join(part for part in parts if not part.isdigit())
    if normalized in FIELD_HINTS:
        return FIELD_HINTS[normalized]
    if len(parts) >= 2:
        joined = f"{parts[0]}.{parts[-1]}"
        if joined in FIELD_HINTS:
            return FIELD_HINTS[joined]
    return None


def format_validation_error_entry(error: Mapping[str, Any], *, prefix: str = "") -> str:
    """把单条 Pydantic 错误格式化为多行可读文本。"""
    loc = list(error.get("loc") or ())
    display_path = _format_display_path(loc)
    if prefix:
        display_path = f"{prefix} {display_path}"
    reason = _translate_reason(error)
    hint = _hint_for(loc)

    lines = [f"字段 {display_path}"]
    if hint and hint.description:
        lines.append(f"  说明: {hint.description}")
    lines.append(f"  原因: {reason}")

    if error.get("type") != "missing" and "input" in error:
        input_value = error.get("input")
        if input_value is not None and not isinstance(input_value, Mapping):
            key = str(loc[-1]) if loc else ""
            lines.append(f"  当前值: {_safe_value(input_value, key)}")

    if hint and hint.allowed:
        lines.append(f"  合法取值: {' / '.join(hint.allowed)}")
    if hint and hint.example:
        lines.append(f"  示例: {hint.example}")
    return "\n".join(lines)


def format_validation_errors(
    exc: ValidationError,
    *,
    config_path: Optional[str] = None,
    scope: Optional[str] = None,
) -> List[str]:
    """把 Pydantic ValidationError 转成逐字段的人性化错误行列表。"""
    title = scope or ("配置文件 " + str(config_path) if config_path else "配置")
    entries = []
    for error in exc.errors():
        entries.append(format_validation_error_entry(error, prefix=""))
    return [f"{title} 校验失败（共 {len(entries)} 项）:"] + [
        f"  - {entry.replace(chr(10), chr(10) + '    ')}" for entry in entries
    ]


def collect_unknown_config_keys(
    raw_config: Mapping[str, Any],
    model_cls: Type[BaseModel],
    *,
    prefix: str = "",
) -> List[str]:
    """递归检查配置中未在 Pydantic 模型里声明的节/字段，给出拼写建议。"""
    if not isinstance(raw_config, Mapping):
        return []
    messages: List[str] = []
    fields = model_cls.model_fields
    known = list(fields)
    for key, value in raw_config.items():
        key_str = str(key)
        field_info = fields.get(key_str)
        if field_info is None:
            full = f"{prefix}.{key_str}" if prefix else key_str
            suggestion = difflib.get_close_matches(key_str, known, n=1, cutoff=0.6)
            hint = f"，是否想写 {suggestion[0]!r}？" if suggestion else ""
            messages.append(f"未识别的配置项 {full!r}{hint}")
            continue
        if isinstance(value, Mapping):
            annotation = field_info.annotation
            if isinstance(annotation, type) and issubclass(annotation, BaseModel):
                child_prefix = f"{prefix}.{key_str}" if prefix else key_str
                messages.extend(
                    collect_unknown_config_keys(value, annotation, prefix=child_prefix)
                )
    return messages
