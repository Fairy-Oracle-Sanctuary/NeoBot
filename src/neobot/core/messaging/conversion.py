"""平台无关消息段与 OneBot 消息段之间的转换工具。"""
from __future__ import annotations

from typing import Any, Iterable, List

from neobot.models.message import MessageSegment as OneBotMessageSegment

from .message import MessageSegment as PlatformSegment


def _platform_from_onebot(segment: OneBotMessageSegment) -> PlatformSegment:
    seg_type = segment.type
    data = dict(segment.data or {})
    if seg_type == "text":
        return PlatformSegment.text(str(data.get("text", "")))
    if seg_type in ("image", "video", "record"):
        url = str(data.get("url") or data.get("file") or "")
        filename = str(data.get("filename") or data.get("name") or "")
        return PlatformSegment(type=seg_type, url=url, filename=filename, extra=data)
    if seg_type == "at":
        qq = data.get("qq")
        return PlatformSegment(type="at", text_content=f"@{qq}", extra=data)
    if seg_type == "reply":
        return PlatformSegment(type="reply", extra=data)
    if seg_type == "face":
        return PlatformSegment(
            type="face",
            text_content=f"[表情:{data.get('id', '')}]",
            extra=data,
        )
    return PlatformSegment(
        type=seg_type,
        url=str(data.get("url") or data.get("file") or ""),
        filename=str(data.get("name") or data.get("filename") or ""),
        extra=data,
    )


def normalize_outgoing_message(message: Any) -> List[PlatformSegment]:
    """把插件发送的任意消息形态归一化为平台无关消息段列表。

    支持 ``str``、OneBot ``MessageSegment``、平台无关 ``PlatformSegment``、
    ``PlatformMessage``、消息段字典及它们的列表/元组。
    """
    if message is None:
        return []
    if isinstance(message, PlatformSegment):
        return [message]
    if isinstance(message, str):
        return [PlatformSegment.text(message)] if message else []
    if isinstance(message, OneBotMessageSegment):
        return [_platform_from_onebot(message)]
    if hasattr(message, "segments") and hasattr(message, "platform"):
        # PlatformMessage
        segments = list(getattr(message, "segments") or [])
        if segments:
            return segments
        content = getattr(message, "content", "") or ""
        return [PlatformSegment.text(content)] if content else []
    if isinstance(message, dict):
        seg_type = str(message.get("type") or "text")
        data = message.get("data")
        if not isinstance(data, dict):
            data = message
        if seg_type == "text" and "text" not in data and "type" in message:
            data = {**message}
        return normalize_outgoing_message(
            OneBotMessageSegment(type=seg_type, data=dict(data))
        )
    if isinstance(message, (list, tuple)):
        result: List[PlatformSegment] = []
        for item in message:
            result.extend(normalize_outgoing_message(item))
        return result
    return [PlatformSegment.text(str(message))]


def platform_segments_to_onebot(segments: Iterable[PlatformSegment]) -> List[OneBotMessageSegment]:
    """把平台无关消息段转换为 OneBot 消息段（用于兼容层/QQ 适配器）。"""
    result: List[OneBotMessageSegment] = []
    for seg in segments:
        if seg.type == "text":
            result.append(OneBotMessageSegment.text(seg.text_content))
        elif seg.type in ("image", "video", "record", "file"):
            data = dict(seg.extra or {})
            if seg.url:
                data.setdefault("url", seg.url)
                data.setdefault("file", seg.url)
            if seg.filename:
                data.setdefault("filename", seg.filename)
                data.setdefault("name", seg.filename)
            result.append(OneBotMessageSegment(type=seg.type, data=data))
        elif seg.type == "at":
            qq = (seg.extra or {}).get("qq")
            if qq is None:
                qq = seg.text_content.lstrip("@")
            result.append(OneBotMessageSegment(type="at", data={"qq": str(qq)}))
        elif seg.type == "reply":
            result.append(
                OneBotMessageSegment(
                    type="reply",
                    data={"id": (seg.extra or {}).get("id", "")},
                )
            )
        elif seg.type == "face":
            face_id = (seg.extra or {}).get("id")
            if face_id is None:
                face_id = seg.text_content.replace("[表情:", "").rstrip("]")
            result.append(OneBotMessageSegment(type="face", data={"id": str(face_id)}))
        else:
            data = dict(seg.extra or {})
            if seg.text_content:
                data.setdefault("text", seg.text_content)
            if seg.url:
                data.setdefault("url", seg.url)
            result.append(OneBotMessageSegment(type=seg.type, data=data))
    return result


def segments_to_text(segments: Iterable[PlatformSegment]) -> str:
    """把消息段拼成纯文本（用于降级发送、日志或测试断言）。"""
    parts: List[str] = []
    for seg in segments:
        if seg.type == "text":
            parts.append(seg.text_content)
        elif seg.type == "at":
            parts.append(seg.text_content or f"@{(seg.extra or {}).get('qq', '')}")
        elif seg.type == "face":
            parts.append(seg.text_content or "[表情]")
        elif seg.type in ("image", "video", "record", "file"):
            label = {"image": "图片", "video": "视频", "record": "语音", "file": "文件"}[seg.type]
            target = seg.url or seg.filename or ""
            parts.append(f"[{label}: {target}]" if target else f"[{label}]")
        elif seg.url:
            parts.append(seg.url)
    return "".join(parts)
