"""Safe Agent-to-Agent (A2A) delegation over internal Docker network via durable Outbox."""

from __future__ import annotations

import uuid
from typing import Any

from .schema import AgentSpec
from .state import AlwaysOnStore


class A2AClient:
    """Enqueues validated subtask requests to whitelisted peer agents via durable Outbox."""

    def __init__(self, spec: AgentSpec, store: AlwaysOnStore) -> None:
        self.spec = spec
        self.store = store
        self._allowed = frozenset(spec.always_on.allowed_peer_agents)

    def delegate(
        self,
        peer_agent: str,
        task_payload: dict[str, Any],
        *,
        correlation_id: str | None = None,
        expect_callback: bool = True,
    ) -> tuple[str, int | None]:
        """Queue an A2A call to gt-agent-<peer_agent> if permitted by allowed_peer_agents."""
        if peer_agent not in self._allowed:
            raise PermissionError(
                f"Agent {self.spec.name!r} is not allowed to call peer {peer_agent!r}. "
                f"Add it to always_on.allowed_peer_agents: {sorted(self._allowed)}"
            )
        corr_id = correlation_id or f"{self.spec.name}:{uuid.uuid4().hex[:12]}"
        envelope: dict[str, Any] = {
            "thread_id": corr_id,
            "from_agent": self.spec.name,
            "correlation_id": corr_id,
            "task": task_payload,
        }
        if expect_callback:
            envelope["reply_to_agent"] = self.spec.name

        outbox_id = self.store.enqueue_outbox(
            self.spec.name,
            channel="a2a",
            target=peer_agent,
            body=envelope,
            idempotency_key=f"a2a:{peer_agent}:{corr_id}",
        )
        return corr_id, outbox_id

    def reply(
        self,
        to_agent: str,
        correlation_id: str,
        result_payload: dict[str, Any],
    ) -> int | None:
        """Send an A2A callback result back to the requesting agent."""
        if to_agent not in self._allowed:
            raise PermissionError(
                f"Agent {self.spec.name!r} is not allowed to reply to {to_agent!r}"
            )
        envelope = {
            "thread_id": correlation_id,
            "from_agent": self.spec.name,
            "correlation_id": correlation_id,
            "a2a_result": result_payload,
        }
        return self.store.enqueue_outbox(
            self.spec.name,
            channel="a2a",
            target=to_agent,
            body=envelope,
            idempotency_key=f"a2a_reply:{to_agent}:{correlation_id}",
        )
