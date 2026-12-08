from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any, Literal

from aworld.core.context.session_resume import atomic_write_json
from aworld_gateway.async_push.types import (
    ChannelReplyTarget,
    OutboxChannelSender,
    OutboxMediaItem,
    OutboxTextChunk,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def build_wakeup_delivery_id(session_id: str, envelope_ids: Sequence[str]) -> str:
    identity = json.dumps([session_id, *sorted(envelope_ids)], ensure_ascii=False)
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]


class AsyncPushBindingStore:
    def __init__(self, workspace_path: str | Path | None = None, *, storage_path: Path | None = None):
        self.storage_path = storage_path or Path(workspace_path or Path.cwd()) / (
            ".aworld/gateway/async-push-bindings.json"
        )
        self._lock = RLock()

    def _read(self) -> dict:
        try:
            return json.loads(self.storage_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"sessions": {}, "subtasks": {}}

    def _bind(self, scope: str, key: str, target: ChannelReplyTarget) -> None:
        with self._lock:
            bindings = self._read()
            encoded = target.to_dict()
            if bindings[scope].get(key) != encoded:
                bindings[scope][key] = encoded
                atomic_write_json(self.storage_path, bindings)

    def bind_session(self, session_id: str, target: ChannelReplyTarget) -> None:
        self._bind("sessions", session_id, target)

    def bind_subtask(self, sub_task_id: str, target: ChannelReplyTarget) -> None:
        self._bind("subtasks", sub_task_id, target)

    def resolve_target(
        self, *, session_id: str | None = None, sub_task_id: str | None = None,
    ) -> ChannelReplyTarget | None:
        with self._lock:
            bindings = self._read()
            target = bindings["subtasks"].get(sub_task_id)
            if target is not None and (session_id is None or target.get("session_id", "") in ("", session_id)):
                return ChannelReplyTarget.from_dict(target)
            target = bindings["sessions"].get(session_id)
            return ChannelReplyTarget.from_dict(target) if target is not None else None


@dataclass(frozen=True)
class OutboxRecord:
    delivery_id: str
    target: ChannelReplyTarget
    raw_text: str
    chunks: list[OutboxTextChunk]
    media_items: list[OutboxMediaItem]
    status: Literal["pending", "partial", "delivered", "failed"] = "pending"
    attempts: int = 0
    last_error: str | None = None
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)

    @classmethod
    def from_dict(cls, data: dict) -> OutboxRecord:
        return cls(**{
            **data,
            "target": ChannelReplyTarget.from_dict(data["target"]),
            "chunks": [OutboxTextChunk(**chunk) for chunk in data["chunks"]],
            "media_items": [OutboxMediaItem(**item) for item in data["media_items"]],
        })


class ChannelDeliveryOutbox:
    def __init__(self, workspace_path: str | Path | None = None, *, storage_path: Path | None = None):
        self.storage_path = storage_path or Path(workspace_path or Path.cwd()) / (
            ".aworld/gateway/delivery-outbox.json"
        )
        try:
            data = json.loads(self.storage_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        self._records = {key: OutboxRecord.from_dict(value) for key, value in data.items()}
        self._delivery_locks: dict[str, asyncio.Lock] = {}

    def get_record(self, delivery_id: str) -> OutboxRecord | None:
        return self._records.get(delivery_id)

    def _save(self, record: OutboxRecord) -> OutboxRecord:
        records = {**self._records, record.delivery_id: record}
        atomic_write_json(self.storage_path, records)
        self._records = records
        return record

    def enqueue_delivery(
        self,
        *,
        delivery_id: str,
        target: ChannelReplyTarget,
        text: str,
        text_chunks: Sequence[str] | None = None,
        media_requests: Sequence[Any] | None = None,
        split_text: Callable[[str], Sequence[str]] | None = None,
    ) -> OutboxRecord:
        existing = self.get_record(delivery_id)
        if existing is not None:
            return existing
        cleaned_text = text
        requests = list(media_requests or ())
        if target.channel == "wechat":
            from aworld_gateway.channels.wechat.media import extract_outbound_media_requests

            cleaned_text, inline_requests = extract_outbound_media_requests(text)
            requests = [*inline_requests, *requests]
        if text_chunks is None:
            text_chunks = split_text(cleaned_text) if split_text else [cleaned_text]
        prefix = f"aworld-{target.channel}-{delivery_id}"
        chunks = [
            OutboxTextChunk(index, chunk, f"{prefix}-c{index}")
            for index, chunk in enumerate(chunk for chunk in text_chunks if chunk.strip())
        ]
        media_items = []
        seen = set()
        for request in requests:
            path = str(request.path)
            if path in seen:
                continue
            seen.add(path)
            index = len(media_items)
            media_items.append(OutboxMediaItem(
                index, path, request.force_file_attachment, request.media_kind_override,
                f"{prefix}-m{index}",
            ))
        return self._save(OutboxRecord(delivery_id, target, text, chunks, media_items))

    async def deliver_record(self, delivery_id: str, sender: OutboxChannelSender) -> OutboxRecord:
        lock = self._delivery_locks.setdefault(delivery_id, asyncio.Lock())
        async with lock:
            record = self._records[delivery_id]
            if record.status == "delivered":
                return record
            try:
                for chunk in record.chunks:
                    if chunk.delivered:
                        continue
                    await sender.send_chunk(record.target, chunk.text, chunk.client_id)
                    chunks = list(record.chunks)
                    chunks[chunk.index] = replace(chunk, delivered=True)
                    record = self._save(replace(record, chunks=chunks, updated_at=_now()))
                for item in record.media_items:
                    if item.delivered:
                        continue
                    await sender.send_media(record.target, item)
                    media_items = list(record.media_items)
                    media_items[item.index] = replace(item, delivered=True)
                    record = self._save(replace(record, media_items=media_items, updated_at=_now()))
            except Exception as exc:
                return self._save(replace(
                    record, status="partial", attempts=record.attempts + 1,
                    last_error=str(exc) or type(exc).__name__, updated_at=_now(),
                ))
            return self._save(replace(
                record, status="delivered", attempts=record.attempts + 1,
                last_error=None, updated_at=_now(),
            ))

    async def flush_pending(
        self, *, channel: str | None = None, account_id: str | None = None,
        sender: OutboxChannelSender,
    ) -> list[OutboxRecord]:
        return [
            await self.deliver_record(record.delivery_id, sender)
            for record in list(self._records.values())
            if record.status in {"pending", "partial"}
            and (channel is None or channel == record.target.channel)
            and (account_id is None or account_id == record.target.account_id)
        ]
