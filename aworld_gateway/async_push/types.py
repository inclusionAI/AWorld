from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass
from typing import Literal


@dataclass(frozen=True)
class ChannelReplyTarget:
    channel: str
    account_id: str
    conversation_type: Literal["dm", "group", "web"]
    chat_id: str
    sender_id: str = ""
    session_id: str = ""
    session_generation: int = 0
    agent_id: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> ChannelReplyTarget:
        return cls(**data)


@dataclass(frozen=True)
class OutboxTextChunk:
    index: int
    text: str
    client_id: str
    delivered: bool = False


@dataclass(frozen=True)
class OutboxMediaItem:
    index: int
    path: str
    force_file_attachment: bool = False
    media_kind_override: str | None = None
    client_id: str = ""
    delivered: bool = False


@dataclass(frozen=True)
class OutboxChannelSender:
    send_chunk: Callable[[ChannelReplyTarget, str, str], Awaitable[None]]
    send_media: Callable[[ChannelReplyTarget, OutboxMediaItem], Awaitable[None]]
    split_text: Callable[[str], Sequence[str]]
