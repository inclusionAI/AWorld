from __future__ import annotations

import json
from pathlib import Path

from aworld.core.context.session_resume import atomic_write_json


class ContextTokenStore:
    def __init__(self, root: Path) -> None:
        self._root = root
        self._cache: dict[str, dict[str, str]] = {}

    def _path(self, account_id: str) -> Path:
        return self._root / f"{account_id}.context-tokens.json"

    def restore(self, account_id: str) -> None:
        path = self._path(account_id)
        if not path.exists():
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(payload, dict):
            return
        self._cache[account_id] = {
            peer_id: token for peer_id, token in payload.items() if isinstance(token, str) and token
        }

    def get(self, account_id: str, peer_id: str, *, conversation_type: str | None = None) -> str | None:
        tokens = self._cache.get(account_id, {})
        if conversation_type is not None:
            scoped = tokens.get(f"{conversation_type}:{peer_id}")
            if scoped is not None:
                return scoped
            if any(f"{scope}:{peer_id}" in tokens for scope in ("dm", "group")):
                return None
        return tokens.get(peer_id)

    def set(self, account_id: str, peer_id: str, token: str, *, conversation_type: str | None = None) -> None:
        tokens = {**self._cache.get(account_id, {}), peer_id: token}
        if conversation_type is not None:
            tokens[f"{conversation_type}:{peer_id}"] = token
        self._persist(account_id, tokens)

    def delete(self, account_id: str, peer_id: str) -> None:
        current = self._cache.get(account_id, {})
        keys = {peer_id, f"dm:{peer_id}", f"group:{peer_id}"}
        if keys.intersection(current):
            self._persist(account_id, {key: value for key, value in current.items() if key not in keys})

    def _persist(self, account_id: str, tokens: dict[str, str]) -> None:
        atomic_write_json(self._path(account_id), tokens)
        self._cache[account_id] = tokens
