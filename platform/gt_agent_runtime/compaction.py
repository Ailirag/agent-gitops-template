"""Context compaction / observation masking for long multi-step tool loops.

Prevents empty-output context exhaustion (e.g. 500k+ chars across 60+ MCP tool calls)
by masking bulky historical tool outputs while keeping recent messages intact.
"""

from __future__ import annotations

import copy
import json
from typing import Any


def _estimate_part_chars(part: Any) -> int:
    content = getattr(part, "content", None)
    if content is None and isinstance(part, dict):
        content = part.get("content")
    if content is None:
        return len(str(part))
    if isinstance(content, str):
        return len(content)
    try:
        return len(json.dumps(content, ensure_ascii=False))
    except Exception:
        return len(str(content))


def _estimate_message_chars(msg: Any) -> int:
    parts = getattr(msg, "parts", None)
    if parts is not None:
        return sum(_estimate_part_chars(p) for p in parts)
    if isinstance(msg, dict):
        return len(json.dumps(msg, ensure_ascii=False))
    return len(str(msg))


def _mask_part_if_large(part: Any, *, preview_chars: int = 400) -> Any:
    """If part is a bulky ToolReturnPart (or dict equivalent), replace content with compact stub."""
    part_kind = getattr(part, "part_kind", None)
    if part_kind == "tool-return" or type(part).__name__ == "ToolReturnPart":
        content = getattr(part, "content", "")
        raw_str = (
            content
            if isinstance(content, str)
            else json.dumps(content, ensure_ascii=False, default=str)
        )
        if len(raw_str) <= preview_chars * 2:
            return part
        tool_name = getattr(part, "tool_name", "tool")
        stub = (
            f"[COMPACTED historical output of {tool_name} ({len(raw_str)} chars): "
            f"{raw_str[:preview_chars]} ...]"
        )
        cloned = copy.copy(part)
        cloned.content = stub
        return cloned

    if isinstance(part, dict) and part.get("role") == "tool":
        raw_str = str(part.get("content", ""))
        if len(raw_str) <= preview_chars * 2:
            return part
        name = part.get("name", "tool")
        stub = (
            f"[COMPACTED historical output of {name} ({len(raw_str)} chars): "
            f"{raw_str[:preview_chars]} ...]"
        )
        return {**part, "content": stub}

    return part


def compact_message_history(
    messages: list[Any],
    *,
    max_context_chars: int = 400_000,
    keep_recent_messages: int = 8,
    preview_chars: int = 400,
) -> list[Any]:
    """Mask bulky tool outputs in older messages when total history exceeds max_context_chars."""
    if not messages or len(messages) <= keep_recent_messages:
        return messages

    total_chars = sum(_estimate_message_chars(m) for m in messages)
    if total_chars <= max_context_chars:
        return messages

    cutoff = len(messages) - keep_recent_messages
    compacted: list[Any] = []
    running_chars = total_chars

    for idx, msg in enumerate(messages):
        if idx >= cutoff or running_chars <= max_context_chars:
            compacted.append(msg)
            continue

        before = _estimate_message_chars(msg)
        parts = getattr(msg, "parts", None)
        if parts is not None:
            new_parts = [_mask_part_if_large(p, preview_chars=preview_chars) for p in parts]
            new_msg = copy.copy(msg)
            new_msg.parts = new_parts
        elif isinstance(msg, dict):
            new_msg = _mask_part_if_large(msg, preview_chars=preview_chars)
        else:
            new_msg = msg

        after = _estimate_message_chars(new_msg)
        running_chars -= max(0, before - after)
        compacted.append(new_msg)

    return compacted


def build_compacting_history_processor(
    *,
    max_context_chars: int = 400_000,
    keep_recent_messages: int = 8,
    preview_chars: int = 400,
) -> Any:
    """Return a Pydantic AI history_processor callable."""

    def _processor(messages: list[Any]) -> list[Any]:
        return compact_message_history(
            messages,
            max_context_chars=max_context_chars,
            keep_recent_messages=keep_recent_messages,
            preview_chars=preview_chars,
        )

    return _processor
