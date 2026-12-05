"""Offline tests for v0.3 Always-On primitives: Inbox, Timers, Outbox, Approvals, Memory & Runner."""

from __future__ import annotations

import json
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "platform"))

from gt_agent_runtime.engine import execute_once  # noqa: E402
from gt_agent_runtime.ledger import RunLedger  # noqa: E402
from gt_agent_runtime.memory import AgentMemory  # noqa: E402
from gt_agent_runtime.runner import AgentServiceRunner  # noqa: E402
from gt_agent_runtime.schema import load_and_validate_agent  # noqa: E402
from gt_agent_runtime.secrets import SecretStore  # noqa: E402
from gt_agent_runtime.state import AlwaysOnStore  # noqa: E402


def test_inbox_dedupe_claim_ack_fail_and_crash_recovery(tmp_path: Path) -> None:
    store = AlwaysOnStore(tmp_path / "ledger.db")

    e1 = store.enqueue_event("a1", "webhook", {"k": 1}, dedupe_key="ONE-100")
    e2 = store.enqueue_event("a1", "webhook", {"k": 2}, dedupe_key="ONE-100")
    assert e1 is not None
    assert e2 is None  # deduplicated while pending

    claimed = store.claim_next_event("a1")
    assert claimed is not None and claimed.id == e1 and claimed.attempts == 1

    # Simulate unclean crash while 'processing' -> recover_stale_processing re-queues it
    assert store.recover_stale_processing("a1") == 1
    claimed2 = store.claim_next_event("a1")
    assert claimed2 is not None and claimed2.id == e1 and claimed2.attempts == 2

    store.ack_event(e1)
    assert store.claim_next_event("a1") is None

    # After ack, same dedupe_key can be enqueued again for a future event
    e3 = store.enqueue_event("a1", "webhook", {"k": 3}, dedupe_key="ONE-100")
    assert e3 is not None and e3 != e1


def test_timers_promote_due_into_inbox(tmp_path: Path) -> None:
    store = AlwaysOnStore(tmp_path / "ledger.db")
    past = datetime.now(timezone.utc) - timedelta(seconds=5)
    future = datetime.now(timezone.utc) + timedelta(hours=1)

    t1 = store.schedule_timer("a1", run_at=past, reason="check_build", payload={"job": 42})
    t2 = store.schedule_timer("a1", run_at=future, reason="later")
    assert t1 is not None and t2 is not None

    assert store.promote_due_timers("a1") == 1
    assert store.stats("a1")["timers_pending"] == 1
    assert store.stats("a1")["inbox_pending"] == 1

    ev = store.claim_next_event("a1")
    assert ev is not None
    assert ev.kind == "timer"
    assert ev.payload["job"] == 42
    assert ev.payload["_timer_reason"] == "check_build"


def test_outbox_idempotency_and_permanent_failure(tmp_path: Path) -> None:
    store = AlwaysOnStore(tmp_path / "ledger.db")
    o1 = store.enqueue_outbox("a1", "tracker", "ONE-1", {"text": "hi"}, idempotency_key="one1:v1")
    o2 = store.enqueue_outbox("a1", "tracker", "ONE-1", {"text": "hi"}, idempotency_key="one1:v1")
    assert o1 is not None and o2 is None

    items = store.claim_due_outbox("a1")
    assert len(items) == 1 and items[0].id == o1
    store.mark_outbox_failed(o1, "HTTP 401 Unauthorized", permanent=True)
    assert store.claim_due_outbox("a1") == []


def test_deferred_approval_pause_and_resume_via_inbox(tmp_path: Path) -> None:
    store = AlwaysOnStore(tmp_path / "ledger.db")
    aid = store.request_approval(
        "a1",
        "publish_release",
        {"version": "UT_430"},
        "Confirm production Wiki publication",
        session_state={"step": "ready_to_publish"},
    )
    assert store.stats("a1")["approvals_pending"] == 1

    resolved = store.resolve_approval(aid, decision="approved", decided_by="maintainer", comment="LGTM")
    assert resolved.status == "approved"
    assert store.stats("a1")["approvals_pending"] == 0

    ev = store.claim_next_event("a1")
    assert ev is not None
    assert ev.kind == "approval_resolved"
    assert ev.payload["approval_id"] == aid
    assert ev.payload["decision"] == "approved"
    assert ev.payload["session_state"] == {"step": "ready_to_publish"}


def test_agent_memory_sandbox_and_size_caps(tmp_path: Path) -> None:
    audit_events: list[dict[str, object]] = []
    mem = AgentMemory(
        tmp_path / "memory",
        max_file_chars=100,
        max_total_chars=120,
        ephemeral_ttl_days=7,
        ephemeral_prefixes=("tmp/", "tasks/"),
        audit_sink=audit_events.append,
    )

    # Path traversal and non-md files rejected
    with pytest.raises(ValueError):
        mem.write("../escape.md", "nope")
    with pytest.raises(ValueError):
        mem.write("secret.env", "nope")

    # Size cap enforced
    with pytest.raises(ValueError, match="max_file_chars"):
        mem.write("big.md", "X" * 101)

    mem.write("notes.md", "# Sprint Notes\nCheck ONE-123")
    mem.append("notes.md", "Follow up tomorrow")
    assert "Follow up tomorrow" in (mem.read("notes.md") or "")

    section = mem.prompt_section()
    assert "UNTRUSTED WORKING NOTES" in section
    assert "notes.md" in section and "updated:" in section and "chars)" in section

    # Total memory cap enforced
    with pytest.raises(ValueError, match="max_total_chars"):
        mem.write("second.md", "Y" * 100)

    # Delete frees space and emits audit event
    assert mem.delete("notes.md") is True
    assert mem.delete("notes.md") is False
    assert mem.total_chars() == 0

    # Ephemeral TTL auto-pruning removes old tasks/*.md while keeping permanent facts.md
    mem.write("facts.md", "# Team Facts")
    mem.write("tasks/old.md", "# Old Task")
    mem.write("tasks/fresh.md", "# Fresh Task")
    import os, time as _time

    old_mtime = _time.time() - (10 * 86400)
    os.utime(tmp_path / "memory" / "tasks" / "old.md", (old_mtime, old_mtime))
    os.utime(tmp_path / "memory" / "facts.md", (old_mtime, old_mtime))

    removed = mem.prune_expired()
    assert removed == ["tasks/old.md"]
    assert mem.list_files() == ["facts.md", "tasks/fresh.md"]

    actions = [e["action"] for e in audit_events]
    assert "write" in actions and "append" in actions and "delete" in actions and "prune_ttl" in actions


def test_stateless_default_has_memory_disabled() -> None:
    spec = load_and_validate_agent(REPO_ROOT / "agents" / "bug-triage-demo")
    assert spec.always_on.memory_enabled is False


def test_runner_http_webhook_approval_and_healthz(tmp_path: Path) -> None:
    agent_dir = REPO_ROOT / "agents" / "bug-triage-demo"
    spec = load_and_validate_agent(agent_dir)
    ledger = RunLedger(tmp_path / "ledger.db")
    store = AlwaysOnStore(ledger.db_path)
    memory = AgentMemory(tmp_path / "memory")
    memory.write("context.md", "# Active Context\nMonitoring ONE queue")

    runner = AgentServiceRunner(
        agent_dir,
        spec,
        SecretStore({}),
        port=0,
        ledger=ledger,
        store=store,
        memory=memory,
    )
    server = runner._start_http_server()
    port = server.server_address[1]
    try:
        # 1. Enqueue webhook event via POST /run -> 202 Accepted (non-blocking)
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/run",
            data=json.dumps({"issue": "ONE-999", "_dedupe_key": "one-999"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 202
            body = json.loads(resp.read().decode())
            assert body["accepted"] is True and body["event_id"] is not None

        # 2. Create pending approval and resolve via POST /approvals/<id>
        aid = store.request_approval(spec.name, "transition", {"to": "done"}, "Need sign-off")
        req_app = urllib.request.Request(
            f"http://127.0.0.1:{port}/approvals/{aid}",
            data=json.dumps({"decision": "approved", "decided_by": "maintainer"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_app, timeout=5) as resp:
            assert resp.status == 200
            assert json.loads(resp.read().decode())["status"] == "approved"

        # 3. Check /healthz exposes inbox_pending=2 (webhook + approval_resolved)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as resp:
            hc = json.loads(resp.read().decode())
            assert hc["ok"] is True
            assert hc["inbox_pending"] == 2
            assert hc["approvals_pending"] == 0

        # 4. Execute one claimed event with memory index injected
        ev = store.claim_next_event(spec.name)
        assert ev is not None
        res = execute_once(agent_dir, spec, SecretStore({}), dry_run=True, event=ev, store=store, memory=memory)
        assert res.status == "dry_run"
        assert res.output["memory_files"] == ["context.md"]
    finally:
        server.shutdown()
        server.server_close()
