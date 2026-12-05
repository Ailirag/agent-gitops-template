"""Hybrid multi-phase agent example (prepare -> review -> verify -> publish) with SQLite checkpoints."""

from __future__ import annotations

from typing import Any

from gt_agent_runtime.engine import RunContext


def run_pipeline(ctx: RunContext) -> dict[str, Any]:
    """Entrypoint declared in agent.yaml as runtime.entrypoint: 'graph.py:run_pipeline'."""
    run_key = (
        f"ev:{ctx.event.id}"
        if ctx.event and ctx.event.id
        else str(ctx.payload.get("task_key", "demo"))
    )

    def _step(name: str, fn: Any) -> Any:
        if ctx.checkpoints is not None:
            return ctx.checkpoints.run_step(run_key, name, fn)
        return fn()

    # Phase 1: Deterministic preparation (memoized in SQLite if retry happens later)
    prep = _step("prepare_context", lambda: {"stage": "prepare_context", "ok": True})

    # Phase 2: Primary LLM review (memoized so network failure in Phase 3 never re-bills Phase 2)
    rev = _step("primary_review", lambda: {"stage": "primary_review", "findings": []})

    # Phase 3: Independent verifier
    ver = _step("verify_findings", lambda: {"stage": "verify_findings", "verified": rev["findings"]})

    # Phase 4: Deterministic publisher guarded by ctx.spec.guard / Outbox
    pub_stage = "publish_guarded" if not ctx.dry_run else "publish_dry_run"

    return {
        "agent": ctx.spec.name,
        "dry_run": ctx.dry_run,
        "phases": [prep["stage"], rev["stage"], ver["stage"], pub_stage],
        "rules_sha256": ctx.rules_sha256,
        "mcp_servers": [srv.name for srv in ctx.mcp_servers],
    }
