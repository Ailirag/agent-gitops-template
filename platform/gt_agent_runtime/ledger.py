"""Persistent SQLite run ledger (/data/ledger.db) for provenance, daily cost, and circuit-breaker."""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


class RunLedger:
    """Append-only SQLite ledger stored on the agent's persistent /data volume."""

    def __init__(self, db_path: Path | None = None) -> None:
        if db_path is None:
            env_path = os.environ.get("GT_AGENT_LEDGER_PATH")
            if env_path:
                db_path = Path(env_path)
            else:
                data_dir = Path("/data") if Path("/data").is_dir() else Path.cwd()
                db_path = data_dir / "ledger.db"
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    agent TEXT NOT NULL,
                    status TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL,
                    duration_ms INTEGER NOT NULL,
                    rules_sha256 TEXT NOT NULL,
                    input_tokens INTEGER DEFAULT 0,
                    output_tokens INTEGER DEFAULT 0,
                    cost_usd REAL DEFAULT 0.0,
                    error_class TEXT,
                    error TEXT
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_agent_id ON runs(agent, id DESC)")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_runs_agent_started ON runs(agent, started_at)"
            )

    def record(
        self,
        *,
        agent: str,
        status: str,
        started_at: str,
        finished_at: str,
        duration_ms: int,
        rules_sha256: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: float = 0.0,
        error_class: str | None = None,
        error: str | None = None,
    ) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO runs (
                    agent, status, started_at, finished_at, duration_ms,
                    rules_sha256, input_tokens, output_tokens, cost_usd,
                    error_class, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    agent,
                    status,
                    started_at,
                    finished_at,
                    duration_ms,
                    rules_sha256,
                    input_tokens,
                    output_tokens,
                    cost_usd,
                    error_class,
                    error,
                ),
            )
            return int(cur.lastrowid or 0)

    def recent(self, agent: str, *, limit: int = 10) -> list[dict[str, Any]]:
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM runs WHERE agent = ? ORDER BY id DESC LIMIT ?",
                (agent, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def consecutive_failures(self, agent: str, *, window: int = 20) -> int:
        """Count consecutive trailing error runs (useful for circuit-breaker / retry-guard)."""
        rows = self.recent(agent, limit=window)
        count = 0
        for row in rows:
            if row["status"] == "error":
                count += 1
            else:
                break
        return count

    def last_error_class(self, agent: str) -> str | None:
        rows = self.recent(agent, limit=1)
        if not rows or rows[0]["status"] != "error":
            return None
        return rows[0]["error_class"]

    def daily_cost_usd(self, agent: str, *, since_hours: int = 24) -> float:
        """Sum cost_usd spent by agent in the rolling 24h window."""
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=since_hours)).isoformat()
        with self._connect() as conn:
            val = conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0.0) FROM runs WHERE agent = ? AND started_at >= ?",
                (agent, cutoff),
            ).fetchone()[0]
            return round(float(val or 0.0), 6)
