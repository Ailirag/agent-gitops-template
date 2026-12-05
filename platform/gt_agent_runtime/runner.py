"""Universal v0.5 always-on container runner:
Inbox + Timers + OutboxDispatcher + Approvals + Memory + Checkpoints + Tracing + Circuit Breaker.
"""

from __future__ import annotations

import json
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .attachments import AttachmentProcessor
from .checkpoint import CheckpointStore
from .engine import execute_once
from .ledger import RunLedger
from .memory import AgentMemory
from .outbox import OutboxDispatcher
from .schema import AgentSpec
from .secrets import SecretStore
from .state import AlwaysOnStore, InboxEvent
from .trace import RunTracer


def _log_event(event: str, **fields: Any) -> None:
    record = {"ts": datetime.now(timezone.utc).isoformat(), "event": event, **fields}
    print(json.dumps(record, ensure_ascii=False), file=sys.stdout, flush=True)


class AgentServiceRunner:
    """Inbox-driven single-worker runner with Outbox delivery, Circuit Breaker, and idle-drain."""

    def __init__(
        self,
        agent_dir: Path,
        spec: AgentSpec,
        secrets: SecretStore,
        *,
        port: int = 8080,
        ledger: RunLedger | None = None,
        store: AlwaysOnStore | None = None,
        memory: AgentMemory | None = None,
        outbox_dispatcher: OutboxDispatcher | None = None,
    ) -> None:
        self.agent_dir = agent_dir
        self.spec = spec
        self.secrets = secrets
        self.port = port
        self.ledger = ledger or RunLedger()
        self.store = store or AlwaysOnStore(self.ledger.db_path)
        data_root = self.ledger.db_path.parent

        if memory is not None:
            self.memory: AgentMemory | None = memory
        elif spec.always_on.memory_enabled:
            self.memory = AgentMemory(
                data_root / "memory",
                max_file_chars=spec.always_on.memory_max_file_chars,
                max_total_chars=spec.always_on.memory_max_total_chars,
                ephemeral_ttl_days=spec.always_on.memory_ephemeral_ttl_days,
                ephemeral_prefixes=spec.always_on.memory_ephemeral_prefixes,
            )
        else:
            self.memory = None

        self.attachments = AttachmentProcessor(
            data_root / "attachments",
            max_files=spec.attachments.max_files,
            max_file_mb=spec.attachments.max_file_mb,
            max_image_side=spec.attachments.max_image_side,
            keep_days=spec.attachments.keep_days,
        )
        self.checkpoints = CheckpointStore(self.ledger.db_path, agent_name=spec.name)
        self.tracer = RunTracer(
            data_root / "traces",
            agent_name=spec.name,
            keep_days=spec.always_on.trace_keep_days,
        )
        self.outbox_dispatcher = outbox_dispatcher or OutboxDispatcher(
            self.store, spec.outbox, secrets
        )

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._run_lock = threading.Lock()
        self._busy = False
        self._circuit_open_until: float = 0.0
        self._circuit_reason: str | None = None
        self._last_housekeeping: float = 0.0
        self._last_result: dict[str, Any] | None = None
        self._started_at = datetime.now(timezone.utc).isoformat()

    def is_circuit_open(self) -> bool:
        if self._circuit_open_until <= 0.0:
            return False
        if time.monotonic() >= self._circuit_open_until:
            self._circuit_open_until = 0.0
            self._circuit_reason = None
            _log_event("circuit_breaker_closed", agent=self.spec.name)
            return False
        return True

    def reset_circuit(self) -> None:
        self._circuit_open_until = 0.0
        self._circuit_reason = None
        _log_event("circuit_breaker_reset", agent=self.spec.name)
        self._wake_event.set()

    def _trip_circuit(self, reason: str) -> None:
        cooldown = self.spec.always_on.circuit_breaker_cooldown_s
        self._circuit_open_until = time.monotonic() + cooldown
        self._circuit_reason = reason
        _log_event(
            "circuit_breaker_opened",
            agent=self.spec.name,
            reason=reason,
            cooldown_s=cooldown,
        )
        if self.spec.always_on.alert_channel and self.spec.always_on.alert_target:
            bucket = datetime.now(timezone.utc).strftime("%Y%m%d%H")
            self.store.enqueue_outbox(
                self.spec.name,
                self.spec.always_on.alert_channel,
                self.spec.always_on.alert_target,
                {
                    "priority": "critical",
                    "text": f"[GT-AGENT ALERT] {self.spec.name}: circuit breaker opened ({reason})",
                },
                idempotency_key=f"cb:{self.spec.name}:{bucket}:{reason[:40]}",
            )

    def request_shutdown(self, *_args: Any) -> None:
        if not self._stop_event.is_set():
            _log_event("shutdown_requested", agent=self.spec.name, busy=self._busy)
            self._stop_event.set()
            self._wake_event.set()

    def _process_event(self, event: InboxEvent) -> dict[str, Any]:
        with self._run_lock:
            self._busy = True
            try:
                spent_today = self.ledger.daily_cost_usd(self.spec.name)
                res = execute_once(
                    self.agent_dir,
                    self.spec,
                    self.secrets,
                    payload=event.payload,
                    event=event,
                    store=self.store,
                    memory=self.memory,
                    attachments=self.attachments,
                    checkpoints=self.checkpoints,
                    tracer=self.tracer,
                    spent_today_usd=spent_today,
                )
                self.ledger.record(
                    agent=res.agent,
                    status=res.status,
                    started_at=res.started_at,
                    finished_at=res.finished_at,
                    duration_ms=res.duration_ms,
                    rules_sha256=res.rules_sha256,
                    input_tokens=res.input_tokens,
                    output_tokens=res.output_tokens,
                    cost_usd=res.cost_usd,
                    error_class=res.error_class,
                    error=res.error,
                )
                if res.status == "error":
                    no_retry = res.error_class in ("auth_error", "budget_exceeded")
                    can_retry = (
                        not no_retry and event.attempts <= self.spec.always_on.max_event_retries
                    )
                    self.store.fail_event(
                        event.id,
                        res.error or "error",
                        retry_delay_s=self.spec.always_on.retry_backoff_s if can_retry else None,
                    )
                    consec = self.ledger.consecutive_failures(self.spec.name)
                    if res.error_class in ("auth_error", "budget_exceeded"):
                        self._trip_circuit(f"{res.error_class}: {res.error}")
                    elif consec >= self.spec.always_on.circuit_breaker_failures:
                        self._trip_circuit(f"consecutive_failures={consec}")
                else:
                    self.store.ack_event(event.id)

                self._last_result = {
                    "event_id": event.id,
                    "event_kind": event.kind,
                    "thread_id": event.thread_id,
                    "status": res.status,
                    "started_at": res.started_at,
                    "finished_at": res.finished_at,
                    "duration_ms": res.duration_ms,
                    "cost_usd": res.cost_usd,
                    "rules_sha256": res.rules_sha256,
                    "trace_file": res.trace_file,
                    "error_class": res.error_class,
                    "error": res.error,
                }
                _log_event(
                    "run_completed",
                    agent=res.agent,
                    event_id=event.id,
                    event_kind=event.kind,
                    thread_id=event.thread_id,
                    status=res.status,
                    duration_ms=res.duration_ms,
                    cost_usd=res.cost_usd,
                    rules_sha256=res.rules_sha256,
                    input_tokens=res.input_tokens,
                    output_tokens=res.output_tokens,
                    error_class=res.error_class,
                )
                return self._last_result
            finally:
                self._busy = False

    def _run_periodic_housekeeping(self) -> None:
        now_m = time.monotonic()
        if now_m - self._last_housekeeping < 3600.0:
            return
        self._last_housekeeping = now_m
        self.attachments.prune_expired()
        self.tracer.prune_expired()
        if self.memory is not None:
            self.memory.prune_expired()

    def _start_schedule_producer(self) -> threading.Thread | None:
        mode = self.spec.runtime.mode
        if mode == "webhook":
            return None

        def _produce() -> None:
            if mode == "watcher":
                interval = self.spec.runtime.poll_interval_s
                while not self._stop_event.is_set():
                    self.store.enqueue_event(
                        self.spec.name, "watch", {}, dedupe_key=f"watch:{self.spec.name}"
                    )
                    self._wake_event.set()
                    self._stop_event.wait(timeout=interval)
            elif mode == "schedule":
                from croniter import croniter

                assert self.spec.runtime.schedule is not None
                itr = croniter(self.spec.runtime.schedule, datetime.now(timezone.utc))
                while not self._stop_event.is_set():
                    next_dt = itr.get_next(datetime)
                    wait_s = max(0.0, (next_dt - datetime.now(timezone.utc)).total_seconds())
                    if self._stop_event.wait(timeout=wait_s):
                        break
                    self.store.enqueue_event(
                        self.spec.name, "schedule", {}, dedupe_key=f"schedule:{self.spec.name}"
                    )
                    self._wake_event.set()

        t = threading.Thread(target=_produce, name="gt-event-producer", daemon=True)
        t.start()
        return t

    def _start_http_server(self) -> ThreadingHTTPServer:
        runner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def _send_json(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path == "/healthz":
                    counts = runner.store.stats(runner.spec.name)
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "agent": runner.spec.name,
                            "mode": runner.spec.runtime.mode,
                            "busy": runner._busy,
                            "draining": runner._stop_event.is_set(),
                            "circuit_open": runner.is_circuit_open(),
                            "circuit_reason": runner._circuit_reason,
                            "daily_cost_usd": runner.ledger.daily_cost_usd(runner.spec.name),
                            "started_at": runner._started_at,
                            "consecutive_failures": runner.ledger.consecutive_failures(
                                runner.spec.name
                            ),
                            **counts,
                            "last_result": runner._last_result,
                        },
                    )
                    return
                self._send_json(404, {"error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if runner._stop_event.is_set():
                    self._send_json(503, {"error": "draining"})
                    return

                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8") or "{}")
                except json.JSONDecodeError:
                    self._send_json(400, {"error": "invalid_json"})
                    return

                if parsed.path == "/circuit/reset":
                    runner.reset_circuit()
                    self._send_json(200, {"ok": True, "circuit_open": False})
                    return

                if parsed.path == "/run":
                    qs = parse_qs(parsed.query)
                    dedupe = body.pop("_dedupe_key", None) if isinstance(body, dict) else None
                    thread_id = body.get("thread_id") if isinstance(body, dict) else None
                    kind = "a2a" if (isinstance(body, dict) and body.get("from_agent")) else "webhook"
                    eid = runner.store.enqueue_event(
                        runner.spec.name,
                        kind,
                        body,
                        dedupe_key=dedupe,
                        thread_id=str(thread_id) if thread_id else None,
                        coalesce_window_s=(
                            0 if qs.get("sync") == ["1"] else runner.spec.always_on.coalesce_window_s
                        ),
                    )
                    runner._wake_event.set()
                    if qs.get("sync") == ["1"] and eid is not None and not runner.is_circuit_open():
                        ev = runner.store.claim_next_event(runner.spec.name)
                        if ev is not None:
                            res = runner._process_event(ev)
                            runner.outbox_dispatcher.dispatch_due(runner.spec.name)
                            self._send_json(200 if res.get("status") != "error" else 500, res)
                            return
                    self._send_json(
                        202,
                        {"accepted": True, "event_id": eid, "deduplicated": eid is None},
                    )
                    return

                if parsed.path.startswith("/approvals/"):
                    raw_id = parsed.path.split("/approvals/", 1)[1].strip("/")
                    if not raw_id.isdigit():
                        self._send_json(400, {"error": "invalid_approval_id"})
                        return
                    try:
                        req = runner.store.resolve_approval(
                            int(raw_id),
                            decision=str(body.get("decision", "")),
                            decided_by=str(body.get("decided_by", "unknown")),
                            comment=str(body.get("comment", "")),
                        )
                        runner._wake_event.set()
                        self._send_json(
                            200,
                            {
                                "approval_id": req.id,
                                "status": req.status,
                                "decided_by": req.decided_by,
                            },
                        )
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                self._send_json(404, {"error": "not_found"})

        server = ThreadingHTTPServer(("0.0.0.0", self.port), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server

    def serve_forever(self) -> None:
        signal.signal(signal.SIGTERM, self.request_shutdown)
        signal.signal(signal.SIGINT, self.request_shutdown)

        recovered = self.store.recover_stale_processing(self.spec.name)
        _log_event(
            "agent_started",
            agent=self.spec.name,
            kind=self.spec.runtime.kind,
            mode=self.spec.runtime.mode,
            mode_live=self.spec.mode_live,
            ledger=str(self.ledger.db_path),
            memory_enabled=self.memory is not None,
            recovered_events=recovered,
        )
        server = self._start_http_server()
        self._start_schedule_producer()
        try:
            while not self._stop_event.is_set():
                self._run_periodic_housekeeping()

                # 1. Promote any due self-scheduled timers into EventInbox
                promoted = self.store.promote_due_timers(self.spec.name)
                if promoted:
                    _log_event("timers_promoted", agent=self.spec.name, count=promoted)

                # 2. Always dispatch due Outbox items (including circuit-breaker alerts)
                out_stats = self.outbox_dispatcher.dispatch_due(self.spec.name)
                if out_stats["sent"] or out_stats["failed"]:
                    _log_event("outbox_dispatched", agent=self.spec.name, **out_stats)

                # 3. Drain EventInbox sequentially unless circuit breaker is open
                if not self.is_circuit_open():
                    ev = self.store.claim_next_event(self.spec.name)
                    if ev is not None:
                        self._process_event(ev)
                        continue

                # 4. Sleep until woken by producer/webhook/approval or 1s tick
                self._wake_event.wait(timeout=1.0)
                self._wake_event.clear()
        finally:
            deadline = time.monotonic() + self.spec.runtime.drain_timeout_s
            while self._busy and time.monotonic() < deadline:
                time.sleep(0.5)
            server.shutdown()
            server.server_close()
            _log_event("shutdown_complete", agent=self.spec.name)
