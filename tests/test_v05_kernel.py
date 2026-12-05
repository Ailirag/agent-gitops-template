"""Comprehensive offline tests for v0.5 kernel capabilities (Tier 1 + Tier 2)."""

from __future__ import annotations

import io
import json
import struct
import sys
import urllib.request
import zipfile
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "platform"))

from gt_agent_runtime.a2a import A2AClient  # noqa: E402
from gt_agent_runtime.attachments import AttachmentProcessor, inspect_image_dimensions  # noqa: E402
from gt_agent_runtime.checkpoint import CheckpointStore  # noqa: E402
from gt_agent_runtime.cli import main as cli_main  # noqa: E402
from gt_agent_runtime.compaction import compact_message_history  # noqa: E402
from gt_agent_runtime.engine import execute_once, validate_structured_output  # noqa: E402
from gt_agent_runtime.ledger import RunLedger  # noqa: E402
from gt_agent_runtime.outbox import OutboxDispatcher, compute_quiet_hours_release  # noqa: E402
from gt_agent_runtime.pricing import (  # noqa: E402
    BudgetExceededError,
    check_daily_budget,
    check_run_budget,
    compute_cost_usd,
)
from gt_agent_runtime.runner import AgentServiceRunner  # noqa: E402
from gt_agent_runtime.schema import export_json_schema, load_and_validate_agent  # noqa: E402
from gt_agent_runtime.secrets import SecretStore  # noqa: E402
from gt_agent_runtime.state import AlwaysOnStore  # noqa: E402
from gt_agent_runtime.trace import RunTracer, load_trace_for_replay  # noqa: E402


def _make_minimal_png(width: int, height: int) -> bytes:
    """Create a valid minimal PNG header+IDAT+IEND with arbitrary dimensions."""
    def _chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    # 1x1 pixel compressed payload (header dimensions still tested by inspect_image_dimensions)
    idat = zlib.compress(b"\x00\x00\x00\x00")
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _make_minimal_docx(paragraphs: list[str]) -> bytes:
    buf = io.BytesIO()
    body_xml = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body_xml}</w:body></w:document>"
    )
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", doc_xml)
    return buf.getvalue()


def _make_minimal_xlsx() -> bytes:
    buf = io.BytesIO()
    shared_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<si><t>Код</t></si><si><t>Сумма</t></si></sst>"
    )
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>'
        '<row r="2"><c r="A2"><v>101</v></c><c r="B2"><v>5500</v></c></row></sheetData></worksheet>'
    )
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("xl/sharedStrings.xml", shared_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buf.getvalue()


def test_structured_output_validation() -> None:
    schema = json.loads(
        (REPO_ROOT / "agents" / "bug-triage-demo" / "schema.json").read_text(encoding="utf-8")
    )
    valid = {
        "class": "код",
        "confidence": "высокая",
        "summary": "NPE в модуле",
        "evidence": [{"source": "eventlog", "fact": "Деление на 0"}],
    }
    assert validate_structured_output(valid, schema)["class"] == "код"

    with pytest.raises( Exception ):
        validate_structured_output({"class": "несуществующий"}, schema)


def test_cost_metering_and_budget_caps() -> None:
    spec = load_and_validate_agent(REPO_ROOT / "agents" / "bug-triage-demo")
    cost = compute_cost_usd(spec.llm, input_tokens=1_000_000, output_tokens=500_000)
    assert cost == pytest.approx(2.459016 + 2.04918, rel=1e-4)

    check_run_budget(spec.llm, 10.0)
    with pytest.raises(BudgetExceededError, match="max_cost_usd"):
        check_run_budget(spec.llm, 99.0)

    check_daily_budget(spec.llm, 50.0)
    with pytest.raises(BudgetExceededError, match="Daily budget"):
        check_daily_budget(spec.llm, 250.0)


def test_outbox_dispatcher_quiet_hours_and_permanent_errors(tmp_path: Path) -> None:
    store = AlwaysOnStore(tmp_path / "ledger.db")
    spec = load_and_validate_agent(REPO_ROOT / "agents" / "bug-triage-demo")
    cfg = spec.outbox.model_copy(
        update={"quiet_hours": "21:00-09:00", "quiet_tz_offset_hours": 3, "telegram_bot_token_secret": "TG_TOK"}
    )
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def fake_http(method: str, url: str, headers: dict[str, str], body: dict[str, Any]) -> tuple[int, str]:
        calls.append((method, url, body))
        if "unauthorized" in url:
            return 401, "Unauthorized"
        return 200, "OK"

    disp = OutboxDispatcher(store, cfg, SecretStore({"TG_TOK": "123:abc"}), http_sender=fake_http)

    # 23:30 MSK (20:30 UTC) is inside quiet hours 21:00-09:00 MSK
    night_utc = datetime(2026, 12, 5, 20, 30, tzinfo=timezone.utc)
    rel = compute_quiet_hours_release(night_utc, "21:00-09:00", 3, priority="normal")
    assert rel is not None and rel > night_utc
    # Critical alerts bypass quiet hours!
    assert compute_quiet_hours_release(night_utc, "21:00-09:00", 3, priority="critical") is None

    store.enqueue_outbox("a1", "telegram", "999", {"text": "digest", "priority": "normal"})
    store.enqueue_outbox("a1", "telegram", "999", {"text": "ALERT", "priority": "critical"})
    res_night = disp.dispatch_due("a1", now_utc=night_utc)
    assert res_night == {"sent": 1, "deferred": 1, "failed": 0}
    assert len(calls) == 1 and calls[0][2]["text"] == "ALERT"

    # Permanent 401 stops immediately without re-queueing as pending
    store.enqueue_outbox("a1", "webhook", "http://bad/unauthorized", {"x": 1})
    day_utc = datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc)
    res_day = disp.dispatch_due("a1", now_utc=day_utc)
    assert res_day["sent"] == 1  # the deferred digest from last night!
    assert res_day["failed"] == 1  # the 401 webhook
    assert store.stats("a1")["outbox_pending"] == 0


def test_attachments_pipeline_sha256_docx_xlsx_eml_and_png_guard(tmp_path: Path) -> None:
    proc = AttachmentProcessor(tmp_path / "att", max_image_side=4096)

    docx_att = proc.ingest_bytes("ONE-500", "tz.docx", _make_minimal_docx(["Раздел 1", "Требование А"]))
    assert docx_att.kind == "docx"
    assert len(docx_att.sha256) == 64
    assert "Требование А" in (docx_att.extracted_text or "")

    xlsx_att = proc.ingest_bytes("ONE-500", "table.xlsx", _make_minimal_xlsx())
    assert xlsx_att.kind == "xlsx"
    assert "Код\tСумма" in (xlsx_att.extracted_text or "")
    assert "101\t5500" in (xlsx_att.extracted_text or "")

    eml_bytes = b"From: user@gt.ru\r\nSubject: Bug\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nStacktrace line 1"
    eml_att = proc.ingest_bytes("ONE-500", "mail.eml", eml_bytes)
    assert eml_att.kind == "eml" and "Stacktrace line 1" in (eml_att.extracted_text or "")

    small_png = _make_minimal_png(800, 600)
    assert inspect_image_dimensions(small_png) == (800, 600)
    img_att = proc.ingest_bytes("ONE-500", "ok.png", small_png)
    assert img_att.width == 800 and img_att.height == 600 and img_att.resized is False


def test_step_checkpoints_prevent_repaying_completed_phases(tmp_path: Path) -> None:
    cp = CheckpointStore(tmp_path / "ledger.db", agent_name="code-review-demo")
    expensive_calls = 0

    def expensive_phase() -> dict[str, Any]:
        nonlocal expensive_calls
        expensive_calls += 1
        return {"findings": ["F1", "F2"]}

    out1 = cp.run_step("ONE-777", "primary_review", expensive_phase)
    out2 = cp.run_step("ONE-777", "primary_review", expensive_phase)
    assert out1 == out2 == {"findings": ["F1", "F2"]}
    assert expensive_calls == 1  # second call came from SQLite for $0!


def test_context_compaction_masks_old_tool_outputs() -> None:
    msgs: list[dict[str, Any]] = [
        {"role": "tool", "name": "read_module", "content": "X" * 5000},
        {"role": "tool", "name": "fts_search", "content": "Y" * 5000},
        {"role": "user", "content": "recent turn 1"},
        {"role": "assistant", "content": "recent turn 2"},
    ]
    compacted = compact_message_history(
        msgs, max_context_chars=2000, keep_recent_messages=2, preview_chars=100
    )
    assert len(compacted) == 4
    assert "COMPACTED historical output of read_module" in compacted[0]["content"]
    assert len(compacted[0]["content"]) < 300
    assert compacted[2]["content"] == "recent turn 1"
    assert compacted[3]["content"] == "recent turn 2"


def test_jsonl_tracing_and_cli_replay(tmp_path: Path) -> None:
    agent_dir = REPO_ROOT / "agents" / "code-review-demo"
    spec = load_and_validate_agent(agent_dir)
    tracer = RunTracer(tmp_path / "traces", agent_name=spec.name)
    cp = CheckpointStore(tmp_path / "ledger.db", agent_name=spec.name)

    res = execute_once(
        agent_dir,
        spec,
        SecretStore({}),
        dry_run=True,
        payload={"task_key": "ONE-321"},
        checkpoints=cp,
        tracer=tracer,
    )
    assert res.status == "dry_run"
    assert res.trace_file is not None
    trace_path = Path(res.trace_file)
    loaded = load_trace_for_replay(trace_path)
    assert loaded["payload"] == {"task_key": "ONE-321"}

    rc = cli_main(
        ["replay", "--agent-dir", str(agent_dir), "--trace-file", str(trace_path), "--dry-run"]
    )
    assert rc == 0


def test_thread_coalescing_a2a_whitelist_and_circuit_breaker(tmp_path: Path) -> None:
    store = AlwaysOnStore(tmp_path / "ledger.db")

    # 1. Rapid messages on same thread_id coalesce into one batch event
    id1 = store.enqueue_event("analyst", "webhook", {"msg": "Привет"}, thread_id="ONE-55", coalesce_window_s=30)
    id2 = store.enqueue_event("analyst", "webhook", {"msg": "Уточнение 1"}, thread_id="ONE-55", coalesce_window_s=30)
    id3 = store.enqueue_event("analyst", "webhook", {"msg": "Уточнение 2"}, thread_id="ONE-55", coalesce_window_s=30)
    assert id1 == id2 == id3
    assert store.stats("analyst")["inbox_pending"] == 1

    # 2. A2A enforces allowed_peer_agents whitelist
    base_spec = load_and_validate_agent(REPO_ROOT / "agents" / "bug-triage-demo")
    spec_with_peer = base_spec.model_copy(
        update={"always_on": base_spec.always_on.model_copy(update={"allowed_peer_agents": ["code-review-demo"]})}
    )
    a2a = A2AClient(spec_with_peer, store)
    with pytest.raises(PermissionError, match="allowed_peer_agents"):
        a2a.delegate("unauthorized-agent", {"x": 1})
    corr_id, oid = a2a.delegate("code-review-demo", {"check": "diff"})
    assert corr_id.startswith("bug-triage-demo:") and oid is not None

    # 3. Circuit breaker trips & resets via HTTP /circuit/reset
    ledger = RunLedger(tmp_path / "ledger.db")
    runner = AgentServiceRunner(
        REPO_ROOT / "agents" / "bug-triage-demo",
        spec_with_peer,
        SecretStore({}),
        port=0,
        ledger=ledger,
        store=store,
    )
    runner._trip_circuit("auth_error: HTTP 401")
    assert runner.is_circuit_open() is True

    srv = runner._start_http_server()
    port = srv.server_address[1]
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as r:
            hc = json.loads(r.read().decode())
            assert hc["circuit_open"] is True
            assert "401" in hc["circuit_reason"]

        req_rst = urllib.request.Request(
            f"http://127.0.0.1:{port}/circuit/reset", data=b"{}", method="POST"
        )
        with urllib.request.urlopen(req_rst, timeout=5) as r:
            assert json.loads(r.read().decode())["circuit_open"] is False
        assert runner.is_circuit_open() is False
    finally:
        srv.shutdown()
        srv.server_close()


def test_exported_json_schema_is_in_sync() -> None:
    schema_file = REPO_ROOT / "docs" / "agent.schema.json"
    assert schema_file.is_file()
    on_disk = json.loads(schema_file.read_text(encoding="utf-8"))
    assert on_disk == export_json_schema()


def test_cli_init_scaffolds_valid_declarative_and_graph_agents(tmp_path: Path) -> None:
    agents_dir = tmp_path / "agents"
    for kind, name in (("declarative", "new-decl"), ("graph", "new-graph")):
        assert cli_main(["init", name, "--kind", kind, "--agents-dir", str(agents_dir)]) == 0
        target = agents_dir / name
        assert cli_main(["validate", "--agent-dir", str(target)]) == 0
        assert cli_main(["doctor", "--agent-dir", str(target)]) == 0
        assert cli_main(["run-once", "--agent-dir", str(target), "--dry-run"]) == 0
