"""Runtime secret loader: reads SOPS-decrypted YAML mounted into container (never baked into image)."""

from __future__ import annotations

import os
from pathlib import Path

import yaml


class SecretStore:
    """In-memory secret container that never leaks values in repr/str."""

    def __init__(self, values: dict[str, str]) -> None:
        self._values = dict(values)

    def get(self, key: str, *, required: bool = True) -> str | None:
        val = self._values.get(key) or os.environ.get(key)
        if required and not val:
            raise KeyError(f"Required secret {key!r} is not provided in mounted secrets or env")
        return val

    def has(self, key: str) -> bool:
        return bool(self._values.get(key) or os.environ.get(key))

    def keys(self) -> set[str]:
        return set(self._values.keys())

    def __repr__(self) -> str:
        return f"SecretStore(keys={sorted(self._values.keys())})"

    __str__ = __repr__


def load_secrets(secrets_path: Path | None = None) -> SecretStore:
    """Load decrypted YAML secrets from /run/secrets/agent.yaml (or GT_AGENT_SECRETS_FILE)."""
    path = secrets_path
    if path is None:
        env_path = os.environ.get("GT_AGENT_SECRETS_FILE", "/run/secrets/agent.yaml")
        path = Path(env_path)

    if not path.is_file():
        return SecretStore({})

    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if raw is None:
        return SecretStore({})
    if not isinstance(raw, dict):
        raise ValueError(f"Secrets file {path} must be a flat YAML mapping")

    cleaned: dict[str, str] = {}
    for k, v in raw.items():
        if k == "sops":
            raise ValueError(
                f"Secrets file {path} still contains a 'sops' block — it was not decrypted before mount!"
            )
        if v is not None:
            cleaned[str(k)] = str(v)
    return SecretStore(cleaned)
