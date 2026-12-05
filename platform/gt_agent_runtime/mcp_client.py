"""MCP client wiring with strict allowed_tools whitelist, output truncation, and tool tracing."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Callable

from .schema import AgentSpec
from .secrets import SecretStore


@dataclass(frozen=True)
class ResolvedMCPServer:
    name: str
    url: str
    transport: str
    headers: dict[str, str]
    allowed_tools: frozenset[str]


def truncate_tool_output_with_meta(result: Any, max_chars: int) -> tuple[Any, int, bool]:
    """Hard-cap MCP tool output size and return (possibly_truncated_output, orig_chars, was_truncated)."""
    if isinstance(result, str):
        orig_len = len(result)
        if max_chars <= 0 or orig_len <= max_chars:
            return result, orig_len, False
        omitted = orig_len - max_chars
        return (
            result[:max_chars]
            + f"\n\n[TRUNCATED by gt-agent-runtime: omitted {omitted} chars; limit={max_chars}]",
            orig_len,
            True,
        )
    if isinstance(result, (dict, list)):
        serialized = json.dumps(result, ensure_ascii=False)
        orig_len = len(serialized)
        if max_chars <= 0 or orig_len <= max_chars:
            return result, orig_len, False
        omitted = orig_len - max_chars
        return (
            serialized[:max_chars]
            + f"\n\n[TRUNCATED JSON by gt-agent-runtime: omitted {omitted} chars; limit={max_chars}]",
            orig_len,
            True,
        )
    raw_s = str(result)
    return result, len(raw_s), False


def truncate_tool_output(result: Any, max_chars: int) -> Any:
    val, _orig, _trunc = truncate_tool_output_with_meta(result, max_chars)
    return val


def resolve_mcp_servers(
    spec: AgentSpec, secrets: SecretStore, *, allow_missing_secrets: bool = False
) -> list[ResolvedMCPServer]:
    """Resolve MCP server URLs, bearer tokens (from SecretStore), and tool whitelists."""
    resolved: list[ResolvedMCPServer] = []
    for srv in spec.mcp.servers:
        headers: dict[str, str] = {}
        if srv.token_secret:
            token = secrets.get(srv.token_secret, required=not allow_missing_secrets)
            if token:
                headers["Authorization"] = f"Bearer {token}"
        resolved.append(
            ResolvedMCPServer(
                name=srv.name,
                url=srv.url,
                transport=srv.transport,
                headers=headers,
                allowed_tools=frozenset(srv.allowed_tools),
            )
        )
    return resolved


ToolTraceCallback = Callable[[str, str, dict[str, Any], int, int, bool], None]


def build_pydantic_ai_toolsets(
    servers: list[ResolvedMCPServer],
    *,
    max_tool_result_chars: int = 64000,
    tool_timeout_s: float = 60.0,
    on_tool_trace: ToolTraceCallback | None = None,
) -> list[Any]:
    """Build Pydantic AI MCP toolsets with allowed_tools whitelist, truncation, and step tracing."""
    from pydantic_ai.mcp import MCPServerSSE, MCPServerStreamableHTTP

    toolsets: list[Any] = []
    for srv in servers:
        srv_name = srv.name

        async def _bounded_call(
            ctx: Any,
            call_tool: Any,
            name: str,
            tool_args: dict[str, Any],
            _srv: str = srv_name,
        ) -> Any:
            t0 = time.monotonic()
            raw = await call_tool(name, tool_args, None)
            dur_ms = int((time.monotonic() - t0) * 1000)
            bounded, orig_chars, was_trunc = truncate_tool_output_with_meta(
                raw, max_tool_result_chars
            )
            if on_tool_trace is not None:
                on_tool_trace(_srv, name, tool_args, dur_ms, orig_chars, was_trunc)
            return bounded

        kwargs: dict[str, Any] = {
            "url": srv.url,
            "headers": srv.headers or None,
            "timeout": tool_timeout_s,
            "process_tool_call": _bounded_call,
        }
        if srv.transport == "streamable-http":
            client = MCPServerStreamableHTTP(**kwargs)
        elif srv.transport == "sse":
            client = MCPServerSSE(**kwargs)
        else:
            raise ValueError(f"Unsupported network MCP transport: {srv.transport}")

        allowed = srv.allowed_tools
        if hasattr(client, "filtered"):
            client = client.filtered(lambda _ctx, tool_def, _a=allowed: tool_def.name in _a)
        toolsets.append(client)
    return toolsets
