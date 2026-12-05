"""Pydantic v2 schema and security guardrails for agent.yaml (v0.5.0)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

AGENT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,48}$")
SAFE_MOUNT_ALIAS_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
SAFE_NETWORK_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
SAFE_SECRET_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
QUIET_HOURS_RE = re.compile(r"^\d{2}:\d{2}-\d{2}:\d{2}$")
WRITE_TOOL_PREFIXES = (
    "create_",
    "update_",
    "delete_",
    "remove_",
    "write_",
    "set_",
    "post_",
    "put_",
    "patch_",
    "transition_",
    "publish_",
    "execute_write",
)
SUSPICIOUS_SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"y0_[A-Za-z0-9_-]{20,}"),
    re.compile(r"glpat-[A-Za-z0-9_-]{16,}"),
    re.compile(r"AQVN[A-Za-z0-9_-]{20,}"),
)


class ResourcesSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cpus: str = Field(default="1.0", pattern=r"^\d+(\.\d+)?$")
    memory: str = Field(default="1g", pattern=r"^\d+[mgMG]$")


class RuntimeSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["declarative", "graph"] = "declarative"
    entrypoint: str | None = None
    mode: Literal["schedule", "watcher", "webhook"] = "schedule"
    schedule: str | None = None
    poll_interval_s: int = Field(default=30, ge=5, le=86400)
    drain_timeout_s: int = Field(default=1800, ge=5, le=7200)
    resources: ResourcesSpec = Field(default_factory=ResourcesSpec)
    read_only_mounts: list[str] = Field(default_factory=list)

    @field_validator("read_only_mounts")
    @classmethod
    def validate_mount_aliases(cls, aliases: list[str]) -> list[str]:
        for alias in aliases:
            if not SAFE_MOUNT_ALIAS_RE.match(alias):
                raise ValueError(
                    f"read_only_mounts must contain logical aliases only, got {alias!r}"
                )
        return aliases

    @model_validator(mode="after")
    def validate_combinations(self) -> "RuntimeSpec":
        if self.kind == "graph" and not self.entrypoint:
            raise ValueError("runtime.entrypoint is required when runtime.kind == 'graph'")
        if self.entrypoint:
            if (
                ":" not in self.entrypoint
                or ".." in self.entrypoint
                or self.entrypoint.startswith("/")
            ):
                raise ValueError(
                    "runtime.entrypoint must be relative '<module.py>:<callable>' inside agent dir"
                )
        if self.mode == "schedule":
            if not self.schedule or len(self.schedule.split()) != 5:
                raise ValueError(
                    "runtime.schedule must be a 5-field cron expression when runtime.mode == 'schedule'"
                )
        return self


class LLMLimitsSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_cost_usd: float = Field(..., gt=0, le=100.0)
    max_daily_cost_usd: float = Field(default=200.0, gt=0, le=5000.0)
    max_total_tokens: int = Field(..., gt=0, le=50_000_000)
    max_output_tokens: int = Field(default=16000, gt=0, le=128_000)
    output_retries: int = Field(default=3, ge=0, le=10)
    max_requests: int = Field(default=60, gt=0, le=500)
    max_tool_calls: int = Field(default=80, ge=0, le=500)
    max_tool_result_chars: int = Field(default=64000, gt=0, le=512_000)
    max_context_chars: int = Field(default=400_000, gt=4096, le=4_000_000)
    keep_recent_messages: int = Field(default=8, ge=2, le=100)
    timeout_s: int = Field(default=1800, gt=0, le=7200)


class LLMSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_url: str = Field(..., min_length=8)
    model: str = Field(..., min_length=1)
    api_key_secret: str
    input_price_per_million: float | None = Field(default=None, ge=0, le=1000.0)
    output_price_per_million: float | None = Field(default=None, ge=0, le=1000.0)
    limits: LLMLimitsSpec

    @field_validator("api_key_secret")
    @classmethod
    def validate_secret_ref(cls, value: str) -> str:
        if not SAFE_SECRET_KEY_RE.match(value):
            raise ValueError(
                f"llm.api_key_secret must be a secret key name (UPPER_SNAKE_CASE), not a raw token: {value!r}"
            )
        return value


class MCPServerSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., pattern=r"^[a-z0-9][a-z0-9_-]{1,48}$")
    url: str = Field(..., min_length=5)
    transport: Literal["streamable-http", "sse", "stdio"] = "streamable-http"
    token_secret: str | None = None
    allowed_tools: list[str] = Field(..., min_length=1)
    allow_write_tools: bool = False

    @field_validator("token_secret")
    @classmethod
    def validate_token_secret(cls, value: str | None) -> str | None:
        if value is not None and not SAFE_SECRET_KEY_RE.match(value):
            raise ValueError(
                f"mcp.servers[].token_secret must be a secret key name (UPPER_SNAKE_CASE), got {value!r}"
            )
        return value

    @model_validator(mode="after")
    def validate_write_tools_guard(self) -> "MCPServerSpec":
        if not self.allow_write_tools:
            flagged = [
                t for t in self.allowed_tools if t.lower().startswith(WRITE_TOOL_PREFIXES)
            ]
            if flagged:
                raise ValueError(
                    f"MCP server {self.name!r} lists write-like tools {flagged} "
                    "while allow_write_tools is false"
                )
        return self


class MCPSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    networks: list[str] = Field(default_factory=lambda: ["gt-mcp-internal"])
    servers: list[MCPServerSpec] = Field(default_factory=list)

    @field_validator("networks")
    @classmethod
    def validate_networks(cls, nets: list[str]) -> list[str]:
        for net in nets:
            if not SAFE_NETWORK_RE.match(net):
                raise ValueError(f"Invalid Docker network name: {net!r}")
        return nets


class AttachmentsSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_files: int = Field(default=30, ge=1, le=200)
    max_file_mb: int = Field(default=25, ge=1, le=250)
    max_image_side: int = Field(default=4096, ge=256, le=16384)
    keep_days: int = Field(default=7, ge=1, le=90)


class OutboxConfigSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    max_attempts: int = Field(default=5, ge=1, le=20)
    base_backoff_s: int = Field(default=30, ge=5, le=3600)
    quiet_hours: str | None = None  # e.g. "21:00-09:00"
    quiet_tz_offset_hours: int = Field(default=3, ge=-12, le=14)  # MSK (+3)
    telegram_bot_token_secret: str | None = None
    tracker_token_secret: str | None = None
    wiki_token_secret: str | None = None

    @field_validator("quiet_hours")
    @classmethod
    def validate_quiet_hours(cls, v: str | None) -> str | None:
        if v is not None and not QUIET_HOURS_RE.match(v):
            raise ValueError(f"quiet_hours must match 'HH:MM-HH:MM', got {v!r}")
        return v

    @field_validator("telegram_bot_token_secret", "tracker_token_secret", "wiki_token_secret")
    @classmethod
    def validate_opt_secret(cls, v: str | None) -> str | None:
        if v is not None and not SAFE_SECRET_KEY_RE.match(v):
            raise ValueError(f"Secret reference must be UPPER_SNAKE_CASE, got {v!r}")
        return v


class AlwaysOnSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Disabled by default for stateless checkers; enable explicitly for stateful agents.
    memory_enabled: bool = False
    memory_max_file_chars: int = Field(default=16_000, ge=512, le=200_000)
    memory_max_total_chars: int = Field(default=128_000, ge=1024, le=2_000_000)
    memory_ephemeral_ttl_days: int = Field(default=14, ge=1, le=365)
    memory_ephemeral_prefixes: list[str] = Field(default_factory=lambda: ["tmp/", "tasks/"])

    max_event_retries: int = Field(default=3, ge=0, le=20)
    retry_backoff_s: int = Field(default=120, ge=5, le=3600)
    coalesce_window_s: int = Field(default=0, ge=0, le=600)
    max_thread_messages: int = Field(default=40, ge=2, le=500)

    circuit_breaker_failures: int = Field(default=5, ge=1, le=50)
    circuit_breaker_cooldown_s: int = Field(default=900, ge=30, le=86400)
    alert_channel: str | None = None  # e.g. "telegram" or "webhook"
    alert_target: str | None = None   # chat_id or URL

    trace_enabled: bool = True
    trace_keep_days: int = Field(default=14, ge=1, le=90)

    approval_required_actions: list[str] = Field(default_factory=list)
    allowed_peer_agents: list[str] = Field(default_factory=list)

    @field_validator("allowed_peer_agents")
    @classmethod
    def validate_peers(cls, peers: list[str]) -> list[str]:
        for p in peers:
            if not AGENT_NAME_RE.match(p):
                raise ValueError(f"Invalid peer agent name in allowed_peer_agents: {p!r}")
        return peers


class GuardSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_status: str | None = None
    allowed_transitions: list[str] = Field(default_factory=list)
    progress_tag: str | None = None
    result_tags: list[str] = Field(default_factory=list)
    subtask_queues: list[str] = Field(default_factory=list)


class AgentSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    name: str
    description: str = ""
    owner: str = "gt"
    enabled: bool = True
    mode_live: bool = False

    runtime: RuntimeSpec
    llm: LLMSpec
    mcp: MCPSpec = Field(default_factory=MCPSpec)
    guard: GuardSpec = Field(default_factory=GuardSpec)
    attachments: AttachmentsSpec = Field(default_factory=AttachmentsSpec)
    outbox: OutboxConfigSpec = Field(default_factory=OutboxConfigSpec)
    always_on: AlwaysOnSpec = Field(default_factory=AlwaysOnSpec)

    # Declarative assets (relative paths inside agent directory)
    prompt_file: str = "prompt.md"
    schema_file: str | None = None
    rules_dir: str | None = None
    templates_dir: str | None = None

    # Optional domain-specific sections (e.g., Tracker query / action matrix)
    select: dict[str, Any] = Field(default_factory=dict)
    actions: dict[str, Any] = Field(default_factory=dict)
    extra: dict[str, Any] = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not AGENT_NAME_RE.match(value):
            raise ValueError(
                f"Agent name must match {AGENT_NAME_RE.pattern}, got {value!r}"
            )
        return value

    def required_secret_keys(self) -> set[str]:
        keys = {self.llm.api_key_secret}
        for srv in self.mcp.servers:
            if srv.token_secret:
                keys.add(srv.token_secret)
        for opt_sec in (
            self.outbox.telegram_bot_token_secret,
            self.outbox.tracker_token_secret,
            self.outbox.wiki_token_secret,
        ):
            if opt_sec:
                keys.add(opt_sec)
        return keys


def _scan_plaintext_secrets(raw_text: str) -> list[str]:
    findings: list[str] = []
    for pat in SUSPICIOUS_SECRET_PATTERNS:
        if pat.search(raw_text):
            findings.append(f"Suspicious inline token matching {pat.pattern!r} found in agent.yaml")
    return findings


def load_and_validate_agent(agent_dir: Path, *, check_dir_name: bool = True) -> AgentSpec:
    """Load agents/<name>/agent.yaml and validate both schema and referenced files."""
    agent_dir = agent_dir.resolve()
    manifest_path = agent_dir / "agent.yaml"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing agent.yaml in {agent_dir}")

    raw_text = manifest_path.read_text(encoding="utf-8")
    leak_errors = _scan_plaintext_secrets(raw_text)
    if leak_errors:
        raise ValueError("; ".join(leak_errors))

    data = yaml.safe_load(raw_text)
    if not isinstance(data, dict):
        raise ValueError(f"{manifest_path} must contain a YAML mapping")

    spec = AgentSpec.model_validate(data)

    # Inside container runtime the agent is copied to /app/agent; enforce dir==name in repo layout.
    if check_dir_name and agent_dir.as_posix() != "/app/agent" and agent_dir.name != spec.name:
        raise ValueError(
            f"Directory name {agent_dir.name!r} must match agent.yaml name {spec.name!r}"
        )

    if spec.runtime.kind == "declarative":
        prompt_path = (agent_dir / spec.prompt_file).resolve()
        if not prompt_path.is_file() or agent_dir not in prompt_path.parents:
            raise ValueError(f"Missing declarative prompt_file: {spec.prompt_file}")

    if spec.runtime.kind == "graph" and spec.runtime.entrypoint:
        rel_file = spec.runtime.entrypoint.split(":", 1)[0]
        entry_path = (agent_dir / rel_file).resolve()
        if not entry_path.is_file() or agent_dir not in entry_path.parents:
            raise ValueError(f"Missing graph entrypoint file: {rel_file}")

    if spec.schema_file:
        schema_path = (agent_dir / spec.schema_file).resolve()
        if not schema_path.is_file():
            raise ValueError(f"Missing schema_file: {spec.schema_file}")
        json.loads(schema_path.read_text(encoding="utf-8"))

    if spec.rules_dir:
        rules_path = (agent_dir / spec.rules_dir).resolve()
        if not rules_path.is_dir():
            raise ValueError(f"Missing rules_dir: {spec.rules_dir}")

    if spec.templates_dir:
        tpl_path = (agent_dir / spec.templates_dir).resolve()
        if not tpl_path.is_dir():
            raise ValueError(f"Missing templates_dir: {spec.templates_dir}")

    return spec


def export_json_schema() -> dict[str, Any]:
    """Return JSON Schema for agent.yaml (useful for IDE autocomplete & docs)."""
    return AgentSpec.model_json_schema()
