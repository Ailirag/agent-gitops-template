"""Durable step & LangGraph checkpointing backed by SQLite (/data/ledger.db).

Prevents re-paying for completed LLM phases when a multi-step pipeline fails mid-run.
"""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TypeVar

T = TypeVar("T")


class CheckpointStore:
    """SQLite-backed step memoization + LangGraph BaseCheckpointSaver factory."""

    def __init__(self, db_path: Path, *, agent_name: str) -> None:
        self.db_path = db_path
        self.agent_name = agent_name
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
                CREATE TABLE IF NOT EXISTS step_checkpoints (
                    agent TEXT NOT NULL,
                    run_key TEXT NOT NULL,
                    step_name TEXT NOT NULL,
                    output_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (agent, run_key, step_name)
                );

                CREATE TABLE IF NOT EXISTS lg_checkpoints (
                    thread_id TEXT NOT NULL,
                    checkpoint_ns TEXT NOT NULL DEFAULT '',
                    checkpoint_id TEXT NOT NULL,
                    parent_checkpoint_id TEXT,
                    type TEXT NOT NULL,
                    checkpoint_blob BLOB NOT NULL,
                    metadata_blob BLOB NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
                );

                CREATE TABLE IF NOT EXISTS lg_writes (
                    thread_id TEXT NOT NULL,
                    checkpoint_ns TEXT NOT NULL DEFAULT '',
                    checkpoint_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    idx INTEGER NOT NULL,
                    channel TEXT NOT NULL,
                    type TEXT NOT NULL,
                    value_blob BLOB NOT NULL,
                    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
                );
                """
            )

    def get_step(self, run_key: str, step_name: str) -> tuple[bool, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT output_json FROM step_checkpoints WHERE agent = ? AND run_key = ? AND step_name = ?",
                (self.agent_name, run_key, step_name),
            ).fetchone()
            if row is None:
                return False, None
            return True, json.loads(row["output_json"])

    def save_step(self, run_key: str, step_name: str, value: Any) -> None:
        raw = json.dumps(value, ensure_ascii=False)
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO step_checkpoints (agent, run_key, step_name, output_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (self.agent_name, run_key, step_name, raw, now),
            )

    def clear_run(self, run_key: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM step_checkpoints WHERE agent = ? AND run_key = ?",
                (self.agent_name, run_key),
            )

    def run_step(
        self,
        run_key: str,
        step_name: str,
        fn: Callable[[], T],
        *,
        on_trace: Callable[[str, bool, int], None] | None = None,
    ) -> T:
        """Execute fn() once per (run_key, step_name); return cached output on subsequent retries."""
        hit, cached = self.get_step(run_key, step_name)
        if hit:
            if on_trace:
                on_trace(step_name, True, 0)
            return cached  # type: ignore[return-value]

        t0 = time.monotonic()
        result = fn()
        dur_ms = int((time.monotonic() - t0) * 1000)
        self.save_step(run_key, step_name, result)
        if on_trace:
            on_trace(step_name, False, dur_ms)
        return result

    def langgraph_saver(self) -> Any:
        """Return a LangGraph BaseCheckpointSaver backed by this SQLite file."""
        from langgraph.checkpoint.base import BaseCheckpointSaver, CheckpointTuple

        store = self

        class SQLiteLangGraphSaver(BaseCheckpointSaver):
            def get_tuple(self, config: dict[str, Any]) -> CheckpointTuple | None:
                cfg = config.get("configurable", {})
                thread_id = str(cfg.get("thread_id", ""))
                ns = str(cfg.get("checkpoint_ns", ""))
                cid = cfg.get("checkpoint_id")
                if not thread_id:
                    return None
                with store._connect() as conn:
                    if cid:
                        row = conn.execute(
                            "SELECT * FROM lg_checkpoints WHERE thread_id=? AND checkpoint_ns=? AND checkpoint_id=?",
                            (thread_id, ns, str(cid)),
                        ).fetchone()
                    else:
                        row = conn.execute(
                            "SELECT * FROM lg_checkpoints WHERE thread_id=? AND checkpoint_ns=? ORDER BY rowid DESC LIMIT 1",
                            (thread_id, ns),
                        ).fetchone()
                    if row is None:
                        return None
                    cp = self.serde.loads_typed((row["type"], row["checkpoint_blob"]))
                    meta = self.serde.loads_typed((row["type"], row["metadata_blob"]))
                    w_rows = conn.execute(
                        "SELECT task_id, channel, type, value_blob FROM lg_writes WHERE thread_id=? AND checkpoint_ns=? AND checkpoint_id=? ORDER BY idx ASC",
                        (thread_id, ns, row["checkpoint_id"]),
                    ).fetchall()
                    pending_writes = [
                        (w["task_id"], w["channel"], self.serde.loads_typed((w["type"], w["value_blob"])))
                        for w in w_rows
                    ]
                    parent_cfg = (
                        {
                            "configurable": {
                                "thread_id": thread_id,
                                "checkpoint_ns": ns,
                                "checkpoint_id": row["parent_checkpoint_id"],
                            }
                        }
                        if row["parent_checkpoint_id"]
                        else None
                    )
                    return CheckpointTuple(
                        config={
                            "configurable": {
                                "thread_id": thread_id,
                                "checkpoint_ns": ns,
                                "checkpoint_id": row["checkpoint_id"],
                            }
                        },
                        checkpoint=cp,
                        metadata=meta,
                        parent_config=parent_cfg,
                        pending_writes=pending_writes,
                    )

            def list(self, config: dict[str, Any] | None, **kwargs: Any) -> Any:
                if not config:
                    return
                cfg = config.get("configurable", {})
                thread_id = str(cfg.get("thread_id", ""))
                ns = str(cfg.get("checkpoint_ns", ""))
                limit = int(kwargs.get("limit") or 20)
                with store._connect() as conn:
                    rows = conn.execute(
                        "SELECT checkpoint_id FROM lg_checkpoints WHERE thread_id=? AND checkpoint_ns=? ORDER BY rowid DESC LIMIT ?",
                        (thread_id, ns, limit),
                    ).fetchall()
                for r in rows:
                    tup = self.get_tuple(
                        {
                            "configurable": {
                                "thread_id": thread_id,
                                "checkpoint_ns": ns,
                                "checkpoint_id": r["checkpoint_id"],
                            }
                        }
                    )
                    if tup is not None:
                        yield tup

            def put(
                self,
                config: dict[str, Any],
                checkpoint: dict[str, Any],
                metadata: dict[str, Any],
                new_versions: Any,
            ) -> dict[str, Any]:
                cfg = config.get("configurable", {})
                thread_id = str(cfg["thread_id"])
                ns = str(cfg.get("checkpoint_ns", ""))
                parent_id = cfg.get("checkpoint_id")
                cid = str(checkpoint["id"])
                cp_type, cp_blob = self.serde.dumps_typed(checkpoint)
                _m_type, meta_blob = self.serde.dumps_typed(metadata)
                now = datetime.now(timezone.utc).isoformat()
                with store._connect() as conn:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO lg_checkpoints
                          (thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint_blob, metadata_blob, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (thread_id, ns, cid, parent_id, cp_type, cp_blob, meta_blob, now),
                    )
                return {
                    "configurable": {
                        "thread_id": thread_id,
                        "checkpoint_ns": ns,
                        "checkpoint_id": cid,
                    }
                }

            def put_writes(
                self,
                config: dict[str, Any],
                writes: list[tuple[str, Any]],
                task_id: str,
                task_path: str = "",
            ) -> None:
                cfg = config.get("configurable", {})
                thread_id = str(cfg["thread_id"])
                ns = str(cfg.get("checkpoint_ns", ""))
                cid = str(cfg["checkpoint_id"])
                with store._connect() as conn:
                    for idx, (channel, val) in enumerate(writes):
                        v_type, v_blob = self.serde.dumps_typed(val)
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO lg_writes
                              (thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel, type, value_blob)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (thread_id, ns, cid, task_id, idx, channel, v_type, v_blob),
                        )

        return SQLiteLangGraphSaver()
