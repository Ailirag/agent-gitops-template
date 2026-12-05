"""Structured JSONL run tracing (/data/traces/) and offline replay loader."""

from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class RunTracer:
    """Writes per-run JSONL traces (start, tool calls, checkpoints, end) with TTL rotation."""

    def __init__(self, root_dir: Path, *, agent_name: str, keep_days: int = 14) -> None:
        self.agent_dir = (root_dir / agent_name).resolve()
        self.agent_dir.mkdir(parents=True, exist_ok=True)
        self.agent_name = agent_name
        self.keep_days = keep_days

    def new_run_file(self) -> Path:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        short = uuid.uuid4().hex[:8]
        return self.agent_dir / f"{stamp}-{short}.jsonl"

    @staticmethod
    def append_event(trace_file: Path | None, event: str, **fields: Any) -> None:
        if trace_file is None:
            return
        rec = {"ts": datetime.now(timezone.utc).isoformat(), "event": event, **fields}
        with trace_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")

    def prune_expired(self, *, now_ts: float | None = None) -> int:
        cutoff = (now_ts if now_ts is not None else time.time()) - (self.keep_days * 86400.0)
        removed = 0
        for p in list(self.agent_dir.glob("*.jsonl")):
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink(missing_ok=True)
                removed += 1
        return removed


def load_trace_for_replay(trace_path: Path) -> dict[str, Any]:
    """Read a saved .jsonl trace and return its original run_start envelope + recorded events."""
    if not trace_path.is_file():
        raise FileNotFoundError(f"Trace file not found: {trace_path}")
    records = [
        json.loads(line)
        for line in trace_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    start_rec = next((r for r in records if r.get("event") == "run_start"), None)
    if start_rec is None:
        raise ValueError(f"Trace file {trace_path} does not contain a 'run_start' event")
    return {
        "agent": start_rec.get("agent"),
        "event_kind": start_rec.get("event_kind", "replay"),
        "thread_id": start_rec.get("thread_id"),
        "payload": start_rec.get("payload", {}),
        "original_rules_sha256": start_rec.get("rules_sha256"),
        "records": records,
    }
