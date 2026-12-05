"""Durable always-on agent primitives backed by SQLite WAL (/data/ledger.db).

Implements:
- EventInbox with deduplication AND thread_id rapid-message coalescing.
- Conversational thread history (thread_messages).
- TimerStore (self-scheduled wakeups).
- Outbox (idempotent outgoing delivery queue + quiet-hours deferral).
- ApprovalStore (deferred tool calls / human-in-the-loop pause-and-resume).
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso(dt: datetime | None = None) -> str:
    return (dt or _utc_now()).isoformat()


@dataclass(frozen=True)
class InboxEvent:
    id: int
    agent: str
    kind: str  # "schedule" | "watch" | "webhook" | "timer" | "approval_resolved" | "a2a" | custom
    payload: dict[str, Any]
    dedupe_key: str | None
    created_at: str
    attempts: int
    thread_id: str | None = None


@dataclass(frozen=True)
class OutboxItem:
    id: int
    agent: str
    channel: str
    target: str
    body: dict[str, Any]
    idempotency_key: str | None
    attempts: int


@dataclass(frozen=True)
class ApprovalRequest:
    id: int
    agent: str
    action_name: str
    action_args: dict[str, Any]
    reason: str
    session_state: dict[str, Any]
    status: str  # "pending" | "approved" | "rejected"
    created_at: str
    decided_at: str | None = None
    decided_by: str | None = None


class AlwaysOnStore:
    """Unified SQLite WAL store for inbox, threads, timers, outbox, and deferred approvals."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS inbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    agent TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    thread_id TEXT,
                    payload_json TEXT NOT NULL,
                    dedupe_key TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    available_at TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    processed_at TEXT,
                    last_error TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_inbox_active_dedupe
                    ON inbox(agent, dedupe_key)
                    WHERE dedupe_key IS NOT NULL AND status IN ('pending', 'processing');
                CREATE INDEX IF NOT EXISTS idx_inbox_claim
                    ON inbox(agent, status, available_at, id);

                CREATE TABLE IF NOT EXISTS thread_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    agent TEXT NOT NULL,
                    thread_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_thread_messages_lookup
                    ON thread_messages(agent, thread_id, id DESC);

                CREATE TABLE IF NOT EXISTS timers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    agent TEXT NOT NULL,
                    run_at TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    dedupe_key TEXT,
                    status TEXT NOT NULL DEFAULT 'scheduled',
                    created_at TEXT NOT NULL,
                    fired_at TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_timers_active_dedupe
                    ON timers(agent, dedupe_key)
                    WHERE dedupe_key IS NOT NULL AND status = 'scheduled';
                CREATE INDEX IF NOT EXISTS idx_timers_due
                    ON timers(agent, status, run_at);

                CREATE TABLE IF NOT EXISTS outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    agent TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    target TEXT NOT NULL,
                    body_json TEXT NOT NULL,
                    idempotency_key TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    not_before TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    sent_at TEXT,
                    last_error TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_outbox_idempotency
                    ON outbox(agent, idempotency_key)
                    WHERE idempotency_key IS NOT NULL;
                CREATE INDEX IF NOT EXISTS idx_outbox_due
                    ON outbox(agent, status, not_before, id);

                CREATE TABLE IF NOT EXISTS pending_approvals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    agent TEXT NOT NULL,
                    action_name TEXT NOT NULL,
                    action_args_json TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    session_state_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    decided_at TEXT,
                    decided_by TEXT,
                    comment TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_approvals_status
                    ON pending_approvals(agent, status, id);
                """
            )
            # Safe schema migration for existing v0.3 databases without thread_id column
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(inbox)").fetchall()}
            if "thread_id" not in cols:
                conn.execute("ALTER TABLE inbox ADD COLUMN thread_id TEXT")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_inbox_thread_pending ON inbox(agent, thread_id, status)"
            )

    # ---------- 1. Event Inbox + Rapid-Message Coalescing ----------

    def enqueue_event(
        self,
        agent: str,
        kind: str,
        payload: dict[str, Any] | None = None,
        *,
        dedupe_key: str | None = None,
        thread_id: str | None = None,
        coalesce_window_s: int = 0,
        available_at: datetime | None = None,
    ) -> int | None:
        """Insert event into durable inbox (or coalesce into pending thread event)."""
        now_dt = _utc_now()
        now = _utc_iso(now_dt)
        data = dict(payload or {})
        eff_thread = thread_id or (str(data["thread_id"]) if data.get("thread_id") else None)

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if eff_thread and coalesce_window_s > 0 and dedupe_key is None:
                existing = conn.execute(
                    """
                    SELECT id, payload_json, created_at FROM inbox
                    WHERE agent = ? AND thread_id = ? AND status = 'pending'
                    ORDER BY id DESC LIMIT 1
                    """,
                    (agent, eff_thread),
                ).fetchone()
                if existing is not None:
                    merged = json.loads(existing["payload_json"])
                    batch = list(merged.get("coalesced_messages", [merged]))
                    batch.append(data)
                    new_payload = {
                        "thread_id": eff_thread,
                        "coalesced_messages": batch,
                        "latest": data,
                    }
                    first_dt = datetime.fromisoformat(existing["created_at"])
                    max_wait_dt = first_dt + timedelta(seconds=coalesce_window_s * 4)
                    bumped_dt = min(max_wait_dt, now_dt + timedelta(seconds=coalesce_window_s))
                    conn.execute(
                        "UPDATE inbox SET payload_json = ?, available_at = ? WHERE id = ?",
                        (
                            json.dumps(new_payload, ensure_ascii=False),
                            _utc_iso(bumped_dt),
                            existing["id"],
                        ),
                    )
                    return int(existing["id"])

            if avail_dt := available_at:
                avail = _utc_iso(avail_dt)
            elif eff_thread and coalesce_window_s > 0:
                avail = _utc_iso(now_dt + timedelta(seconds=coalesce_window_s))
            else:
                avail = now

            try:
                cur = conn.execute(
                    """
                    INSERT INTO inbox
                      (agent, kind, thread_id, payload_json, dedupe_key, status, available_at, created_at)
                    VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
                    """,
                    (
                        agent,
                        kind,
                        eff_thread,
                        json.dumps(data, ensure_ascii=False),
                        dedupe_key,
                        avail,
                        now,
                    ),
                )
                return int(cur.lastrowid or 0)
            except sqlite3.IntegrityError:
                return None

    def recover_stale_processing(self, agent: str) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE inbox SET status = 'pending' WHERE agent = ? AND status = 'processing'",
                (agent,),
            )
            return int(cur.rowcount or 0)

    def claim_next_event(self, agent: str) -> InboxEvent | None:
        now = _utc_iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT * FROM inbox
                WHERE agent = ? AND status = 'pending' AND available_at <= ?
                ORDER BY id ASC
                LIMIT 1
                """,
                (agent, now),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE inbox SET status = 'processing', attempts = attempts + 1 WHERE id = ?",
                (row["id"],),
            )
            return InboxEvent(
                id=int(row["id"]),
                agent=str(row["agent"]),
                kind=str(row["kind"]),
                payload=json.loads(row["payload_json"]),
                dedupe_key=row["dedupe_key"],
                created_at=str(row["created_at"]),
                attempts=int(row["attempts"]) + 1,
                thread_id=row["thread_id"],
            )

    def ack_event(self, event_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE inbox SET status = 'done', processed_at = ? WHERE id = ?",
                (_utc_iso(), event_id),
            )

    def fail_event(
        self, event_id: int, error: str, *, retry_delay_s: int | None = None
    ) -> None:
        with self._connect() as conn:
            if retry_delay_s is not None:
                next_at = _utc_iso(_utc_now() + timedelta(seconds=retry_delay_s))
                conn.execute(
                    "UPDATE inbox SET status = 'pending', available_at = ?, last_error = ? WHERE id = ?",
                    (next_at, error[:2000], event_id),
                )
            else:
                conn.execute(
                    "UPDATE inbox SET status = 'failed', processed_at = ?, last_error = ? WHERE id = ?",
                    (_utc_iso(), error[:2000], event_id),
                )

    # ---------- 1b. Conversational Thread History ----------

    def append_thread_message(
        self, agent: str, thread_id: str, role: str, content: str, *, max_keep: int = 40
    ) -> None:
        now = _utc_iso()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO thread_messages (agent, thread_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
                (agent, thread_id, role, content, now),
            )
            conn.execute(
                """
                DELETE FROM thread_messages
                WHERE agent = ? AND thread_id = ? AND id NOT IN (
                    SELECT id FROM thread_messages
                    WHERE agent = ? AND thread_id = ?
                    ORDER BY id DESC LIMIT ?
                )
                """,
                (agent, thread_id, agent, thread_id, max_keep),
            )

    def get_thread_history(
        self, agent: str, thread_id: str, *, limit: int = 20
    ) -> list[dict[str, str]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT role, content, created_at FROM thread_messages
                WHERE agent = ? AND thread_id = ?
                ORDER BY id DESC LIMIT ?
                """,
                (agent, thread_id, limit),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    # ---------- 2. Timers ----------

    def schedule_timer(
        self,
        agent: str,
        *,
        delay_seconds: int | None = None,
        run_at: datetime | None = None,
        reason: str,
        payload: dict[str, Any] | None = None,
        dedupe_key: str | None = None,
    ) -> int | None:
        if run_at is None:
            if delay_seconds is None or delay_seconds < 0:
                raise ValueError("Provide either run_at or non-negative delay_seconds")
            run_at = _utc_now() + timedelta(seconds=delay_seconds)
        now = _utc_iso()
        raw = json.dumps(payload or {}, ensure_ascii=False)
        with self._connect() as conn:
            try:
                cur = conn.execute(
                    """
                    INSERT INTO timers (agent, run_at, reason, payload_json, dedupe_key, status, created_at)
                    VALUES (?, ?, ?, ?, ?, 'scheduled', ?)
                    """,
                    (agent, _utc_iso(run_at), reason, raw, dedupe_key, now),
                )
                return int(cur.lastrowid or 0)
            except sqlite3.IntegrityError:
                return None

    def promote_due_timers(self, agent: str) -> int:
        now = _utc_iso()
        promoted = 0
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """
                SELECT * FROM timers
                WHERE agent = ? AND status = 'scheduled' AND run_at <= ?
                ORDER BY run_at ASC
                """,
                (agent, now),
            ).fetchall()
            for row in rows:
                payload = json.loads(row["payload_json"])
                payload["_timer_id"] = int(row["id"])
                payload["_timer_reason"] = str(row["reason"])
                thread_id = str(payload["thread_id"]) if payload.get("thread_id") else None
                conn.execute(
                    """
                    INSERT INTO inbox (agent, kind, thread_id, payload_json, dedupe_key, status, available_at, created_at)
                    VALUES (?, 'timer', ?, ?, NULL, 'pending', ?, ?)
                    """,
                    (agent, thread_id, json.dumps(payload, ensure_ascii=False), now, now),
                )
                conn.execute(
                    "UPDATE timers SET status = 'fired', fired_at = ? WHERE id = ?",
                    (now, row["id"]),
                )
                promoted += 1
        return promoted

    # ---------- 3. Outbox ----------

    def enqueue_outbox(
        self,
        agent: str,
        channel: str,
        target: str,
        body: dict[str, Any],
        *,
        idempotency_key: str | None = None,
        not_before: datetime | None = None,
    ) -> int | None:
        now = _utc_iso()
        nb = _utc_iso(not_before) if not_before else now
        raw = json.dumps(body, ensure_ascii=False)
        with self._connect() as conn:
            try:
                cur = conn.execute(
                    """
                    INSERT INTO outbox (agent, channel, target, body_json, idempotency_key, status, not_before, created_at)
                    VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
                    """,
                    (agent, channel, target, raw, idempotency_key, nb, now),
                )
                return int(cur.lastrowid or 0)
            except sqlite3.IntegrityError:
                return None

    def claim_due_outbox(
        self, agent: str, *, limit: int = 10, now_utc: datetime | None = None
    ) -> list[OutboxItem]:
        now = _utc_iso(now_utc)
        items: list[OutboxItem] = []
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """
                SELECT * FROM outbox
                WHERE agent = ? AND status = 'pending' AND not_before <= ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (agent, now, limit),
            ).fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE outbox SET status = 'sending', attempts = attempts + 1 WHERE id = ?",
                    (row["id"],),
                )
                items.append(
                    OutboxItem(
                        id=int(row["id"]),
                        agent=str(row["agent"]),
                        channel=str(row["channel"]),
                        target=str(row["target"]),
                        body=json.loads(row["body_json"]),
                        idempotency_key=row["idempotency_key"],
                        attempts=int(row["attempts"]) + 1,
                    )
                )
        return items

    def defer_outbox(self, item_id: int, release_at: datetime) -> None:
        """Defer a claimed outbox item until quiet hours end without counting an error attempt."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE outbox SET status = 'pending', attempts = MAX(0, attempts - 1), not_before = ? WHERE id = ?",
                (_utc_iso(release_at), item_id),
            )

    def mark_outbox_sent(self, item_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE outbox SET status = 'sent', sent_at = ? WHERE id = ?",
                (_utc_iso(), item_id),
            )

    def mark_outbox_failed(
        self, item_id: int, error: str, *, permanent: bool = False, retry_delay_s: int = 60
    ) -> None:
        with self._connect() as conn:
            if permanent:
                conn.execute(
                    "UPDATE outbox SET status = 'failed', last_error = ? WHERE id = ?",
                    (error[:2000], item_id),
                )
            else:
                next_at = _utc_iso(_utc_now() + timedelta(seconds=retry_delay_s))
                conn.execute(
                    "UPDATE outbox SET status = 'pending', not_before = ?, last_error = ? WHERE id = ?",
                    (next_at, error[:2000], item_id),
                )

    # ---------- 4. Deferred Tool Calls (Human-in-the-loop Approvals) ----------

    def request_approval(
        self,
        agent: str,
        action_name: str,
        action_args: dict[str, Any],
        reason: str,
        *,
        session_state: dict[str, Any] | None = None,
    ) -> int:
        now = _utc_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO pending_approvals
                  (agent, action_name, action_args_json, reason, session_state_json, status, created_at)
                VALUES (?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    agent,
                    action_name,
                    json.dumps(action_args, ensure_ascii=False),
                    reason,
                    json.dumps(session_state or {}, ensure_ascii=False),
                    now,
                ),
            )
            return int(cur.lastrowid or 0)

    def get_approval(self, approval_id: int) -> ApprovalRequest | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM pending_approvals WHERE id = ?", (approval_id,)
            ).fetchone()
            if row is None:
                return None
            return ApprovalRequest(
                id=int(row["id"]),
                agent=str(row["agent"]),
                action_name=str(row["action_name"]),
                action_args=json.loads(row["action_args_json"]),
                reason=str(row["reason"]),
                session_state=json.loads(row["session_state_json"]),
                status=str(row["status"]),
                created_at=str(row["created_at"]),
                decided_at=row["decided_at"],
                decided_by=row["decided_by"],
            )

    def resolve_approval(
        self,
        approval_id: int,
        *,
        decision: str,
        decided_by: str,
        comment: str = "",
        enqueue_resume: bool = True,
    ) -> ApprovalRequest:
        if decision not in ("approved", "rejected"):
            raise ValueError(f"decision must be 'approved' or 'rejected', got {decision!r}")
        now = _utc_iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM pending_approvals WHERE id = ?", (approval_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Approval {approval_id} not found")
            if row["status"] != "pending":
                raise ValueError(f"Approval {approval_id} is already {row['status']}")

            conn.execute(
                """
                UPDATE pending_approvals
                SET status = ?, decided_at = ?, decided_by = ?, comment = ?
                WHERE id = ?
                """,
                (decision, now, decided_by, comment, approval_id),
            )
            if enqueue_resume:
                sess = json.loads(row["session_state_json"])
                thread_id = str(sess["thread_id"]) if sess.get("thread_id") else None
                resume_payload = {
                    "approval_id": approval_id,
                    "decision": decision,
                    "decided_by": decided_by,
                    "comment": comment,
                    "action_name": str(row["action_name"]),
                    "action_args": json.loads(row["action_args_json"]),
                    "session_state": sess,
                }
                conn.execute(
                    """
                    INSERT INTO inbox (agent, kind, thread_id, payload_json, dedupe_key, status, available_at, created_at)
                    VALUES (?, 'approval_resolved', ?, ?, ?, 'pending', ?, ?)
                    """,
                    (
                        str(row["agent"]),
                        thread_id,
                        json.dumps(resume_payload, ensure_ascii=False),
                        f"approval:{approval_id}",
                        now,
                        now,
                    ),
                )

        updated = self.get_approval(approval_id)
        assert updated is not None
        return updated

    # ---------- Observability Counters ----------

    def stats(self, agent: str) -> dict[str, int]:
        with self._connect() as conn:
            inbox_pending = conn.execute(
                "SELECT COUNT(*) FROM inbox WHERE agent = ? AND status = 'pending'", (agent,)
            ).fetchone()[0]
            timers_pending = conn.execute(
                "SELECT COUNT(*) FROM timers WHERE agent = ? AND status = 'scheduled'", (agent,)
            ).fetchone()[0]
            outbox_pending = conn.execute(
                "SELECT COUNT(*) FROM outbox WHERE agent = ? AND status = 'pending'", (agent,)
            ).fetchone()[0]
            approvals_pending = conn.execute(
                "SELECT COUNT(*) FROM pending_approvals WHERE agent = ? AND status = 'pending'",
                (agent,),
            ).fetchone()[0]
        return {
            "inbox_pending": int(inbox_pending),
            "timers_pending": int(timers_pending),
            "outbox_pending": int(outbox_pending),
            "approvals_pending": int(approvals_pending),
        }
