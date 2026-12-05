"""Offline unit & integration tests for gt-agent-runtime and hardened GitOpsReconciler."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "platform"))
sys.path.insert(0, str(REPO_ROOT / "deployer"))

from gt_agent_runtime.cli import main as cli_main  # noqa: E402
from gt_agent_runtime.engine import classify_error, execute_once  # noqa: E402
from gt_agent_runtime.ledger import RunLedger  # noqa: E402
from gt_agent_runtime.mcp_client import truncate_tool_output  # noqa: E402
from gt_agent_runtime.schema import load_and_validate_agent  # noqa: E402
from gt_agent_runtime.secrets import SecretStore, load_secrets  # noqa: E402
from reconciler import DeployerConfig, GitOpsReconciler, compute_agent_fingerprint  # noqa: E402


class FakeRunner:
    """Mocks docker & sops CLI calls to test full hardened reconciler lifecycle offline."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.base_image_id = "sha256:base-v1"
        self.sops_payload = "LLM_GATEWAY_KEY: test-key-v1\nTRACKER_MCP_TOKEN: test-tok-v1\n"
        self.fail_health_on_image: str | None = None
        self.fail_sops = False
        self.busy_containers: set[str] = set()
        self.running_images: dict[str, str] = {}
        self.container_status_override: dict[str, str] = {}
        self.built_images: list[str] = []

    def run(
        self, cmd: list[str], *, check: bool = True, capture_output: bool = True
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        if cmd[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{self.base_image_id}\n", stderr="")
        if cmd[:2] == ["sops", "-d"]:
            if self.fail_sops:
                raise subprocess.CalledProcessError(1, cmd, stderr="sops decrypt failed")
            return subprocess.CompletedProcess(cmd, 0, stdout=self.sops_payload, stderr="")
        if cmd[:2] == ["docker", "build"]:
            tag = cmd[cmd.index("-t") + 1]
            self.built_images.append(tag)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["docker", "images"]:
            repo = cmd[2]
            matching = [t for t in self.built_images if t.startswith(f"{repo}:")]
            return subprocess.CompletedProcess(cmd, 0, stdout="\n".join(matching) + "\n", stderr="")
        if cmd[:2] == ["docker", "rmi"]:
            tag = cmd[2]
            if tag in self.built_images:
                self.built_images.remove(tag)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["docker", "exec"]:
            cname = cmd[2]
            body = json.dumps({"ok": True, "busy": cname in self.busy_containers})
            return subprocess.CompletedProcess(cmd, 0, stdout=body + "\n", stderr="")
        if cmd[:2] == ["docker", "run"] and "-d" in cmd:
            cname = cmd[cmd.index("--name") + 1]
            img = cmd[cmd.index("serve") - 1]
            self.running_images[cname] = img
            self.container_status_override.pop(cname, None)
            return subprocess.CompletedProcess(cmd, 0, stdout="container-id\n", stderr="")
        if cmd[:2] == ["docker", "inspect"]:
            cname = cmd[-1]
            if cname in self.container_status_override:
                st = self.container_status_override[cname]
                rc = 1 if st == "missing" else 0
                return subprocess.CompletedProcess(cmd, rc, stdout="" if rc else f"{st}\n", stderr="")
            img = self.running_images.get(cname, "")
            if not img:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="No such object")
            if self.fail_health_on_image and self.fail_health_on_image in img:
                return subprocess.CompletedProcess(cmd, 0, stdout="unhealthy\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="healthy\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")


def test_validate_demo_agents() -> None:
    rc = cli_main(["validate-all", "--agents-dir", str(REPO_ROOT / "agents")])
    assert rc == 0


def test_security_guard_rejects_write_tools_by_default(tmp_path: Path) -> None:
    agent_dir = tmp_path / "bad-agent"
    agent_dir.mkdir()
    (agent_dir / "prompt.md").write_text("hi", encoding="utf-8")
    (agent_dir / "agent.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "name": "bad-agent",
                "runtime": {"kind": "declarative", "mode": "schedule", "schedule": "*/5 * * * *"},
                "llm": {
                    "base_url": "http://gt-llm-gateway:8060/v1",
                    "model": "deepseek",
                    "api_key_secret": "LLM_KEY",
                    "limits": {"max_cost_usd": 5.0, "max_total_tokens": 100000},
                },
                "mcp": {
                    "networks": ["gt-mcp-internal"],
                    "servers": [
                        {
                            "name": "tracker",
                            "url": "http://tracker:8020/mcp",
                            "allowed_tools": ["issue_get", "create_issue"],
                        }
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="write-like tools"):
        load_and_validate_agent(agent_dir)


def test_security_guard_rejects_inline_token(tmp_path: Path) -> None:
    agent_dir = tmp_path / "leaky-agent"
    agent_dir.mkdir()
    (agent_dir / "prompt.md").write_text("hi", encoding="utf-8")
    (agent_dir / "agent.yaml").write_text(
        "schema_version: 1\n"
        "name: leaky-agent\n"
        "description: 'sk-1234567890abcdefghijklmno'\n"
        "runtime:\n  kind: declarative\n  mode: watcher\n"
        "llm:\n  base_url: http://gw/v1\n  model: m\n  api_key_secret: LLM_KEY\n"
        "  limits:\n    max_cost_usd: 5\n    max_total_tokens: 1000\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Suspicious inline token"):
        load_and_validate_agent(agent_dir)


def test_secrets_loader_rejects_undecrypted_sops(tmp_path: Path) -> None:
    sec_file = tmp_path / "agent.yaml"
    sec_file.write_text("LLM_KEY: ENC[AES256_GCM,...]\nsops:\n  version: 3.8.1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not decrypted"):
        load_secrets(sec_file)


def test_tool_output_truncation_and_error_classification() -> None:
    short = truncate_tool_output("hello", 100)
    assert short == "hello"

    long_str = truncate_tool_output("A" * 500, 100)
    assert long_str.startswith("A" * 100)
    assert "TRUNCATED" in long_str and "omitted 400 chars" in long_str

    long_dict = truncate_tool_output({"data": "B" * 300}, 50)
    assert isinstance(long_dict, str) and "TRUNCATED JSON" in long_dict

    assert classify_error(TimeoutError("deadline")) == "timeout"
    assert classify_error(RuntimeError("HTTP 401 Unauthorized")) == "auth_error"
    assert classify_error(RuntimeError("HTTP 403 Forbidden")) == "auth_error"
    assert classify_error(RuntimeError("Token limit exceeded")) == "budget_exceeded"


def test_sqlite_ledger_records_and_counts_failures(tmp_path: Path) -> None:
    ledger = RunLedger(tmp_path / "ledger.db")
    ledger.record(
        agent="demo",
        status="ok",
        started_at="2026-12-02T10:00:00Z",
        finished_at="2026-12-02T10:00:01Z",
        duration_ms=1000,
        rules_sha256="abc",
    )
    assert ledger.consecutive_failures("demo") == 0
    for _ in range(2):
        ledger.record(
            agent="demo",
            status="error",
            started_at="2026-12-02T10:01:00Z",
            finished_at="2026-12-02T10:01:01Z",
            duration_ms=500,
            rules_sha256="abc",
            error_class="auth_error",
            error="401",
        )
    assert ledger.consecutive_failures("demo") == 2
    assert len(ledger.recent("demo")) == 3


def test_dry_run_declarative_and_hybrid_agents() -> None:
    bug_dir = REPO_ROOT / "agents" / "bug-triage-demo"
    bug_spec = load_and_validate_agent(bug_dir)
    bug_res = execute_once(bug_dir, bug_spec, SecretStore({}), dry_run=True)
    assert bug_res.status == "dry_run"
    assert bug_res.output["mcp_servers"] == ["yandex-tracker", "onec-lite"]

    rev_dir = REPO_ROOT / "agents" / "code-review-demo"
    rev_spec = load_and_validate_agent(rev_dir)
    rev_res = execute_once(rev_dir, rev_spec, SecretStore({}), dry_run=True)
    assert rev_res.status == "dry_run"
    assert rev_res.output["phases"] == [
        "prepare_context",
        "primary_review",
        "verify_findings",
        "publish_dry_run",
    ]


def test_hardened_reconciler_full_lifecycle(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(REPO_ROOT / "deployer", repo / "deployer")
    shutil.copytree(REPO_ROOT / "agents" / "bug-triage-demo", repo / "agents" / "bug-triage-demo")
    (repo / "agents" / "bug-triage-demo" / "secrets.enc.yaml").write_text("sops: v1\n", encoding="utf-8")

    state_dir = tmp_path / "state"
    runner = FakeRunner()
    rec = GitOpsReconciler(DeployerConfig(repo_dir=repo, state_dir=state_dir), runner=runner)

    # 1. Initial deploy -> verifies --network, --log-opt, and 0600 secrets mount
    res1 = rec.reconcile()
    assert len(res1) == 1 and res1[0].action == "deploy"
    img_v1 = res1[0].image
    secret_file = state_dir / "secrets" / "bug-triage-demo.yaml"
    assert "test-key-v1" in secret_file.read_text(encoding="utf-8")
    run_cmd = [c for c in runner.calls if c[:2] == ["docker", "run"] and "-d" in c][-1]
    assert "--network" in run_cmd and "gt-mcp-internal" in run_cmd
    assert "max-size=20m" in run_cmd

    # 2. Unchanged + healthy -> noop
    assert rec.reconcile()[0].action == "noop"

    # 3. Drift detection: container externally removed -> self-healed!
    runner.container_status_override["gt-agent-bug-triage-demo"] = "missing"
    res_heal = rec.reconcile()
    assert res_heal[0].action == "healed"
    assert res_heal[0].image == img_v1

    # 4. Base image update (platform/ changed) while container is busy -> deferred!
    runner.base_image_id = "sha256:base-v2"
    runner.busy_containers.add("gt-agent-bug-triage-demo")
    res_defer = rec.reconcile()
    assert res_defer[0].action == "deferred"

    # 5. Container becomes idle -> deploys new image on base-v2
    runner.busy_containers.discard("gt-agent-bug-triage-demo")
    runner.sops_payload = "LLM_GATEWAY_KEY: test-key-v2\nTRACKER_MCP_TOKEN: test-tok-v2\n"
    res_v2 = rec.reconcile()
    assert res_v2[0].action == "deploy"
    img_v2 = res_v2[0].image
    assert img_v2 != img_v1
    assert "test-key-v2" in secret_file.read_text(encoding="utf-8")

    # 6. Broken v3 fails healthcheck -> rolls back to img_v2 AND restores v2 secrets!
    (repo / "agents" / "bug-triage-demo" / "prompt.md").write_text("broken v3\n", encoding="utf-8")
    fp_v3 = compute_agent_fingerprint(
        repo / "agents" / "bug-triage-demo", base_image_id=runner.base_image_id
    )
    runner.sops_payload = "LLM_GATEWAY_KEY: broken-v3\nTRACKER_MCP_TOKEN: broken-v3\n"
    runner.fail_health_on_image = fp_v3
    res_rb = rec.reconcile()
    assert res_rb[0].action == "rolled_back"
    assert res_rb[0].image == img_v2
    assert "test-key-v2" in secret_file.read_text(encoding="utf-8")

    # 7. Successful v4 deploy prunes old img_v1 (keeps only 2 tags: current v4 + prev v2)
    runner.fail_health_on_image = None
    (repo / "agents" / "bug-triage-demo" / "prompt.md").write_text("good v4\n", encoding="utf-8")
    res_v4 = rec.reconcile()
    assert res_v4[0].action == "deploy"
    assert img_v1 not in runner.built_images
    assert res_v4[0].image in runner.built_images

    # 8. Disable agent -> container removed
    manifest = repo / "agents" / "bug-triage-demo" / "agent.yaml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace("enabled: true", "enabled: false"),
        encoding="utf-8",
    )
    assert rec.reconcile()[0].action == "remove"
