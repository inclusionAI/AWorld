from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from threading import RLock
from typing import Any

from aworld_gateway.async_push.outbox import AsyncPushBindingStore, ChannelDeliveryOutbox, OutboxRecord
from aworld_gateway.async_push.types import ChannelReplyTarget, OutboxChannelSender


class AsyncPushBridge:
    _instances: dict[Path, AsyncPushBridge] = {}
    _lock = RLock()

    def __init__(
        self, workspace_path: str | Path | None = None, *, storage_dir: Path | None = None,
    ) -> None:
        self.workspace_path = Path(workspace_path or Path.cwd()).resolve()
        storage_dir = storage_dir or self.workspace_path / ".aworld" / "gateway"
        self.binding_store = AsyncPushBindingStore(storage_path=storage_dir / "async-push-bindings.json")
        self.outbox = ChannelDeliveryOutbox(storage_path=storage_dir / "delivery-outbox.json")
        self._senders: dict[tuple[str, str | None], OutboxChannelSender] = {}

    @classmethod
    def for_workspace(cls, workspace_path: str | Path | None = None) -> AsyncPushBridge:
        path = Path(workspace_path or Path.cwd()).resolve()
        with cls._lock:
            if path not in cls._instances:
                cls._instances[path] = cls(path)
            return cls._instances[path]

    @classmethod
    def reset_for_testing(cls) -> None:
        with cls._lock:
            cls._instances.clear()

    def register_channel_sender(
        self, channel: str, *, account_id: str | None = None,
        send_chunk_func, send_media_func, split_text_func,
    ) -> None:
        self._senders[channel, account_id] = OutboxChannelSender(
            send_chunk_func, send_media_func, split_text_func,
        )

    def unregister_channel_sender(self, channel: str, *, account_id: str | None = None) -> None:
        self._senders.pop((channel, account_id), None)

    def _sender(self, channel: str, account_id: str | None) -> OutboxChannelSender | None:
        return self._senders.get((channel, account_id)) or self._senders.get((channel, None))

    async def enqueue_and_deliver(
        self, *, delivery_id: str, target: ChannelReplyTarget, text: str,
        text_chunks: Sequence[str] | None = None, media_requests: Sequence[Any] | None = None,
    ) -> OutboxRecord:
        sender = self._sender(target.channel, target.account_id)
        record = self.outbox.enqueue_delivery(
            delivery_id=delivery_id, target=target, text=text, text_chunks=text_chunks,
            media_requests=media_requests, split_text=sender.split_text if sender else None,
        )
        if sender is not None:
            return await self.outbox.deliver_record(delivery_id, sender)
        return record

    async def flush_pending(self, *, channel: str, account_id: str) -> list[OutboxRecord]:
        sender = self._sender(channel, account_id)
        if sender is None:
            return []
        return await self.outbox.flush_pending(channel=channel, account_id=account_id, sender=sender)
