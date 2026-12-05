"""Execution engine v0.5 for declarative (Pydantic AI) and hybrid (graph.py) always-on agents."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .a2a import A2AClient
from .attachments import AttachmentProcessor
from .checkpoint import CheckpointStore
from .compaction import build_compacting_history_processor
from .mcp_client import ResolvedMCPServer, build_pydantic_ai_toolsets, resolve_mcp_servers
from .memory import AgentMemory
from .pricing import (
    BudgetExceededError,
    check_daily_budget,
    check_run_budget,
    compute_cost_usd,
)
from .schema import AgentSpec
from .secrets import SecretStore
from .state import AlwaysOnStore, InboxEvent
from .trace import RunTracer


@dataclass
class RunContext:
    agent_dir: Path
    spec: AgentSpec
    secrets: SecretStore
    mcp_servers: list[ResolvedMCPServer]
    system_prompt: str
    rules_sha256: str
    dry_run: bool = False
    payload: dict[str, Any] = field(default_factory=dict)
    event: InboxEvent | None = None
    store: AlwaysOnStore | None = None
    memory: AgentMemory | None = None
    attachments: AttachmentProcessor | None = None
    checkpoints: CheckpointStore | None = None
    a2a: A2AClient | None = None
    trace_file: Path | None = None
    thread_history: list[dict[str, str]] = field(default_factory=list)
    output_schema: dict[str, Any] | None = None
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_cost_usd: float = 0.0

    def run_llm(
        self,
        user_prompt: str,
        *,
        output_type: Any = str,
        system_prompt: str | None = None,
        include_mcp_tools: bool = True,
        include_always_on_tools: bool = False,
    ) -> Any:
        """High-level LLM node helper for graph.py authors.

        Automatically enforces agent.yaml timeouts, token/tool limits, 64k MCP truncation,
        context compaction, JSONL tool tracing, and accumulates cost_usd for ledger.db.
        """
        if self.dry_run:
            raise RuntimeError(
                "ctx.run_llm() called while ctx.dry_run is True; guard live LLM calls with `if ctx.dry_run:`"
            )
        out, in_tok, out_tok = asyncio.run(
            _execute_pydantic_ai_step_async(
                self,
                user_prompt=user_prompt,
                output_type=output_type,
                system_prompt=system_prompt if system_prompt is not None else self.system_prompt,
                include_mcp_tools=include_mcp_tools,
                include_always_on_tools=include_always_on_tools,
            )
        )
        step_cost = compute_cost_usd(self.spec.llm, in_tok, out_tok)
        self.total_input_tokens += in_tok
        self.total_output_tokens += out_tok
        self.total_cost_usd = round(self.total_cost_usd + step_cost, 6)
        check_run_budget(self.spec.llm, self.total_cost_usd)
        return out


@dataclass
class RunResult:
    status: str  # "ok" | "dry_run" | "skipped" | "error"
    agent: str
    started_at: str
    finished_at: str
    duration_ms: int
    rules_sha256: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    output: Any = None
    trace_file: str | None = None
    error_class: str | None = None
    error: str | None = None


def classify_error(exc: Exception) -> str:
    """Classify runtime errors so callers/retry-guards never loop on 401/403 or budget caps."""
    if isinstance(exc, BudgetExceededError):
        return "budget_exceeded"
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return "timeout"
    msg = str(exc).lower()
    if "401" in msg or "403" in msg or "unauthorized" in msg or "forbidden" in msg:
        return "auth_error"
    if "usage" in type(exc).__name__.lower() or "limit" in msg or "budget" in msg:
        return "budget_exceeded"
    return "error"


def validate_structured_output(data: Any, schema_dict: dict[str, Any]) -> dict[str, Any]:
    """Validate structured dict output against JSON Schema (uses jsonschema if available, plus basic check)."""
    if isinstance(data, str):
        data = json.loads(data)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object matching schema, got {type(data).__name__}")
    try:
        import jsonschema

        jsonschema.validate(instance=data, schema=schema_dict)
    except ImportError:
        for req_key in schema_dict.get("required", []):
            if req_key not in data:
                raise ValueError(f"Structured output missing required field {req_key!r}")
        props = schema_dict.get("properties", {})
        for k, p_spec in props.items():
            if k in data and "enum" in p_spec and data[k] not in p_spec["enum"]:
                raise ValueError(
                    f"Field {k!r}={data[k]!r} not in allowed enum {p_spec['enum']}"
                )
    return data


def assemble_prompt_and_rules(agent_dir: Path, spec: AgentSpec) -> tuple[str, str]:
    """Read prompt.md + sorted rules/*.md and compute deterministic SHA-256 provenance."""
    parts: list[str] = []
    hasher = hashlib.sha256()

    prompt_path = agent_dir / spec.prompt_file
    if prompt_path.is_file():
        prompt_text = prompt_path.read_text(encoding="utf-8")
        parts.append(prompt_text)
        hasher.update(prompt_text.encode("utf-8"))

    if spec.rules_dir:
        rules_path = agent_dir / spec.rules_dir
        if rules_path.is_dir():
            for md_file in sorted(rules_path.glob("*.md")):
                content = md_file.read_text(encoding="utf-8")
                parts.append(f"\n\n<!-- rule: {md_file.name} -->\n{content}")
                hasher.update(md_file.name.encode("utf-8"))
                hasher.update(content.encode("utf-8"))

    return "\n".join(parts), hasher.hexdigest()[:16]


def load_graph_entrypoint(agent_dir: Path, entrypoint: str) -> Callable[[RunContext], Any]:
    """Dynamically import '<file.py>:<callable>' from inside agent_dir."""
    rel_file, func_name = entrypoint.split(":", 1)
    file_path = (agent_dir / rel_file).resolve()
    if agent_dir.resolve() not in file_path.parents or not file_path.is_file():
        raise ValueError(f"Entrypoint file {rel_file!r} must exist inside {agent_dir}")

    module_name = f"gt_agent_plugin_{agent_dir.name.replace('-', '_')}_{file_path.stem}"
    spec_obj = importlib.util.spec_from_file_location(module_name, file_path)
    if spec_obj is None or spec_obj.loader is None:
        raise ImportError(f"Cannot load module from {file_path}")

    module = importlib.util.module_from_spec(spec_obj)
    sys.modules[module_name] = module
    spec_obj.loader.exec_module(module)

    fn = getattr(module, func_name, None)
    if not callable(fn):
        raise TypeError(f"Entrypoint {entrypoint!r} is not callable")
    return fn


def _register_always_on_tools(agent: Any, ctx: RunContext) -> None:
    """Attach safe built-in Memory, Timer, Outbox, Approval and A2A tools to Pydantic AI agent."""
    if ctx.memory is not None:
        mem = ctx.memory

        @agent.tool_plain
        def memory_list() -> list[str]:
            """List persistent markdown files in /data/memory/."""
            return mem.list_files()

        @agent.tool_plain
        def memory_read(name: str) -> str:
            """Read a persistent markdown memory file by relative name (e.g. 'notes.md')."""
            return mem.read(name) or ""

        @agent.tool_plain
        def memory_write(name: str, content: str) -> str:
            """Write a persistent markdown memory file (enforces size limits)."""
            n = mem.write(name, content)
            return f"saved {name} ({n} chars)"

        @agent.tool_plain
        def memory_append(name: str, text: str) -> str:
            """Append a dated note to an existing or new markdown memory file."""
            n = mem.append(name, text)
            return f"appended {name} (total {n} chars)"

        @agent.tool_plain
        def memory_delete(name: str) -> str:
            """Delete an obsolete markdown memory file to free space and prevent stale context."""
            deleted = mem.delete(name)
            return f"deleted {name}" if deleted else f"not_found {name}"

    if ctx.store is not None:
        store = ctx.store
        agent_name = ctx.spec.name

        @agent.tool_plain
        def schedule_followup(delay_seconds: int, reason: str) -> str:
            """Schedule a self-wakeup timer to check back later without burning tokens."""
            tid = store.schedule_timer(
                agent_name,
                delay_seconds=max(10, int(delay_seconds)),
                reason=reason,
            )
            return f"timer_scheduled:{tid}"

        @agent.tool_plain
        def request_approval(action_name: str, action_args_json: str, reason: str) -> str:
            """Defer a high-risk action until a human approves it via /approvals/<id>."""
            args = json.loads(action_args_json) if action_args_json else {}
            aid = store.request_approval(agent_name, action_name, args, reason)
            return f"approval_pending:{aid}"

        @agent.tool_plain
        def outbox_enqueue(
            channel: str,
            target: str,
            text: str,
            idempotency_key: str = "",
            priority: str = "normal",
        ) -> str:
            """Queue an outgoing message for reliable delivery with idempotency & quiet-hours."""
            oid = store.enqueue_outbox(
                agent_name,
                channel,
                target,
                {"text": text, "priority": priority},
                idempotency_key=idempotency_key or None,
            )
            return f"outbox_queued:{oid}" if oid else "outbox_deduplicated"

    if ctx.a2a is not None and ctx.spec.always_on.allowed_peer_agents:
        a2a_client = ctx.a2a

        @agent.tool_plain
        def delegate_to_agent(peer_agent: str, task_json: str) -> str:
            """Delegate a subtask to a whitelisted peer agent container via durable A2A outbox."""
            task_data = json.loads(task_json) if task_json else {}
            corr_id, oid = a2a_client.delegate(peer_agent, task_data)
            return f"delegated:{peer_agent}:corr={corr_id}:outbox={oid}"


async def _execute_pydantic_ai_step_async(
    ctx: RunContext,
    *,
    user_prompt: str,
    output_type: Any = str,
    system_prompt: str,
    include_mcp_tools: bool = True,
    include_always_on_tools: bool = True,
) -> tuple[Any, int, int]:
    """Execute one bounded Pydantic AI step with compaction, tracing, and hard limits."""
    import httpx
    from pydantic_ai import Agent
    from pydantic_ai.models.openai import OpenAIModel
    from pydantic_ai.providers.openai import OpenAIProvider
    from pydantic_ai.settings import ModelSettings
    from pydantic_ai.usage import UsageLimits

    limits = ctx.spec.llm.limits
    api_key = ctx.secrets.get(ctx.spec.llm.api_key_secret, required=True)

    def _trace_tool(
        srv: str, tool: str, args: dict[str, Any], dur_ms: int, orig_chars: int, was_trunc: bool
    ) -> None:
        RunTracer.append_event(
            ctx.trace_file,
            "tool_call",
            server=srv,
            tool=tool,
            args_preview=json.dumps(args, ensure_ascii=False)[:300],
            duration_ms=dur_ms,
            orig_chars=orig_chars,
            truncated=was_trunc,
        )

    http_client = httpx.AsyncClient(
        timeout=httpx.Timeout(
            connect=15.0,
            read=min(300.0, float(limits.timeout_s)),
            write=30.0,
            pool=15.0,
        )
    )
    try:
        provider = OpenAIProvider(
            base_url=ctx.spec.llm.base_url,
            api_key=api_key,
            http_client=http_client,
        )
        model = OpenAIModel(ctx.spec.llm.model, provider=provider)

        toolsets = (
            build_pydantic_ai_toolsets(
                ctx.mcp_servers,
                max_tool_result_chars=limits.max_tool_result_chars,
                on_tool_trace=_trace_tool,
            )
            if (include_mcp_tools and ctx.mcp_servers)
            else []
        )
        compactor = build_compacting_history_processor(
            max_context_chars=limits.max_context_chars,
            keep_recent_messages=limits.keep_recent_messages,
        )

        agent = Agent(
            model=model,
            system_prompt=system_prompt,
            output_type=output_type,
            output_retries=limits.output_retries,
            toolsets=toolsets,
            history_processors=[compactor],
            model_settings=ModelSettings(max_tokens=limits.max_output_tokens),
        )
        if include_always_on_tools:
            _register_always_on_tools(agent, ctx)

        usage_limits = UsageLimits(
            request_limit=limits.max_requests,
            total_tokens_limit=limits.max_total_tokens,
            tool_calls_limit=limits.max_tool_calls,
        )
        result = await asyncio.wait_for(
            agent.run(user_prompt, usage_limits=usage_limits),
            timeout=float(limits.timeout_s),
        )
        usage = result.usage()
        in_tok = int(getattr(usage, "request_tokens", 0) or getattr(usage, "input_tokens", 0) or 0)
        out_tok = int(
            getattr(usage, "response_tokens", 0) or getattr(usage, "output_tokens", 0) or 0
        )
        return result.output, in_tok, out_tok
    finally:
        await http_client.aclose()


async def _run_declarative_pydantic_ai_async(ctx: RunContext) -> tuple[Any, int, int]:
    """Execute a declarative agent with structured output, compaction, tracing, and hard limits."""
    try:
        from pydantic_ai import StructuredDict
    except ImportError:  # pragma: no cover
        from pydantic_ai.output import StructuredDict  # type: ignore

    output_type: Any = (
        StructuredDict(ctx.output_schema) if ctx.output_schema is not None else str
    )
    event_envelope: dict[str, Any] = {
        "event_kind": ctx.event.kind if ctx.event else "manual",
        "thread_id": ctx.event.thread_id if ctx.event else None,
        "payload": ctx.payload,
    }
    if ctx.thread_history:
        event_envelope["thread_history"] = ctx.thread_history

    out_data, in_tok, out_tok = await _execute_pydantic_ai_step_async(
        ctx,
        user_prompt=json.dumps(event_envelope, ensure_ascii=False),
        output_type=output_type,
        system_prompt=ctx.system_prompt,
        include_mcp_tools=True,
        include_always_on_tools=True,
    )
    if ctx.output_schema is not None:
        out_data = validate_structured_output(out_data, ctx.output_schema)
    return out_data, in_tok, out_tok


def execute_once(
    agent_dir: Path,
    spec: AgentSpec,
    secrets: SecretStore,
    *,
    dry_run: bool = False,
    payload: dict[str, Any] | None = None,
    event: InboxEvent | None = None,
    store: AlwaysOnStore | None = None,
    memory: AgentMemory | None = None,
    attachments: AttachmentProcessor | None = None,
    checkpoints: CheckpointStore | None = None,
    tracer: RunTracer | None = None,
    spent_today_usd: float = 0.0,
) -> RunResult:
    """Run one cycle of the agent with full v0.5 safeguards, cost metering, and JSONL tracing."""
    t0 = time.monotonic()
    started = datetime.now(timezone.utc).isoformat()
    system_prompt, rules_sha = assemble_prompt_and_rules(agent_dir, spec)
    if memory is not None:
        memory.prune_expired()
        system_prompt = f"{system_prompt}\n\n{memory.prompt_section()}"

    output_schema: dict[str, Any] | None = None
    if spec.schema_file:
        schema_path = agent_dir / spec.schema_file
        if schema_path.is_file():
            output_schema = json.loads(schema_path.read_text(encoding="utf-8"))

    effective_dry_run = dry_run or (not spec.mode_live)
    mcp_servers = resolve_mcp_servers(
        spec, secrets, allow_missing_secrets=effective_dry_run
    )

    eff_payload = payload if payload is not None else (event.payload if event else {})
    thread_id = (event.thread_id if event else None) or (
        str(eff_payload["thread_id"]) if eff_payload.get("thread_id") else None
    )
    thread_history = (
        store.get_thread_history(spec.name, thread_id, limit=spec.always_on.max_thread_messages)
        if (store is not None and thread_id)
        else []
    )
    a2a_client = A2AClient(spec, store) if store is not None else None
    trace_file = tracer.new_run_file() if (tracer is not None and spec.always_on.trace_enabled) else None

    RunTracer.append_event(
        trace_file,
        "run_start",
        agent=spec.name,
        event_kind=event.kind if event else "manual",
        thread_id=thread_id,
        rules_sha256=rules_sha,
        dry_run=effective_dry_run,
        payload=eff_payload,
    )

    ctx = RunContext(
        agent_dir=agent_dir,
        spec=spec,
        secrets=secrets,
        mcp_servers=mcp_servers,
        system_prompt=system_prompt,
        rules_sha256=rules_sha,
        dry_run=effective_dry_run,
        payload=eff_payload,
        event=event,
        store=store,
        memory=memory,
        attachments=attachments,
        checkpoints=checkpoints,
        a2a=a2a_client,
        trace_file=trace_file,
        thread_history=thread_history,
        output_schema=output_schema,
    )

    try:
        if not effective_dry_run:
            check_daily_budget(spec.llm, spent_today_usd)

        in_tok = 0
        out_tok = 0
        if spec.runtime.kind == "graph":
            assert spec.runtime.entrypoint is not None
            entry_fn = load_graph_entrypoint(agent_dir, spec.runtime.entrypoint)
            output = entry_fn(ctx)
            in_tok = ctx.total_input_tokens
            out_tok = ctx.total_output_tokens
            status = "dry_run" if effective_dry_run else "ok"
        else:
            if effective_dry_run:
                output = {
                    "dry_run": True,
                    "agent": spec.name,
                    "event_kind": event.kind if event else "manual",
                    "thread_id": thread_id,
                    "model": spec.llm.model,
                    "prompt_chars": len(system_prompt),
                    "has_output_schema": output_schema is not None,
                    "mcp_servers": [s.name for s in mcp_servers],
                    "allowed_tools_count": sum(len(s.allowed_tools) for s in mcp_servers),
                    "memory_files": memory.list_files() if memory else [],
                }
                status = "dry_run"
            else:
                output, in_tok, out_tok = asyncio.run(_run_declarative_pydantic_ai_async(ctx))
                status = "ok"

        cost_usd = compute_cost_usd(spec.llm, in_tok, out_tok)
        if not effective_dry_run:
            check_run_budget(spec.llm, cost_usd)

        if store is not None and thread_id and status == "ok":
            store.append_thread_message(
                spec.name,
                thread_id,
                "user",
                json.dumps(eff_payload, ensure_ascii=False)[:4000],
                max_keep=spec.always_on.max_thread_messages,
            )
            store.append_thread_message(
                spec.name,
                thread_id,
                "assistant",
                json.dumps(output, ensure_ascii=False, default=str)[:4000],
                max_keep=spec.always_on.max_thread_messages,
            )

        dur_ms = int((time.monotonic() - t0) * 1000)
        RunTracer.append_event(
            trace_file,
            "run_end",
            status=status,
            duration_ms=dur_ms,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=cost_usd,
            output=output,
        )
        return RunResult(
            status=status,
            agent=spec.name,
            started_at=started,
            finished_at=datetime.now(timezone.utc).isoformat(),
            duration_ms=dur_ms,
            rules_sha256=rules_sha,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=cost_usd,
            output=output,
            trace_file=str(trace_file) if trace_file else None,
        )
    except Exception as exc:
        dur_ms = int((time.monotonic() - t0) * 1000)
        err_cls = classify_error(exc)
        err_str = f"{type(exc).__name__}: {exc}"
        RunTracer.append_event(
            trace_file,
            "run_end",
            status="error",
            duration_ms=dur_ms,
            error_class=err_cls,
            error=err_str,
        )
        return RunResult(
            status="error",
            agent=spec.name,
            started_at=started,
            finished_at=datetime.now(timezone.utc).isoformat(),
            duration_ms=dur_ms,
            rules_sha256=rules_sha,
            trace_file=str(trace_file) if trace_file else None,
            error_class=err_cls,
            error=err_str,
        )
