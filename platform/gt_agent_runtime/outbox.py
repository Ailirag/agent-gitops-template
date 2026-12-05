"""Outbox delivery dispatcher with quiet hours, exponential backoff, and pluggable channels."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import httpx

from .schema import OutboxConfigSpec
from .secrets import SecretStore
from .state import AlwaysOnStore, OutboxItem

PERMANENT_HTTP_CODES = {400, 401, 403, 404, 405, 409, 410, 422}


class DeliveryError(RuntimeError):
    def __init__(self, message: str, *, permanent: bool = False) -> None:
        super().__init__(message)
        self.permanent = permanent


def compute_quiet_hours_release(
    now_utc: datetime,
    quiet_hours: str | None,
    tz_offset_hours: int = 3,
    *,
    priority: str = "normal",
) -> datetime | None:
    """If now_utc falls inside quiet_hours (e.g. '21:00-09:00' MSK) and priority != 'critical',
    return the UTC datetime when quiet hours end; otherwise return None.
    """
    if not quiet_hours or priority == "critical":
        return None
    start_s, end_s = quiet_hours.split("-", 1)
    sh, sm = (int(x) for x in start_s.split(":"))
    eh, em = (int(x) for x in end_s.split(":"))

    tz = timezone(timedelta(hours=tz_offset_hours))
    local_now = now_utc.astimezone(tz)
    now_mins = local_now.hour * 60 + local_now.minute
    start_mins = sh * 60 + sm
    end_mins = eh * 60 + em

    in_quiet = (
        (now_mins >= start_mins or now_mins < end_mins)
        if start_mins > end_mins  # overnight window like 21:00-09:00
        else (start_mins <= now_mins < end_mins)
    )
    if not in_quiet:
        return None

    release_local = local_now.replace(hour=eh, minute=em, second=0, microsecond=0)
    if release_local <= local_now:
        release_local += timedelta(days=1)
    return release_local.astimezone(timezone.utc)


ChannelHandler = Callable[[OutboxItem], None]


class OutboxDispatcher:
    """Drains due items from AlwaysOnStore.outbox with quiet-hours & permanent-failure safety."""

    def __init__(
        self,
        store: AlwaysOnStore,
        config: OutboxConfigSpec,
        secrets: SecretStore,
        *,
        http_sender: Callable[[str, str, dict[str, str], dict[str, Any]], tuple[int, str]] | None = None,
    ) -> None:
        self.store = store
        self.config = config
        self.secrets = secrets
        self._http_sender = http_sender or self._default_http_sender
        self._handlers: dict[str, ChannelHandler] = {
            "log": self._send_log,
            "webhook": self._send_webhook,
            "telegram": self._send_telegram,
            "tracker_comment": self._send_tracker_comment,
            "wiki_page": self._send_wiki_page,
            "a2a": self._send_a2a,
        }

    def register_channel(self, channel: str, handler: ChannelHandler) -> None:
        self._handlers[channel] = handler

    @staticmethod
    def _default_http_sender(
        method: str, url: str, headers: dict[str, str], json_body: dict[str, Any]
    ) -> tuple[int, str]:
        with httpx.Client(timeout=20.0) as client:
            resp = client.request(method, url, headers=headers, json=json_body)
            return resp.status_code, resp.text[:1000]

    def _check_http_status(self, status_code: int, body_preview: str) -> None:
        if 200 <= status_code < 300:
            return
        raise DeliveryError(
            f"HTTP {status_code}: {body_preview}",
            permanent=(status_code in PERMANENT_HTTP_CODES),
        )

    def _send_log(self, item: OutboxItem) -> None:
        print(
            json.dumps(
                {
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "event": "outbox_log_delivered",
                    "agent": item.agent,
                    "target": item.target,
                    "body": item.body,
                },
                ensure_ascii=False,
            ),
            file=sys.stdout,
            flush=True,
        )

    def _send_webhook(self, item: OutboxItem) -> None:
        headers = {"Content-Type": "application/json"}
        if item.idempotency_key:
            headers["Idempotency-Key"] = item.idempotency_key
        code, preview = self._http_sender("POST", item.target, headers, item.body)
        self._check_http_status(code, preview)

    def _send_a2a(self, item: OutboxItem) -> None:
        # Target is peer agent name -> POST http://gt-agent-<peer>:8080/run
        peer = item.target.strip()
        url = peer if peer.startswith("http") else f"http://gt-agent-{peer}:8080/run"
        payload = dict(item.body)
        if item.idempotency_key:
            payload.setdefault("_dedupe_key", item.idempotency_key)
        code, preview = self._http_sender("POST", url, {"Content-Type": "application/json"}, payload)
        self._check_http_status(code, preview)

    def _send_telegram(self, item: OutboxItem) -> None:
        if not self.config.telegram_bot_token_secret:
            raise DeliveryError("outbox.telegram_bot_token_secret is not configured", permanent=True)
        token = self.secrets.get(self.config.telegram_bot_token_secret, required=False)
        if not token:
            raise DeliveryError("Telegram bot token secret is missing", permanent=True)
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {
            "chat_id": item.target,
            "text": str(item.body.get("text", "")),
        }
        if item.body.get("parse_mode"):
            payload["parse_mode"] = item.body["parse_mode"]
        code, preview = self._http_sender("POST", url, {"Content-Type": "application/json"}, payload)
        self._check_http_status(code, preview)

    def _send_tracker_comment(self, item: OutboxItem) -> None:
        if not self.config.tracker_token_secret:
            raise DeliveryError("outbox.tracker_token_secret is not configured", permanent=True)
        token = self.secrets.get(self.config.tracker_token_secret, required=False)
        if not token:
            raise DeliveryError("Tracker token secret is missing", permanent=True)
        # item.target can be a full URL (internal MCP/proxy) or issue key on api.tracker.yandex.net
        url = (
            item.target
            if item.target.startswith("http")
            else f"https://api.tracker.yandex.net/v2/issues/{item.target}/comments"
        )
        headers = {"Authorization": f"OAuth {token}", "Content-Type": "application/json"}
        if item.body.get("org_id"):
            headers["X-Org-ID"] = str(item.body["org_id"])
        code, preview = self._http_sender("POST", url, headers, {"text": str(item.body.get("text", ""))})
        self._check_http_status(code, preview)

    def _send_wiki_page(self, item: OutboxItem) -> None:
        if not self.config.wiki_token_secret:
            raise DeliveryError("outbox.wiki_token_secret is not configured", permanent=True)
        token = self.secrets.get(self.config.wiki_token_secret, required=False)
        if not token:
            raise DeliveryError("Wiki token secret is missing", permanent=True)
        url = (
            item.target
            if item.target.startswith("http")
            else "https://api.wiki.yandex.net/v1/pages"
        )
        headers = {"Authorization": f"OAuth {token}", "Content-Type": "application/json"}
        if item.body.get("org_id"):
            headers["X-Org-ID"] = str(item.body["org_id"])
        # Supports manual-edit guard via expected_revision / If-Match when updating existing page
        if item.body.get("if_match"):
            headers["If-Match"] = str(item.body["if_match"])
        code, preview = self._http_sender("POST", url, headers, dict(item.body.get("payload", item.body)))
        self._check_http_status(code, preview)

    def dispatch_due(self, agent: str, *, now_utc: datetime | None = None) -> dict[str, int]:
        """Claim and deliver due outbox items for agent. Returns summary counts."""
        if not self.config.enabled:
            return {"sent": 0, "deferred": 0, "failed": 0}
        now = now_utc or datetime.now(timezone.utc)
        items = self.store.claim_due_outbox(agent, limit=10, now_utc=now)
        stats = {"sent": 0, "deferred": 0, "failed": 0}

        for item in items:
            priority = str(item.body.get("priority", "normal"))
            release_at = compute_quiet_hours_release(
                now,
                self.config.quiet_hours,
                self.config.quiet_tz_offset_hours,
                priority=priority,
            )
            if release_at is not None:
                delay_s = max(5, int((release_at - now).total_seconds()))
                self.store.defer_outbox(item.id, release_at)
                stats["deferred"] += 1
                continue

            handler = self._handlers.get(item.channel)
            if handler is None:
                self.store.mark_outbox_failed(
                    item.id, f"Unknown outbox channel {item.channel!r}", permanent=True
                )
                stats["failed"] += 1
                continue

            try:
                handler(item)
                self.store.mark_outbox_sent(item.id)
                stats["sent"] += 1
            except DeliveryError as exc:
                is_perm = exc.permanent or (item.attempts >= self.config.max_attempts)
                backoff = min(3600, self.config.base_backoff_s * (2 ** max(0, item.attempts - 1)))
                self.store.mark_outbox_failed(
                    item.id, str(exc), permanent=is_perm, retry_delay_s=backoff
                )
                stats["failed"] += 1
            except Exception as exc:
                is_perm = item.attempts >= self.config.max_attempts
                backoff = min(3600, self.config.base_backoff_s * (2 ** max(0, item.attempts - 1)))
                self.store.mark_outbox_failed(
                    item.id, f"{type(exc).__name__}: {exc}", permanent=is_perm, retry_delay_s=backoff
                )
                stats["failed"] += 1

        return stats
