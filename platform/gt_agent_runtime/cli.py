"""CLI entrypoint for gt-agent-runtime v0.5.1 (init, validate, doctor, run-once, replay, serve)."""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path

from .engine import assemble_prompt_and_rules, execute_once, load_graph_entrypoint
from .runner import AgentServiceRunner
from .schema import AGENT_NAME_RE, export_json_schema, load_and_validate_agent
from .secrets import load_secrets
from .state import InboxEvent
from .trace import load_trace_for_replay


def cmd_init(name: str, *, kind: str, agents_dir: Path) -> int:
    """Scaffold a valid, ready-to-edit agent folder under agents/<name>/."""
    if not AGENT_NAME_RE.match(name):
        print(f"ERROR: invalid agent name {name!r}; must match {AGENT_NAME_RE.pattern}", file=sys.stderr)
        return 1
    target = agents_dir / name
    if target.exists():
        print(f"ERROR: target directory already exists: {target}", file=sys.stderr)
        return 1

    (target / "rules").mkdir(parents=True, exist_ok=True)

    runtime_block = (
        "  kind: declarative\n"
        if kind == "declarative"
        else '  kind: graph\n  entrypoint: "graph.py:run_pipeline"\n'
    )
    schema_line = 'schema_file: "schema.json"\n' if kind == "declarative" else ""

    manifest = (
        "# yaml-language-server: $schema=../../docs/agent.schema.json\n"
        "schema_version: 1\n"
        f"name: {name}\n"
        f"description: Агент {name} (описание назначения)\n"
        "owner: team-1c\n"
        "enabled: false  # переключите на true, когда агент готов к поднятию контейнера\n"
        "mode_live: false\n\n"
        "runtime:\n"
        f"{runtime_block}"
        "  mode: schedule\n"
        '  schedule: "*/15 * * * *"\n'
        "  drain_timeout_s: 900\n"
        "  resources:\n"
        '    cpus: "1.0"\n'
        '    memory: "1g"\n\n'
        "llm:\n"
        '  base_url: "http://gt-llm-gateway:8060/v1"\n'
        '  model: "deepseek-v4.1-flash"\n'
        '  api_key_secret: "LLM_GATEWAY_KEY"\n'
        "  limits:\n"
        "    max_cost_usd: 15.0\n"
        "    max_daily_cost_usd: 100.0\n"
        "    max_total_tokens: 5000000\n"
        "    max_output_tokens: 16000\n"
        "    output_retries: 3\n"
        "    max_requests: 60\n"
        "    max_tool_calls: 80\n"
        "    max_tool_result_chars: 64000\n"
        "    timeout_s: 1800\n\n"
        "mcp:\n"
        '  networks: ["gt-mcp-internal", "onec-vecgraph_default"]\n'
        "  servers:\n"
        "    - name: yandex-tracker\n"
        '      url: "http://yandex-tracker-mcp-read:8044/mcp"\n'
        '      token_secret: "TRACKER_MCP_TOKEN"\n'
        "      allowed_tools:\n"
        "        - issue_get\n"
        "        - issue_get_comments\n"
        "        - issues_find\n"
        "    - name: onec-lite\n"
        '      url: "http://onec_lite:8010/mcp"\n'
        "      allowed_tools:\n"
        "        - list_workspaces\n"
        "        - fts_search\n"
        "        - read_routine\n\n"
        'prompt_file: "prompt.md"\n'
        f"{schema_line}"
        'rules_dir: "rules"\n'
    )
    (target / "agent.yaml").write_text(manifest, encoding="utf-8")
    (target / "prompt.md").write_text(
        f"# Системный промпт агента {name}\n\nОпиши задачу, входные данные и критерии качества.\n",
        encoding="utf-8",
    )
    (target / "rules" / "00-main.md").write_text(
        "# Правила проверки\n\n1. Опирайся только на факты из MCP-инструментов.\n",
        encoding="utf-8",
    )
    (target / "secrets.enc.yaml.example").write_text(
        "# Скопируй в secrets.enc.yaml и зашифруй: sops -e -i agents/" + name + "/secrets.enc.yaml\n"
        'LLM_GATEWAY_KEY: "replace-me"\n'
        'TRACKER_MCP_TOKEN: "replace-me"\n',
        encoding="utf-8",
    )

    if kind == "declarative":
        (target / "schema.json").write_text(
            json.dumps(
                {
                    "$schema": "https://json-schema.org/draft/2020-12/schema",
                    "type": "object",
                    "required": ["verdict", "summary"],
                    "properties": {
                        "verdict": {"type": "string", "enum": ["ok", "needs_attention"]},
                        "summary": {"type": "string"},
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    else:
        (target / "graph.py").write_text(
            '"""Custom multi-step agent logic using gt-agent-runtime SDK."""\n\n'
            "from __future__ import annotations\n"
            "from typing import Any\n"
            "from pydantic import BaseModel\n"
            "from gt_agent_runtime.engine import RunContext\n\n\n"
            "class StepVerdict(BaseModel):\n"
            "    verdict: str\n"
            "    summary: str\n\n\n"
            "def run_pipeline(ctx: RunContext) -> dict[str, Any]:\n"
            '    run_key = f"ev:{ctx.event.id}" if ctx.event and ctx.event.id else "manual"\n'
            "    if ctx.dry_run:\n"
            '        return {"dry_run": True, "agent": ctx.spec.name, "rules_sha256": ctx.rules_sha256}\n\n'
            "    # Checkpoint expensive LLM steps in SQLite so retries never double-pay\n"
            "    assert ctx.checkpoints is not None\n"
            "    verdict_dict = ctx.checkpoints.run_step(\n"
            "        run_key,\n"
            '        "analyze",\n'
            '        lambda: ctx.run_llm("Проанализируй входные данные", output_type=StepVerdict).model_dump(),\n'
            "    )\n"
            "    return verdict_dict\n",
            encoding="utf-8",
        )

    load_and_validate_agent(target)
    print(f"CREATED {target} (kind={kind})")
    return 0


def cmd_validate(agent_dir: Path) -> int:
    spec = load_and_validate_agent(agent_dir)
    print(
        f"OK {spec.name} (kind={spec.runtime.kind}, mode={spec.runtime.mode}, enabled={spec.enabled})"
    )
    return 0


def cmd_validate_all(agents_dir: Path) -> int:
    if not agents_dir.is_dir():
        print(f"ERROR: agents directory not found: {agents_dir}", file=sys.stderr)
        return 1
    dirs = sorted(p for p in agents_dir.iterdir() if p.is_dir() and not p.name.startswith("."))
    if not dirs:
        print("WARN: no agent directories found")
        return 0
    errors = 0
    for d in dirs:
        try:
            cmd_validate(d)
        except Exception as exc:
            errors += 1
            print(f"FAIL {d.name}: {exc}", file=sys.stderr)
    return 1 if errors else 0


def cmd_doctor(agent_dir: Path, *, require_secrets: bool = False) -> int:
    spec = load_and_validate_agent(agent_dir)
    prompt, rules_sha = assemble_prompt_and_rules(agent_dir, spec)
    if spec.runtime.kind == "graph" and spec.runtime.entrypoint:
        load_graph_entrypoint(agent_dir, spec.runtime.entrypoint)

    secrets = load_secrets()
    missing = sorted(k for k in spec.required_secret_keys() if not secrets.has(k))
    if require_secrets and missing:
        print(f"FAIL doctor {spec.name}: missing required secrets {missing}", file=sys.stderr)
        return 1

    report = {
        "status": "ok",
        "agent": spec.name,
        "kind": spec.runtime.kind,
        "mode": spec.runtime.mode,
        "rules_sha256": rules_sha,
        "prompt_chars": len(prompt),
        "has_schema": spec.schema_file is not None,
        "mcp_servers": [s.name for s in spec.mcp.servers],
        "missing_secrets": missing,
    }
    print(json.dumps(report, ensure_ascii=False))
    return 0


def cmd_run_once(agent_dir: Path, *, dry_run: bool) -> int:
    spec = load_and_validate_agent(agent_dir)
    secrets = load_secrets()
    res = execute_once(agent_dir, spec, secrets, dry_run=dry_run)
    print(json.dumps(res.__dict__, ensure_ascii=False, indent=2))
    return 0 if res.status in ("ok", "dry_run", "skipped") else 1


def cmd_replay(agent_dir: Path, trace_file: Path, *, dry_run: bool) -> int:
    spec = load_and_validate_agent(agent_dir)
    secrets = load_secrets()
    loaded = load_trace_for_replay(trace_file)
    replay_ev = InboxEvent(
        id=0,
        agent=spec.name,
        kind=str(loaded.get("event_kind") or "replay"),
        payload=dict(loaded.get("payload") or {}),
        dedupe_key=None,
        created_at="",
        attempts=1,
        thread_id=loaded.get("thread_id"),
    )
    res = execute_once(
        agent_dir,
        spec,
        secrets,
        dry_run=dry_run,
        payload=replay_ev.payload,
        event=replay_ev,
    )
    summary = {
        "original_rules_sha256": loaded.get("original_rules_sha256"),
        "replay_rules_sha256": res.rules_sha256,
        "result": res.__dict__,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if res.status in ("ok", "dry_run", "skipped") else 1


def cmd_serve(agent_dir: Path, *, port: int) -> int:
    spec = load_and_validate_agent(agent_dir)
    secrets = load_secrets()
    runner = AgentServiceRunner(agent_dir, spec, secrets, port=port)
    runner.serve_forever()
    return 0


def cmd_healthcheck(port: int) -> int:
    url = f"http://127.0.0.1:{port}/healthz"
    with urllib.request.urlopen(url, timeout=3) as resp:
        return 0 if resp.status == 200 else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gt-agent")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Scaffold a new agent folder under agents/<name>")
    p_init.add_argument("name", help="Agent name (lowercase kebab-case, e.g. my-checker)")
    p_init.add_argument("--kind", choices=["declarative", "graph"], default="declarative")
    p_init.add_argument("--agents-dir", type=Path, default=Path("agents"))

    p_val = sub.add_parser("validate", help="Validate one agent directory")
    p_val.add_argument("--agent-dir", type=Path, required=True)

    p_vall = sub.add_parser("validate-all", help="Validate all agents under --agents-dir")
    p_vall.add_argument("--agents-dir", type=Path, default=Path("agents"))

    p_doc = sub.add_parser("doctor", help="Run offline self-check for an agent")
    p_doc.add_argument("--agent-dir", type=Path, required=True)
    p_doc.add_argument("--require-secrets", action="store_true")

    p_once = sub.add_parser("run-once", help="Execute a single agent cycle")
    p_once.add_argument("--agent-dir", type=Path, required=True)
    p_once.add_argument("--dry-run", action="store_true")

    p_rep = sub.add_parser("replay", help="Replay a saved .jsonl run trace locally")
    p_rep.add_argument("--agent-dir", type=Path, required=True)
    p_rep.add_argument("--trace-file", type=Path, required=True)
    p_rep.add_argument("--dry-run", action="store_true")

    p_srv = sub.add_parser("serve", help="Run agent container loop + /healthz")
    p_srv.add_argument("--agent-dir", type=Path, required=True)
    p_srv.add_argument("--port", type=int, default=8080)

    p_hc = sub.add_parser("healthcheck", help="Probe local /healthz")
    p_hc.add_argument("--port", type=int, default=8080)

    sub.add_parser("export-schema", help="Print JSON Schema for agent.yaml")

    args = parser.parse_args(argv)
    if args.command == "init":
        return cmd_init(args.name, kind=args.kind, agents_dir=args.agents_dir)
    if args.command == "validate":
        return cmd_validate(args.agent_dir)
    if args.command == "validate-all":
        return cmd_validate_all(args.agents_dir)
    if args.command == "doctor":
        return cmd_doctor(args.agent_dir, require_secrets=args.require_secrets)
    if args.command == "run-once":
        return cmd_run_once(args.agent_dir, dry_run=args.dry_run)
    if args.command == "replay":
        return cmd_replay(args.agent_dir, args.trace_file, dry_run=args.dry_run)
    if args.command == "serve":
        return cmd_serve(args.agent_dir, port=args.port)
    if args.command == "healthcheck":
        return cmd_healthcheck(args.port)
    if args.command == "export-schema":
        print(json.dumps(export_json_schema(), ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
