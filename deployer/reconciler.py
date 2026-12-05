"""Hardened GitOps reconciler: 1 folder in agents/<name>/ -> 1 isolated Docker container.

Features:
- Includes base image ID in fingerprint so platform/ updates roll out to all agents.
- Atomic SOPS secret rotation (.new -> doctor -> .prev backup -> promote / rollback).
- Non-blocking idle-gate: checks /healthz busy flag and defers active agents to next tick.
- Drift detection: self-heals containers that were stopped/removed externally.
- Disk protection: --log-opt rotation + prunes old agent image tags (keeps 2: current + prev).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "platform") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "platform"))

from gt_agent_runtime.schema import AgentSpec, load_and_validate_agent  # noqa: E402

EXCLUDED_HASH_NAMES = {"__pycache__", ".pytest_cache", ".DS_Store"}


def compute_agent_fingerprint(agent_dir: Path, *, base_image_id: str = "") -> str:
    """Deterministic SHA-256 fingerprint of all files in agent_dir + base_image_id."""
    hasher = hashlib.sha256()
    if base_image_id:
        hasher.update(b"BASE_IMAGE:")
        hasher.update(base_image_id.encode("utf-8"))
        hasher.update(b"\0")
    for path in sorted(agent_dir.rglob("*")):
        if any(
            part in EXCLUDED_HASH_NAMES or part.startswith(".")
            for part in path.relative_to(agent_dir).parts
        ):
            continue
        if path.is_file():
            rel = path.relative_to(agent_dir).as_posix()
            hasher.update(rel.encode("utf-8"))
            hasher.update(b"\0")
            hasher.update(path.read_bytes())
            hasher.update(b"\0")
    return hasher.hexdigest()[:12]


class CommandRunner(Protocol):
    def run(
        self, cmd: list[str], *, check: bool = True, capture_output: bool = True
    ) -> subprocess.CompletedProcess[str]:
        ...


class SubprocessRunner:
    def run(
        self, cmd: list[str], *, check: bool = True, capture_output: bool = True
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(cmd, check=check, capture_output=capture_output, text=True)


@dataclass
class DeployerConfig:
    repo_dir: Path
    state_dir: Path = Path("/var/lib/gt-agents")
    base_image: str = "gt-agent-runtime:latest"
    allowed_ro_mounts: dict[str, Path] = field(default_factory=dict)
    health_wait_s: int = 25
    keep_images_per_agent: int = 2


@dataclass
class ReconcileAction:
    agent: str
    action: str  # "deploy" | "healed" | "deferred" | "noop" | "remove" | "error" | "rolled_back"
    fingerprint: str | None = None
    image: str | None = None
    detail: str = ""


class GitOpsReconciler:
    def __init__(
        self,
        config: DeployerConfig,
        *,
        runner: CommandRunner | None = None,
    ) -> None:
        self.config = config
        self.runner = runner or SubprocessRunner()
        self.agents_dir = config.repo_dir / "agents"
        self.dockerfile_tmpl = config.repo_dir / "deployer" / "Dockerfile.agent.tmpl"
        self.state_file = config.state_dir / "state.json"

    def _load_state(self) -> dict[str, dict[str, Any]]:
        if not self.state_file.is_file():
            return {}
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def _save_state(self, state: dict[str, dict[str, Any]]) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.state_file)

    def _get_base_image_id(self) -> str:
        res = self.runner.run(
            ["docker", "image", "inspect", "--format", "{{.Id}}", self.config.base_image],
            check=False,
        )
        return (res.stdout or "").strip() if res.returncode == 0 else ""

    def _secret_paths(self, name: str) -> tuple[Path, Path, Path]:
        secrets_dir = self.config.state_dir / "secrets"
        return (
            secrets_dir / f"{name}.yaml",
            secrets_dir / f"{name}.yaml.new",
            secrets_dir / f"{name}.yaml.prev",
        )

    def _stage_decrypted_secrets(self, agent_dir: Path, name: str) -> Path | None:
        """Decrypt secrets.enc.yaml to <name>.yaml.new (0600) without clobbering active secrets."""
        enc_file = agent_dir / "secrets.enc.yaml"
        if not enc_file.is_file():
            return None
        _active, staged, _prev = self._secret_paths(name)
        staged.parent.mkdir(parents=True, exist_ok=True)
        res = self.runner.run(["sops", "-d", str(enc_file)], check=True, capture_output=True)
        staged.write_text(res.stdout, encoding="utf-8")
        try:
            os.chmod(staged, 0o600)
        except OSError:
            pass
        return staged

    def _promote_staged_secrets(self, name: str, staged: Path | None) -> Path | None:
        """Atomically promote .new -> active while saving previous active to .prev."""
        if staged is None:
            return None
        active, _staged, prev = self._secret_paths(name)
        if active.is_file():
            shutil.copy2(active, prev)
            try:
                os.chmod(prev, 0o600)
            except OSError:
                pass
        os.replace(staged, active)
        try:
            os.chmod(active, 0o600)
        except OSError:
            pass
        return active

    def _restore_prev_secrets(self, name: str) -> Path | None:
        active, staged, prev = self._secret_paths(name)
        if staged.is_file():
            staged.unlink(missing_ok=True)
        if prev.is_file():
            os.replace(prev, active)
            try:
                os.chmod(active, 0o600)
            except OSError:
                pass
        return active if active.is_file() else None

    def _build_agent_image(self, agent_dir: Path, image_tag: str) -> None:
        with tempfile.TemporaryDirectory(prefix="gt-agent-build-") as tmp:
            ctx = Path(tmp) / "ctx"
            shutil.copytree(
                agent_dir,
                ctx,
                ignore=shutil.ignore_patterns(
                    "__pycache__", "*.pyc", "secrets.enc.yaml", "secrets.yaml"
                ),
            )
            dockerfile = ctx / "Dockerfile"
            shutil.copyfile(self.dockerfile_tmpl, dockerfile)
            self.runner.run(
                [
                    "docker",
                    "build",
                    "--build-arg",
                    f"BASE_IMAGE={self.config.base_image}",
                    "-t",
                    image_tag,
                    str(ctx),
                ],
                check=True,
            )

    def _user_flag(self) -> list[str]:
        if hasattr(os, "getuid") and hasattr(os, "getgid"):
            return ["--user", f"{os.getuid()}:{os.getgid()}"]
        return []

    def _run_doctor_in_image(self, image_tag: str, secret_file: Path | None) -> None:
        cmd = ["docker", "run", "--rm", "--network", "none", *self._user_flag()]
        if secret_file:
            cmd += ["-v", f"{secret_file}:/run/secrets/agent.yaml:ro"]
        cmd += [image_tag, "doctor", "--agent-dir", "/app/agent"]
        if secret_file:
            cmd += ["--require-secrets"]
        self.runner.run(cmd, check=True)

    def _container_name(self, name: str) -> str:
        return f"gt-agent-{name}"

    def _inspect_container_status(self, name: str) -> str:
        cname = self._container_name(name)
        res = self.runner.run(
            [
                "docker",
                "inspect",
                "--format",
                "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}",
                cname,
            ],
            check=False,
        )
        if res.returncode != 0:
            return "missing"
        return (res.stdout or "").strip() or "missing"

    def _is_container_busy(self, name: str) -> bool:
        """Non-blocking idle-gate: probe /healthz inside running container."""
        cname = self._container_name(name)
        res = self.runner.run(
            [
                "docker",
                "exec",
                cname,
                "python",
                "-c",
                "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3).read().decode())",
            ],
            check=False,
        )
        if res.returncode != 0:
            return False
        try:
            payload = json.loads((res.stdout or "").strip())
            return bool(payload.get("busy", False))
        except Exception:
            return False

    def _stop_and_remove_container(self, name: str, drain_timeout_s: int) -> None:
        cname = self._container_name(name)
        self.runner.run(["docker", "stop", "-t", str(drain_timeout_s), cname], check=False)
        self.runner.run(["docker", "rm", "-f", cname], check=False)

    def _start_container(self, spec: AgentSpec, image_tag: str, secret_file: Path | None) -> None:
        cname = self._container_name(spec.name)
        data_dir = self.config.state_dir / "data" / spec.name
        data_dir.mkdir(parents=True, exist_ok=True)

        primary_net = spec.mcp.networks[0] if spec.mcp.networks else "gt-mcp-internal"
        cmd = [
            "docker",
            "run",
            "-d",
            "--name",
            cname,
            *self._user_flag(),
            "--restart",
            "unless-stopped",
            "--log-driver",
            "json-file",
            "--log-opt",
            "max-size=20m",
            "--log-opt",
            "max-file=3",
            "--network",
            primary_net,
            "--cpus",
            spec.runtime.resources.cpus,
            "--memory",
            spec.runtime.resources.memory,
            "-v",
            f"{data_dir}:/data",
            "--label",
            "gt.managed=true",
            "--label",
            f"gt.agent={spec.name}",
        ]
        if secret_file:
            cmd += ["-v", f"{secret_file}:/run/secrets/agent.yaml:ro"]

        for alias in spec.runtime.read_only_mounts:
            host_path = self.config.allowed_ro_mounts.get(alias)
            if host_path is None:
                raise ValueError(
                    f"Agent {spec.name!r} requested read_only_mount {alias!r}, "
                    "which is not in host allowlist"
                )
            cmd += ["-v", f"{host_path}:/mnt/ro/{alias}:ro"]

        cmd += [image_tag, "serve", "--agent-dir", "/app/agent"]
        self.runner.run(cmd, check=True)

        for extra_net in spec.mcp.networks[1:]:
            self.runner.run(["docker", "network", "connect", extra_net, cname], check=True)

    def _wait_healthy(self, name: str) -> bool:
        deadline = time.monotonic() + self.config.health_wait_s
        while time.monotonic() < deadline:
            status = self._inspect_container_status(name)
            if status in ("healthy", "running"):
                return True
            if status in ("unhealthy", "exited", "dead", "missing"):
                return False
            time.sleep(1.0)
        return False

    def _prune_old_images(self, name: str, keep_tags: list[str]) -> None:
        repo = f"gt-agent-{name}"
        res = self.runner.run(
            ["docker", "images", repo, "--format", "{{.Repository}}:{{.Tag}}"],
            check=False,
        )
        if res.returncode != 0:
            return
        keep_set = {t for t in keep_tags if t}
        for line in (res.stdout or "").splitlines():
            tag = line.strip()
            if tag and tag not in keep_set and not tag.endswith(":<none>"):
                self.runner.run(["docker", "rmi", tag], check=False)

    def reconcile(self, *, plan_only: bool = False) -> list[ReconcileAction]:
        state = self._load_state()
        actions: list[ReconcileAction] = []
        seen_enabled: set[str] = set()
        base_image_id = self._get_base_image_id()

        agent_dirs = (
            sorted(
                p for p in self.agents_dir.iterdir() if p.is_dir() and not p.name.startswith(".")
            )
            if self.agents_dir.is_dir()
            else []
        )

        for agent_dir in agent_dirs:
            try:
                spec = load_and_validate_agent(agent_dir)
            except Exception as exc:
                actions.append(
                    ReconcileAction(agent=agent_dir.name, action="error", detail=str(exc))
                )
                continue

            if not spec.enabled:
                continue

            seen_enabled.add(spec.name)
            fp = compute_agent_fingerprint(agent_dir, base_image_id=base_image_id)
            prev = state.get(spec.name)

            # Unchanged fingerprint: verify live container state (drift detection / self-heal)
            if prev and prev.get("fingerprint") == fp:
                if plan_only:
                    actions.append(
                        ReconcileAction(
                            agent=spec.name, action="noop", fingerprint=fp, image=prev.get("image")
                        )
                    )
                    continue
                live_status = self._inspect_container_status(spec.name)
                if live_status in ("healthy", "running", "starting"):
                    actions.append(
                        ReconcileAction(
                            agent=spec.name, action="noop", fingerprint=fp, image=prev.get("image")
                        )
                    )
                    continue
                # Drift detected: container missing/stopped/unhealthy -> self-heal
                prev_img = prev["image"]
                active_secret, _, _ = self._secret_paths(spec.name)
                self._stop_and_remove_container(spec.name, 10)
                self._start_container(
                    spec, prev_img, active_secret if active_secret.is_file() else None
                )
                healed = self._wait_healthy(spec.name)
                actions.append(
                    ReconcileAction(
                        agent=spec.name,
                        action="healed" if healed else "error",
                        fingerprint=fp,
                        image=prev_img,
                        detail=f"Recovered from container status={live_status}",
                    )
                )
                continue

            image_tag = f"gt-agent-{spec.name}:{fp}"
            if plan_only:
                actions.append(
                    ReconcileAction(
                        agent=spec.name,
                        action="deploy",
                        fingerprint=fp,
                        image=image_tag,
                        detail="planned",
                    )
                )
                continue

            prev_image = prev.get("image") if prev else None
            # Non-blocking idle-gate: if existing container is mid-run, defer to next tick
            if prev_image and self._is_container_busy(spec.name):
                actions.append(
                    ReconcileAction(
                        agent=spec.name,
                        action="deferred",
                        fingerprint=fp,
                        image=image_tag,
                        detail="Container is busy; deferred to next tick",
                    )
                )
                continue

            staged_secret: Path | None = None
            promoted = False
            try:
                staged_secret = self._stage_decrypted_secrets(agent_dir, spec.name)
                self._build_agent_image(agent_dir, image_tag)
                self._run_doctor_in_image(image_tag, staged_secret)

                active_secret = self._promote_staged_secrets(spec.name, staged_secret)
                promoted = True

                self._stop_and_remove_container(spec.name, spec.runtime.drain_timeout_s)
                self._start_container(spec, image_tag, active_secret)

                if not self._wait_healthy(spec.name):
                    raise RuntimeError(
                        f"Container {self._container_name(spec.name)} failed healthcheck"
                    )

                state[spec.name] = {
                    "fingerprint": fp,
                    "image": image_tag,
                    "prev_image": prev_image,
                    "drain_timeout_s": spec.runtime.drain_timeout_s,
                }
                self._prune_old_images(
                    spec.name, [image_tag, prev_image or ""] if self.config.keep_images_per_agent >= 2 else [image_tag]
                )
                actions.append(
                    ReconcileAction(
                        agent=spec.name, action="deploy", fingerprint=fp, image=image_tag
                    )
                )
            except Exception as exc:
                if prev_image:
                    restored_secret = (
                        self._restore_prev_secrets(spec.name)
                        if promoted
                        else (self._secret_paths(spec.name)[0] if self._secret_paths(spec.name)[0].is_file() else None)
                    )
                    if staged_secret and staged_secret.is_file():
                        staged_secret.unlink(missing_ok=True)
                    self._stop_and_remove_container(spec.name, 10)
                    self._start_container(spec, prev_image, restored_secret)
                    actions.append(
                        ReconcileAction(
                            agent=spec.name,
                            action="rolled_back",
                            fingerprint=fp,
                            image=prev_image,
                            detail=f"Deploy failed ({exc}); rolled back to {prev_image}",
                        )
                    )
                else:
                    if staged_secret and staged_secret.is_file():
                        staged_secret.unlink(missing_ok=True)
                    self._stop_and_remove_container(spec.name, 5)
                    actions.append(
                        ReconcileAction(
                            agent=spec.name, action="error", fingerprint=fp, detail=str(exc)
                        )
                    )

        # Remove containers for deleted or disabled agents
        for stale_name in sorted(set(state.keys()) - seen_enabled):
            if plan_only:
                actions.append(
                    ReconcileAction(agent=stale_name, action="remove", detail="planned")
                )
                continue
            drain = int(state[stale_name].get("drain_timeout_s", 30))
            self._stop_and_remove_container(stale_name, drain)
            state.pop(stale_name, None)
            actions.append(ReconcileAction(agent=stale_name, action="remove"))

        if not plan_only:
            self._save_state(state)

        return actions


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GitOps reconciler for gt-agents")
    parser.add_argument("--repo-dir", type=Path, default=REPO_ROOT)
    parser.add_argument("--state-dir", type=Path, default=Path("/var/lib/gt-agents"))
    parser.add_argument("--base-image", default="gt-agent-runtime:latest")
    parser.add_argument("--plan", action="store_true", help="Dry-run: print planned actions only")
    parser.add_argument(
        "--quiet-noop",
        action="store_true",
        help="Suppress JSON output when every agent is noop (keeps cron deploy.log clean)",
    )
    args = parser.parse_args(argv)

    rec = GitOpsReconciler(
        DeployerConfig(
            repo_dir=args.repo_dir,
            state_dir=args.state_dir,
            base_image=args.base_image,
        )
    )
    results = rec.reconcile(plan_only=args.plan)
    if not (args.quiet_noop and all(r.action == "noop" for r in results)):
        print(json.dumps([r.__dict__ for r in results], ensure_ascii=False, indent=2))
    return 1 if any(r.action in ("error", "rolled_back") for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
