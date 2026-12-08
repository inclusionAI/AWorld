from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from aworld.core.context.session_resume import atomic_write_json


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class WechatConversationSessionState:
    session_generation: int = 0
    session_binding_conversation_id: str | None = None
    active_session_id: str | None = None
    updated_at: str = field(default_factory=_now)
    retired_sessions: dict[str, int] = field(default_factory=dict)


class WechatSessionStateStore:
    def __init__(self, root: Path) -> None:
        self._root = root
        self._accounts: dict[str, dict[str, WechatConversationSessionState]] = {}

    def _path(self, account_id: str) -> Path:
        return self._root / f"{account_id}.sessions.json"

    def restore(self, account_id: str) -> dict[str, WechatConversationSessionState]:
        try:
            payload = json.loads(self._path(account_id).read_text(encoding="utf-8"))
        except FileNotFoundError:
            payload = {}
        states = {key: WechatConversationSessionState(**value) for key, value in payload.items()}
        self._accounts[account_id] = states
        return dict(states)

    def get(self, account_id: str, conversation_key: str) -> WechatConversationSessionState:
        if account_id not in self._accounts:
            self.restore(account_id)
        return self._accounts[account_id].get(conversation_key) or WechatConversationSessionState()

    def _save(self, account_id: str, key: str, state: WechatConversationSessionState) -> None:
        states = {**self._accounts[account_id], key: state}
        atomic_write_json(self._path(account_id), states)
        self._accounts[account_id] = states

    def rotate_generation(
        self, account_id: str, *, conversation_type: str, conversation_id: str,
    ) -> WechatConversationSessionState:
        key = f"{conversation_type}:{conversation_id}"
        previous = self.get(account_id, key)
        generation = previous.session_generation + 1
        retired = dict(previous.retired_sessions)
        if previous.active_session_id:
            retired[previous.active_session_id] = previous.session_generation
        state = WechatConversationSessionState(
            session_generation=generation,
            session_binding_conversation_id=f"{conversation_id}:gen:{generation}:{uuid4().hex[:8]}",
            retired_sessions=retired,
        )
        self._save(account_id, key, state)
        return state

    def record_resolved_session_id(self, account_id: str, conversation_key: str, session_id: str) -> None:
        state = self.get(account_id, conversation_key)
        if state.active_session_id != session_id:
            self._save(account_id, conversation_key, replace(state, active_session_id=session_id, updated_at=_now()))
