"""Shared checkpoint addressing, serialization, and session history validation."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import datetime
from enum import Enum
from inspect import isawaitable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel


class CheckpointSerializationError(TypeError):
    """A checkpoint value cannot be represented as strict JSON."""


class CheckpointVersionConflictError(ValueError):
    """The proposed checkpoint version conflicts with a committed version."""


@dataclass(frozen=True)
class CheckpointScope:
    scope_id: str
    relative_path: Path


def _safe_scope_component(value: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_-]{1,200}", value):
        return value
    prefix = re.sub(r"[^A-Za-z0-9_-]", "_", value)[:80] or "default"
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return f"{prefix}.{digest}"


def resolve_checkpoint_scope(
    root_session_id: str, sub_task_id: str | None = None
) -> CheckpointScope:
    path = Path(".aworld", "workspaces", _safe_scope_component(root_session_id))
    if sub_task_id is None:
        return CheckpointScope(root_session_id, path)
    return CheckpointScope(
        f"{root_session_id}__sub__{sub_task_id}",
        path / "subtasks" / _safe_scope_component(sub_task_id),
    )


def _json_value(value: Any, ancestors: set[int]) -> Any:
    if isinstance(value, Enum):
        return _json_value(value.value, ancestors)
    if value is None or type(value) in (bool, int, float, str):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()

    identity = id(value)
    if identity in ancestors:
        raise CheckpointSerializationError("Circular reference in checkpoint value")
    ancestors.add(identity)
    try:
        if isinstance(value, BaseModel):
            return _json_value(value.model_dump(mode="python", warnings="error"), ancestors)
        if is_dataclass(value) and not isinstance(value, type):
            return {
                item.name: _json_value(getattr(value, item.name), ancestors)
                for item in fields(value)
            }
        if isinstance(value, dict):
            if any(type(key) is not str for key in value):
                raise CheckpointSerializationError("Checkpoint JSON object keys must be strings")
            return {key: _json_value(item, ancestors) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [_json_value(item, ancestors) for item in value]
        raise CheckpointSerializationError(
            f"Unsupported checkpoint value of type {type(value).__qualname__}"
        )
    finally:
        ancestors.remove(identity)


def encode_checkpoint_json(payload: Any) -> bytes:
    try:
        normalized = _json_value(payload, set())
        return json.dumps(normalized, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except CheckpointSerializationError:
        raise
    except (TypeError, ValueError, RecursionError) as exc:
        raise CheckpointSerializationError(str(exc)) from exc


def atomic_write_json(target_path: Path, payload: Any) -> None:
    encoded = encode_checkpoint_json(payload)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(
        dir=target_path.parent, prefix=f".{target_path.name}.", suffix=".tmp"
    )
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target_path)
    finally:
        temporary.unlink(missing_ok=True)


@dataclass(frozen=True)
class ResumeOutcome:
    status: Literal["restored", "missing", "invalid"]
    scope_id: str
    checkpoint_version: int | None = None
    source_task_id: str | None = None
    source_task_epoch: int | None = None
    agent_ids_by_name: dict[str, str] = field(default_factory=dict)
    memory_watermark: dict[str, Any] = field(default_factory=dict)
    history_source: Literal["memory_store", "transcript_fallback"] | None = None
    warning: str | None = None


class ResumeManifest(BaseModel):
    agent_ids_by_name: dict[str, str] = {}
    runtime_agent_ids_by_name: dict[str, str] = {}
    memory_agent_ids_by_name: dict[str, list[str]] = {}
    last_task_id: str | None = None
    last_task_epoch: int | None = None
    memory_locator: dict[str, str] = {}
    memory_watermark: dict[str, Any] = {}
    uncovered_memory_watermarks: list[dict[str, Any]] = []


def read_session_memory(
    memory: Any, *, session_id: str, user_id: str, agent_ids: Sequence[str]
) -> list[Any]:
    if not agent_ids:
        return []
    filters = {
        "session_id": session_id,
        "user_id": user_id,
        "memory_type": ["init", "message"],
    }
    if len(agent_ids) == 1:
        return memory.get_all(filters={**filters, "agent_id": agent_ids[0]}) or []
    ids = set(agent_ids)
    return [
        message for message in (memory.get_all(filters=filters) or [])
        if message.agent_id in ids
    ]


def _conversation_history(histories: Sequence[Any]) -> list[Any]:
    from aworld.memory.models import MemoryAIMessage, MemoryHumanMessage, MemoryToolMessage

    return [
        message
        for message in histories
        if isinstance(message, (MemoryAIMessage, MemoryHumanMessage, MemoryToolMessage))
    ]


def build_memory_watermark(histories: Sequence[Any]) -> dict[str, Any]:
    committed = _conversation_history(histories)
    return {
        "message_count": len(committed),
        "last_message_id": committed[-1].id if committed else None,
    }


def memory_history_covers_watermark(
    histories: Sequence[Any], watermark: dict[str, Any]
) -> bool:
    from aworld.memory.history_replay import causalize_memory_history
    from aworld.memory.models import MemoryAIMessage, MemoryToolMessage

    count = watermark.get("message_count")
    last_id = watermark.get("last_message_id")
    if type(count) is not int or count < 1 or not last_id:
        return False
    history = causalize_memory_history(_conversation_history(histories))
    if len(history) < count or not any(message.id == last_id for message in history):
        return False
    pending: list[str] = []
    for message in history:
        if isinstance(message, MemoryToolMessage):
            if not pending or pending.pop(0) != message.tool_call_id:
                return False
            continue
        if pending:
            return False
        if isinstance(message, MemoryAIMessage):
            pending.extend(call.id for call in message.tool_calls or [])
    return not pending


async def close_unpaired_tool_calls_in_memory(
    memory: Any,
    *,
    session_id: str,
    user_id: str,
    agent_ids: Sequence[str],
    fallback_task_id: str | None = None,
    reason: str = "interrupted_by_steer",
) -> list[str]:
    """Close tool calls that lack a result in the interrupted session history."""
    from aworld.memory.history_replay import causalize_memory_history
    from aworld.memory.models import MemoryAIMessage, MemoryToolMessage, MessageMetadata

    histories = read_session_memory(
        memory, session_id=session_id, user_id=user_id, agent_ids=agent_ids,
    )
    history = causalize_memory_history(_conversation_history(histories))
    matched_ids = {msg.tool_call_id for msg in history if isinstance(msg, MemoryToolMessage)}
    add = getattr(memory, "add", None)
    if not callable(add):
        add = memory.memory_store.add

    closed: list[str] = []
    for msg in history:
        if not isinstance(msg, MemoryAIMessage):
            continue
        for call in msg.tool_calls or []:
            if not call.id or call.id in matched_ids:
                continue
            tool_msg = MemoryToolMessage(
                tool_call_id=call.id,
                content=json.dumps(
                    {"status": "interrupted", "tool_call_id": call.id, "reason": reason},
                    ensure_ascii=False,
                ),
                status="error",
                metadata=MessageMetadata(
                    agent_id=msg.agent_id,
                    agent_name=msg.metadata.get("agent_name") or msg.agent_id,
                    session_id=msg.session_id or session_id,
                    task_id=msg.task_id or fallback_task_id,
                    user_id=msg.user_id or user_id,
                    ext_info={"synthetic_interrupt_closure": True, "reason": reason},
                ),
                memory_type=msg.memory_type if msg.memory_type in ("init", "message") else "message",
            )
            result = add(tool_msg)
            if isawaitable(result):
                await result
            matched_ids.add(call.id)
            closed.append(call.id)
    return closed


async def finalize_interrupted_run(
    task: Any,
    outputs: Any = None,
    *,
    reason: str = "interrupted_by_steer",
    join_timeout: float = 1.5,
) -> list[str]:
    """Stop the producer before repairing session memory for the next checkpoint."""
    request_pause = getattr(task, "request_pause", None)
    if callable(request_pause):
        request_pause()

    producer = getattr(outputs, "_run_impl_task", None)
    if isinstance(producer, asyncio.Task):
        if not producer.done():
            _, pending = await asyncio.wait({producer}, timeout=join_timeout)
            if pending:
                producer.cancel()
        await asyncio.gather(producer, return_exceptions=True)

    context = getattr(task, "context", None)
    session_id = getattr(context, "session_id", None) or getattr(task, "session_id", None)
    if not session_id:
        return []
    user_id = getattr(context, "user_id", None) or getattr(task, "user_id", None) or "user"
    aliases = getattr(context, "session_memory_agent_ids", None) or {}
    agent_ids = dict.fromkeys(agent_id for ids in aliases.values() for agent_id in ids if agent_id)
    swarm_agents = getattr(getattr(task, "swarm", None), "agents", None)
    if isinstance(swarm_agents, Mapping):
        agent_ids.update(dict.fromkeys(swarm_agents))
    task_input = getattr(context, "task_input_object", None)
    if agent_id := getattr(task_input, "agent_id", None):
        agent_ids[agent_id] = None
    if not agent_ids:
        return []

    from aworld.memory.main import MemoryFactory

    return await close_unpaired_tool_calls_in_memory(
        MemoryFactory.instance(),
        session_id=session_id,
        user_id=user_id,
        agent_ids=list(agent_ids),
        fallback_task_id=getattr(task, "id", None) or getattr(context, "task_id", None),
        reason=reason,
    )


class SessionResumeService:
    """Bind session-local memory identities and recover a new turn's work state."""

    def prepare_history(
        self,
        context: Any,
        *,
        root_agent_name: str | None,
        agent_ids: dict[str, str],
        session_metadata: dict[str, Any],
        has_prior_turn: bool,
        transcript: Callable[[], list[dict[str, str]]],
    ) -> ResumeManifest:
        from aworld.logs.util import logger
        from aworld.memory.history_replay import causalize_memory_history
        from aworld.memory.main import MemoryFactory

        outcome = context.resume_outcome
        prior = context.resume_manifest
        if not prior.agent_ids_by_name and session_metadata:
            try:
                prior = ResumeManifest.model_validate(session_metadata)
            except ValueError:
                logger.warning(f"Invalid resume metadata for session {context.session_id}")

        stable_ids = {**agent_ids, **prior.agent_ids_by_name}
        aliases = dict(prior.memory_agent_ids_by_name)
        for name, agent_id in agent_ids.items():
            aliases[name] = list(dict.fromkeys([
                stable_ids[name], *aliases.get(name, []), agent_id,
            ]))
        context.session_memory_agent_ids = aliases
        task_input = context.task_input_object
        if root_agent_name in agent_ids:
            task_input.model = stable_ids[root_agent_name]
        if root_agent_name is not None:
            task_input.metadata["session_root_agent_name"] = root_agent_name

        memory = MemoryFactory.instance()
        working = context.task_state.working_state
        watermarks = list(prior.uncovered_memory_watermarks)
        if prior.memory_watermark.get("message_count") and prior.memory_watermark not in watermarks:
            watermarks.append(prior.memory_watermark)
        try:
            histories = read_session_memory(
                memory, session_id=context.session_id, user_id=context.user_id,
                agent_ids=aliases.get(root_agent_name, []),
            )
            working.user_profiles = memory.get_all(
                filters={"memory_type": "user_profile", "user_id": context.user_id}
            ) or []
            uncovered = [
                watermark for watermark in watermarks
                if not memory_history_covers_watermark(histories, watermark)
            ]
        except Exception as exc:
            logger.warning(f"Could not read MemoryStore for session {context.session_id}: {exc}")
            histories = []
            uncovered = watermarks

        history_source = None
        warning = outcome.warning
        if prior.memory_watermark.get("message_count") and not uncovered:
            working.history_messages = causalize_memory_history(_conversation_history(histories))
            task_input.messages = []
            history_source = "memory_store"
        elif has_prior_turn or outcome.status != "missing":
            from aworld.core.context.amni.state.common import OpenAIChatMessage

            try:
                fallback = transcript()
            except (OSError, ValueError) as exc:
                logger.warning(f"Could not read transcript for session {context.session_id}: {exc}")
                fallback = []
            task_input.messages = [OpenAIChatMessage.model_validate(item) for item in fallback]
            working.history_messages = []
            history_source = "transcript_fallback"
            detail = "MemoryStore history did not cover the saved watermark. Using the session transcript."
            warning = f"{warning} {detail}" if warning else detail

        context.resume_outcome = replace(
            outcome,
            agent_ids_by_name=stable_ids,
            memory_watermark=prior.memory_watermark,
            history_source=history_source,
            warning=warning,
        )
        context.resume_manifest = ResumeManifest(
            agent_ids_by_name=stable_ids,
            runtime_agent_ids_by_name=agent_ids,
            memory_agent_ids_by_name=aliases,
            uncovered_memory_watermarks=uncovered,
        )
        return prior

    @staticmethod
    def restore_work_progress(
        context: Any, prior: ResumeManifest, *,
        source: dict[str, Any] | None = None, source_agent_ids: dict[str, str] | None = None,
    ) -> None:
        from aworld.core.context.work_progress import resume_goal_work_state

        outcome = context.resume_outcome
        if outcome.status != "restored" or not outcome.source_task_id:
            return
        current_ids = context.resume_manifest.runtime_agent_ids_by_name
        previous_ids = source_agent_ids or prior.runtime_agent_ids_by_name or prior.agent_ids_by_name
        mapping = {old_id: current_ids[name] for name, old_id in previous_ids.items() if name in current_ids}
        resume_goal_work_state(
            context, agent_id_mapping=mapping,
            **(source or {
                "source_task_id": outcome.source_task_id,
                "source_task_epoch": outcome.source_task_epoch,
            }),
        )

    @staticmethod
    def checkpoint_manifest(context: Any, memory: Any) -> ResumeManifest:
        from aworld.logs.util import logger

        binding = context.resume_manifest
        task_input = context.task_input_object
        root = task_input.metadata.get("session_root_agent_name")
        aliases = binding.memory_agent_ids_by_name.get(root, [])
        if not aliases and task_input.agent_id:
            aliases = [task_input.agent_id]
        try:
            histories = read_session_memory(
                memory, session_id=context.session_id, user_id=context.user_id, agent_ids=aliases,
            )
        except Exception as exc:
            logger.warning(f"Could not measure MemoryStore history for session {context.session_id}: {exc}")
            histories = []

        store = getattr(memory, "memory_store", memory)
        locator = {"backend": type(store).__name__}
        path = getattr(store, "memory_root", None) or getattr(store, "db_path", None)
        if isinstance(path, (Path, str)):
            locator["path"] = str(Path(path).expanduser().resolve())
        return binding.model_copy(update={
            "last_task_id": context.task_id,
            "last_task_epoch": context.task_epoch,
            "memory_locator": locator,
            "memory_watermark": build_memory_watermark(histories),
        })
