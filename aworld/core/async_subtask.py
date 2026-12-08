"""Workspace-owned background tasks and durable completion delivery."""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Awaitable, Callable, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from threading import RLock
from typing import Any, Literal
from uuid import UUID, uuid4, uuid5
from xml.sax.saxutils import escape, quoteattr

from aworld.core.context.session_resume import (
    _safe_scope_component,
    atomic_write_json,
    encode_checkpoint_json,
)
from aworld.logs.util import logger
from aworld.utils.runtime_state import get_runtime_state_root

TerminalStatus = Literal["completed", "failed", "cancelled", "interrupted", "timeout"]
SubTaskStatus = Literal[
    "pending", "running", "paused", "completed", "failed", "cancelled", "interrupted", "timeout"
]
_ACTIVE_STATUSES = {"pending", "running", "paused"}
_MAILBOX_NAMESPACE = UUID("bf2454ff-b698-45ac-b899-5fc53aa8bfb2")


def _now() -> str:
    return datetime.now().isoformat()


def _workspace_path(workspace_path: str | Path | None) -> Path:
    runtime_root = get_runtime_state_root()
    default = runtime_root.parent if runtime_root is not None else Path.cwd()
    return Path(workspace_path or default).expanduser().resolve()


@dataclass
class SubTaskRecord:
    sub_task_id: str
    root_session_id: str
    sub_session_id: str
    parent_task_id: str | None = None
    subagent_name: str = ""
    directive: str = ""
    model: str | None = None
    disallowed_tools: list[str] = field(default_factory=list)
    status: SubTaskStatus = "pending"
    origin_source: Literal["agent_spawn", "cli_dispatch"] = "agent_spawn"
    session_generation: int = 0
    run_epoch: int = 1
    checkpoint_scope_id: str = ""
    checkpoint_version: int | None = None
    output_log_path: str | None = None
    current_step: str = ""
    progress_percentage: float = 0.0
    result_summary: str | None = None
    error: str | None = None
    token_usage: dict[str, int] = field(default_factory=dict)
    artifact_refs: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=_now)
    started_at: str | None = None
    updated_at: str = field(default_factory=_now)
    completed_at: str | None = None
    reply_target: dict[str, Any] | None = None
    sandbox_attach_descriptor: dict[str, Any] | None = None
    dispatched_to_worker: bool = False


@dataclass
class SubTaskCompletionEnvelope:
    envelope_id: str
    root_session_id: str
    sub_task_id: str
    sub_session_id: str
    subagent_name: str
    status: TerminalStatus
    summary: str
    error: str | None = None
    artifact_refs: list[str] = field(default_factory=list)
    token_usage: dict[str, int] = field(default_factory=dict)
    session_generation: int = 0
    delivery_state: Literal["pending", "leased", "acked", "superseded"] = "pending"
    lease_owner: str | None = None
    leased_at_epoch: float | None = None
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)


def format_subtask_notification(envelope: SubTaskCompletionEnvelope) -> str:
    attributes = {
        "task_id": envelope.sub_task_id,
        "subagent": envelope.subagent_name,
        "status": envelope.status,
        "envelope_id": envelope.envelope_id,
    }
    opening = " ".join(f"{name}={quoteattr(value)}" for name, value in attributes.items())
    body = [envelope.summary or envelope.error or ""]
    if envelope.error and envelope.error != body[0]:
        body.append(envelope.error)
    body.extend(f"Artifact: {ref}" for ref in envelope.artifact_refs)
    content = escape("\n".join(body))
    return f"<subtask_notification {opening}>\n{content}\n</subtask_notification>"


class SessionMailbox:
    """An append-only mailbox, with serialized read/transition/write operations."""

    _lock = RLock()

    def __init__(self, workspace_path: str | Path | None):
        self.workspace_path = _workspace_path(workspace_path)

    def path_for(self, root_session_id: str) -> Path:
        return (
            self.workspace_path / ".aworld" / "mailboxes"
            / f"{_safe_scope_component(root_session_id)}.jsonl"
        )

    @contextmanager
    def _transaction(self, root_session_id: str, *, create: bool = False):
        path = self.path_for(root_session_id)
        with self._lock:
            if not create and not path.exists():
                yield None, {}
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a+b") as stream:
                # The in-process lock also covers platforms without flock.
                if os.name == "posix":
                    from fcntl import LOCK_EX, flock

                    flock(stream.fileno(), LOCK_EX)
                stream.seek(0)
                records = {}
                while True:
                    offset = stream.tell()
                    line = stream.readline()
                    if not line:
                        break
                    if not line.endswith(b"\n"):
                        stream.truncate(offset)
                        break
                    envelope = SubTaskCompletionEnvelope(**json.loads(line))
                    records[envelope.envelope_id] = envelope
                yield stream, records

    @staticmethod
    def _append(stream, envelopes: Sequence[SubTaskCompletionEnvelope]) -> None:
        if envelopes:
            stream.write(b"".join(encode_checkpoint_json(env) + b"\n" for env in envelopes))
            stream.flush()
            os.fsync(stream.fileno())

    def enqueue(self, envelope: SubTaskCompletionEnvelope) -> SubTaskCompletionEnvelope:
        with self._transaction(envelope.root_session_id, create=True) as (stream, records):
            existing = records.get(envelope.envelope_id)
            if existing is not None:
                return existing
            self._append(stream, [envelope])
            return envelope

    def _deliverable(self, stream, records, session_generation, lease_ttl_seconds):
        deliverable = []
        superseded = []
        now = time.time()
        for envelope in records.values():
            if envelope.delivery_state not in {"pending", "leased"}:
                continue
            if session_generation is not None and envelope.session_generation != session_generation:
                if envelope.session_generation < session_generation:
                    superseded.append(replace(
                        envelope, delivery_state="superseded", lease_owner=None,
                        leased_at_epoch=None, updated_at=_now(),
                    ))
                continue
            if (
                envelope.delivery_state == "pending"
                or envelope.leased_at_epoch is None
                or now - envelope.leased_at_epoch >= lease_ttl_seconds
            ):
                deliverable.append(envelope)
        self._append(stream, superseded)
        return deliverable

    def list_deliverable(
        self, root_session_id: str, *, session_generation: int | None = None,
        lease_ttl_seconds: float = 120.0,
    ) -> list[SubTaskCompletionEnvelope]:
        with self._transaction(root_session_id) as (stream, records):
            return self._deliverable(stream, records, session_generation, lease_ttl_seconds)

    def lease_pending(
        self, root_session_id: str, *, lease_owner: str,
        session_generation: int | None = None, lease_ttl_seconds: float = 120.0,
    ) -> list[SubTaskCompletionEnvelope]:
        with self._transaction(root_session_id) as (stream, records):
            leased = [
                replace(env, delivery_state="leased", lease_owner=lease_owner,
                        leased_at_epoch=time.time(), updated_at=_now())
                for env in self._deliverable(
                    stream, records, session_generation, lease_ttl_seconds
                )
            ]
            self._append(stream, leased)
            return leased

    def ack(
        self, root_session_id: str, envelope_ids: Sequence[str], *, lease_owner: str | None = None,
    ) -> None:
        self._settle(root_session_id, envelope_ids, lease_owner, "acked")

    def release_lease(
        self, root_session_id: str, envelope_ids: Sequence[str], *, lease_owner: str | None = None,
    ) -> None:
        self._settle(root_session_id, envelope_ids, lease_owner, "pending")

    def supersede_generation(
        self, root_session_id: str, *, max_generation: int,
    ) -> list[SubTaskCompletionEnvelope]:
        with self._transaction(root_session_id) as (stream, records):
            superseded = []
            changes = []
            for envelope in records.values():
                if envelope.session_generation > max_generation or envelope.delivery_state == "acked":
                    continue
                if envelope.delivery_state != "superseded":
                    envelope = replace(
                        envelope, delivery_state="superseded", lease_owner=None,
                        leased_at_epoch=None, updated_at=_now(),
                    )
                    changes.append(envelope)
                superseded.append(envelope)
            self._append(stream, changes)
            return superseded

    def _settle(self, root_session_id, envelope_ids, lease_owner, state):
        with self._transaction(root_session_id) as (stream, records):
            changes = []
            for envelope_id in dict.fromkeys(envelope_ids):
                envelope = records.get(envelope_id)
                if envelope is None or envelope.delivery_state not in {"pending", "leased"}:
                    continue
                if state == "pending" and envelope.delivery_state != "leased":
                    continue
                if lease_owner is not None and envelope.lease_owner != lease_owner:
                    continue
                changes.append(replace(
                    envelope, delivery_state=state, lease_owner=None,
                    leased_at_epoch=None, updated_at=_now(),
                ))
            self._append(stream, changes)


async def persist_subtask_notifications(
    envelopes: Sequence[SubTaskCompletionEnvelope], *, session_id: str,
    user_id: str, agent_id: str, agent_name: str, task_id: str,
    memory=None, memory_config=None,
) -> list[tuple[SubTaskCompletionEnvelope, str]]:
    from aworld.memory.main import MemoryFactory
    from aworld.memory.models import MemoryHumanMessage, MessageMetadata

    if not envelopes:
        return []
    if memory is None:
        memory = MemoryFactory.instance()
    store = getattr(memory, "memory_store", memory)
    existing = {
        (item.metadata.get("ext_info") or {}).get("mailbox_envelope_id")
        for item in store.get_all(filters={"session_id": session_id, "user_id": user_id}) or []
        if isinstance(item, MemoryHumanMessage)
    }
    projected = []
    for env in envelopes:
        notification = format_subtask_notification(env)
        if env.envelope_id not in existing:
            # Stable storage identity also covers retries across worker processes.
            message_id = str(uuid5(_MAILBOX_NAMESPACE, f"{session_id}\0{env.envelope_id}"))
            item = MemoryHumanMessage(
                id=message_id,
                content=notification,
                metadata=MessageMetadata(
                    session_id=session_id, user_id=user_id, agent_id=agent_id,
                    agent_name=agent_name, task_id=task_id,
                    ext_info={
                        "mailbox_envelope_id": env.envelope_id,
                        "sub_task_id": env.sub_task_id,
                        "subagent_name": env.subagent_name,
                        "subtask_status": env.status,
                        "source": "subtask_mailbox",
                    },
                ),
                memory_type="message",
            )
            if store is memory:
                memory.add(item)
            else:
                await memory.add(item, agent_memory_config=memory_config)
            existing.add(env.envelope_id)
        projected.append((env, notification))
    return projected


async def reconcile_mailbox_to_memory(
    workspace_path: str | Path | None, session_id: str, user_id: str, agent_id: str,
    agent_name: str, task_id: str, session_generation: int | None = None,
    *, memory=None, memory_config=None,
) -> list[tuple[SubTaskCompletionEnvelope, str]]:
    if not session_id or "__sub__" in session_id or not agent_id:
        return []
    mailbox = SessionMailbox(workspace_path)
    owner = f"memory_{uuid4().hex}"
    leased = mailbox.lease_pending(
        session_id, lease_owner=owner, session_generation=session_generation,
    )
    envelope_ids = [env.envelope_id for env in leased]
    try:
        delivered = await persist_subtask_notifications(
            leased, session_id=session_id, user_id=user_id, agent_id=agent_id,
            agent_name=agent_name, task_id=task_id, memory=memory, memory_config=memory_config,
        )
        mailbox.ack(session_id, envelope_ids, lease_owner=owner)
        return delivered
    except BaseException:
        mailbox.release_lease(session_id, envelope_ids, lease_owner=owner)
        raise


WakeupHandler = Callable[[str, list[SubTaskCompletionEnvelope]], Awaitable[Any]]
WakeupScheduler = Callable[[Callable[[], Awaitable[None]]], Awaitable[bool]]
StaleGenerationNotifier = Callable[[SubTaskRecord, SubTaskCompletionEnvelope], Awaitable[Any]]


@dataclass
class _ParentSession:
    turn_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    active_turn_count: int = 0
    session_generation: int = 0
    handler: WakeupHandler | None = None
    schedule_wakeup: WakeupScheduler | None = None
    wakeup_task: asyncio.Task | None = None
    completion_count: int = 0
    retired_through: int = -1
    stale_notifier: StaleGenerationNotifier | None = None
    stale_notifications: dict[str, asyncio.Task] = field(default_factory=dict)
    pre_launch_binding: Callable[[SubTaskRecord], None] | None = None


@dataclass
class SubTaskHandle:
    asyncio_task: asyncio.Task | None = None
    aworld_task: Any = None
    child_steering: Any = None
    resume_runner: Callable[..., asyncio.Task] | None = None
    interrupt_for_resume: bool = False


async def cleanup_background_sandbox(sandbox: Any) -> None:
    try:
        await sandbox.cleanup()
    except Exception as exc:
        logger.warning(f"Background sandbox cleanup failed: {exc}")


class SubTaskRegistry:
    """Own task records and coordinate detached runs within a host workspace."""

    _instances: dict[Path, SubTaskRegistry] = {}
    _instances_lock = RLock()

    @classmethod
    def for_workspace(cls, workspace_path: str | Path | None = None) -> SubTaskRegistry:
        path = _workspace_path(workspace_path)
        with cls._instances_lock:
            if path not in cls._instances:
                cls._instances[path] = cls(path)
            return cls._instances[path]

    @classmethod
    def reset_for_testing(cls) -> None:
        with cls._instances_lock:
            cls._instances.clear()

    def __init__(self, workspace_path: Path):
        self.workspace_path = workspace_path
        self.mailbox = SessionMailbox(workspace_path)
        self.tasks_dir = workspace_path / ".aworld" / "tasks"
        self.metadata_file = self.tasks_dir / "subtasks.json"
        self._lock = RLock()
        self._records: dict[tuple[str, str], SubTaskRecord] = {}
        self._handles: dict[tuple[str, str], SubTaskHandle] = {}
        self._parents: dict[str, _ParentSession] = {}
        self._semaphores: dict[tuple[str, asyncio.AbstractEventLoop], asyncio.Semaphore] = {}
        self._load_records()

    def _load_records(self) -> None:
        if not self.metadata_file.exists():
            return
        changed = False
        for data in json.loads(self.metadata_file.read_text(encoding="utf-8")):
            record = SubTaskRecord(**data)
            if record.status in {"pending", "running"} and not record.dispatched_to_worker:
                record = replace(
                    record, status="interrupted", completed_at=_now(), updated_at=_now(),
                    error="Process exited before subtask completed; resumable from checkpoint",
                )
                changed = True
            self._records[record.root_session_id, record.sub_task_id] = record
        if changed:
            atomic_write_json(self.metadata_file, list(self._records.values()))
        # If the host exited between recording a terminal state and appending
        # its envelope, replay the completion using its deterministic identity.
        for record in self._records.values():
            if (
                record.origin_source == "agent_spawn" and not record.dispatched_to_worker
                and record.status not in _ACTIVE_STATUSES
            ):
                self._enqueue_completion(record)

    def put(self, record: SubTaskRecord) -> SubTaskRecord:
        key = (record.root_session_id, record.sub_task_id)
        with self._lock:
            records = {**self._records, key: record}
            atomic_write_json(self.metadata_file, list(records.values()))
            self._records = records
        return record

    def list_records(self, root_session_id: str) -> list[SubTaskRecord]:
        with self._lock:
            return [record for (session_id, _), record in self._records.items()
                    if session_id == root_session_id]

    def get_record(self, root_session_id: str, sub_task_id: str) -> SubTaskRecord | None:
        with self._lock:
            return self._records.get((root_session_id, sub_task_id))

    def get_handle(self, root_session_id: str, sub_task_id: str) -> SubTaskHandle | None:
        return self._handles.get((root_session_id, sub_task_id))

    def append_log(self, sub_task_id: str, text: str) -> None:
        self.tasks_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%H:%M:%S")
        with self.log_path(sub_task_id).open("a", encoding="utf-8") as stream:
            stream.writelines(f"[{timestamp}] {line}\n" for line in text.splitlines())

    def log_path(self, sub_task_id: str) -> Path:
        return self.tasks_dir / f"{_safe_scope_component(sub_task_id)}.log"

    async def enqueue_distributed(
        self, record: SubTaskRecord, *, worker, sandbox_id: str | None, timeout_seconds: int,
    ) -> str:
        from aworld.core.distributed_async import DistributedSubTaskSpec

        return await worker.enqueue_spec(DistributedSubTaskSpec(
            sub_task_id=record.sub_task_id, root_session_id=record.root_session_id,
            sub_session_id=record.sub_session_id, subagent_name=record.subagent_name,
            directive=record.directive, model=record.model, disallowed_tools=record.disallowed_tools,
            sandbox_id=sandbox_id, sandbox_attach_descriptor=record.sandbox_attach_descriptor,
            session_generation=record.session_generation, run_epoch=record.run_epoch,
            reply_target=record.reply_target, timeout_seconds=timeout_seconds,
        ))

    def launch(
        self, record: SubTaskRecord, runner: Callable[[SubTaskHandle], Awaitable[Any]],
        *, max_concurrent_subtasks: int, child_steering=None, resume_runner=None,
        trigger_wakeup: bool = True, sandbox: Any = None,
    ) -> asyncio.Task:
        parent = self._parents.get(record.root_session_id)
        if parent and record.session_generation <= parent.retired_through and parent.stale_notifier is None:
            raise ValueError("Cannot launch a subtask for a retired session generation")
        key = (record.root_session_id, record.sub_task_id)
        old_handle = self._handles.get(key)
        if old_handle and old_handle.asyncio_task and not old_handle.asyncio_task.done():
            raise ValueError(f"Task '{record.sub_task_id}' is already running")
        self.put(replace(record, status="pending", updated_at=_now()))
        handle = SubTaskHandle(child_steering=child_steering, resume_runner=resume_runner)
        self._handles[key] = handle
        loop = asyncio.get_running_loop()
        semaphore = self._semaphores.setdefault(
            (record.root_session_id, loop), asyncio.Semaphore(max_concurrent_subtasks),
        )
        if sandbox is not None:
            sandbox.acquire_task_ref(record.sub_task_id)
        released_sandbox = False

        def finish(status, *, result=None, error=None):
            task = handle.aworld_task
            context = getattr(task, "context", None)
            checkpoint = getattr(context, "_last_checkpoint_version", None)
            return self.finish(
                record.root_session_id, record.sub_task_id, status,
                trigger_wakeup=trigger_wakeup, publish=status != "paused",
                result_summary=result, error=error,
                progress_percentage=100.0,
                checkpoint_version=checkpoint or record.checkpoint_version,
                token_usage=dict(getattr(context, "token_usage", None) or {}),
            )

        async def run():
            nonlocal released_sandbox
            try:
                async with semaphore:
                    self.put(replace(record, status="running", started_at=_now(), updated_at=_now()))
                    result = await runner(handle)
                from aworld.core.common import TaskStatusValue

                status = getattr(handle.aworld_task, "task_status", None)
                if status == TaskStatusValue.INTERRUPTED:
                    finish("paused" if handle.interrupt_for_resume else "interrupted")
                elif status == TaskStatusValue.CANCELLED:
                    finish("cancelled", error="Task cancelled by user")
                else:
                    finish("completed", result=str(result or ""))
            except asyncio.CancelledError:
                finish("cancelled", error="Task cancelled by user")
                raise
            except TimeoutError as exc:
                finish("timeout", error=str(exc) or "Background task timed out")
            except Exception as exc:
                logger.warning(f"Background task {record.sub_task_id} failed: {exc}")
                finish("failed", error=str(exc))
            finally:
                if sandbox is not None:
                    released_sandbox = True
                    if sandbox.release_task_ref(record.sub_task_id) == 0:
                        await cleanup_background_sandbox(sandbox)

        task = loop.create_task(run(), name=f"subtask:{record.sub_task_id}")
        handle.asyncio_task = task

        def finalize(completed):
            # A task cancelled before entering run() never executes its finally block.
            if sandbox is not None and not released_sandbox:
                if sandbox.release_task_ref(record.sub_task_id) == 0:
                    loop.create_task(cleanup_background_sandbox(sandbox))
            current = self.get_record(*key)
            if completed.cancelled() and current.run_epoch == record.run_epoch and current.status in {
                "pending", "running",
            }:
                current = finish("cancelled", error="Task cancelled by user")
            handle.aworld_task = None
            if current.status in {"completed", "cancelled"}:
                handle.resume_runner = None
                handle.child_steering = None

        task.add_done_callback(finalize)
        return task

    def request_cancel(self, root_session_id: str, sub_task_id: str) -> bool | None:
        record = self.get_record(root_session_id, sub_task_id)
        if record is None:
            return None
        handle = self.get_handle(root_session_id, sub_task_id)
        task = handle.asyncio_task if handle else None
        if task is None or task.done() or task.cancelling():
            return False
        if handle.aworld_task is not None:
            handle.aworld_task.request_cancel()
        task.cancel()
        return True

    async def cancel(self, root_session_id: str, sub_task_id: str) -> bool | None:
        cancelled = self.request_cancel(root_session_id, sub_task_id)
        if cancelled:
            handle = self.get_handle(root_session_id, sub_task_id)
            await asyncio.gather(handle.asyncio_task, return_exceptions=True)
        return cancelled

    def cancel_generation(self, root_session_id: str, *, max_generation: int) -> list[str]:
        self.retire_generation(root_session_id, max_generation=max_generation)
        cancelled = []
        for record in self.list_records(root_session_id):
            if record.session_generation > max_generation or record.status not in _ACTIVE_STATUSES:
                continue
            if not self.request_cancel(root_session_id, record.sub_task_id):
                self.finish(root_session_id, record.sub_task_id, "cancelled", publish=False)
            cancelled.append(record.sub_task_id)
        return cancelled

    def is_generation_retired(self, root_session_id: str, session_generation: int) -> bool:
        parent = self._parents.get(root_session_id)
        return parent is not None and session_generation <= parent.retired_through

    def retire_generation(self, root_session_id: str, *, max_generation: int) -> None:
        with self._lock:
            parent = self._parents.setdefault(root_session_id, _ParentSession())
            parent.retired_through = max(parent.retired_through, max_generation)
            self._notify_stale_completions(root_session_id, parent)

    def register_stale_generation_notifier(
        self, root_session_id: str, handler: StaleGenerationNotifier | None,
    ) -> None:
        with self._lock:
            parent = self._parents.setdefault(root_session_id, _ParentSession())
            parent.stale_notifier = handler

    def _notify_stale_completions(self, root_session_id: str, parent: _ParentSession) -> None:
        for envelope in self.mailbox.supersede_generation(
            root_session_id, max_generation=parent.retired_through,
        ):
            if parent.stale_notifier is None or envelope.envelope_id in parent.stale_notifications:
                continue
            record = self.get_record(root_session_id, envelope.sub_task_id)
            if record is not None:
                task = asyncio.create_task(self._notify_stale(parent.stale_notifier, record, envelope))
                parent.stale_notifications[envelope.envelope_id] = task
                task.add_done_callback(
                    lambda _, envelope_id=envelope.envelope_id: parent.stale_notifications.pop(envelope_id, None)
                )

    @staticmethod
    async def _notify_stale(handler, record, envelope) -> None:
        try:
            await handler(record, envelope)
        except Exception as exc:
            logger.warning(f"Stale subtask notification failed for {envelope.envelope_id}: {exc}")

    def register_pre_launch_binding(
        self, root_session_id: str, handler: Callable[[SubTaskRecord], None],
    ) -> None:
        self._parents.setdefault(root_session_id, _ParentSession()).pre_launch_binding = handler

    def bind_subtask_before_launch(self, record: SubTaskRecord) -> None:
        parent = self._parents.get(record.root_session_id)
        if parent is not None and parent.pre_launch_binding is not None:
            parent.pre_launch_binding(record)

    def finish(
        self, root_session_id: str, sub_task_id: str, status: SubTaskStatus,
        *, trigger_wakeup: bool = True, publish: bool = True, **changes,
    ) -> SubTaskRecord:
        with self._lock:
            record = self._records[root_session_id, sub_task_id]
            record = self.put(replace(
                record, status=status, completed_at=_now(), updated_at=_now(), **changes,
            ))
            if publish:
                self._enqueue_completion(record)
                parent = self._parents.setdefault(root_session_id, _ParentSession())
                parent.completion_count += 1
                if record.session_generation <= parent.retired_through:
                    self._notify_stale_completions(root_session_id, parent)
                elif trigger_wakeup:
                    self._schedule_wakeup_if_needed(root_session_id)
            return record

    def _enqueue_completion(self, record: SubTaskRecord) -> None:
        self.mailbox.enqueue(SubTaskCompletionEnvelope(
            envelope_id=f"env_{record.sub_task_id}_e{record.run_epoch}",
            root_session_id=record.root_session_id,
            sub_task_id=record.sub_task_id,
            sub_session_id=record.sub_session_id,
            subagent_name=record.subagent_name,
            status=record.status,
            summary=record.result_summary or "",
            error=record.error,
            artifact_refs=record.artifact_refs,
            token_usage=record.token_usage,
            session_generation=record.session_generation,
        ))

    def begin_parent_turn(self, root_session_id: str, *, session_generation: int = 0) -> None:
        # The synchronous entry point shares the lock used by completion
        # publication and end-of-turn bookkeeping.
        with self._lock:
            parent = self._parents.setdefault(root_session_id, _ParentSession())
            parent.active_turn_count += 1
            parent.session_generation = session_generation

    async def end_parent_turn(self, root_session_id: str) -> None:
        with self._lock:
            parent = self._parents.get(root_session_id)
            if parent is None or not parent.active_turn_count:
                return
            parent.active_turn_count -= 1
            self._schedule_wakeup_if_needed(root_session_id)

    @asynccontextmanager
    async def parent_turn(self, root_session_id: str, *, session_generation: int = 0):
        parent = self._parents.setdefault(root_session_id, _ParentSession())
        async with parent.turn_lock:
            self.begin_parent_turn(root_session_id, session_generation=session_generation)
            try:
                yield
            finally:
                await self.end_parent_turn(root_session_id)

    def register_wakeup_handler(
        self, root_session_id: str, handler: WakeupHandler | None, *,
        enabled: bool = True, session_generation: int = 0, schedule: WakeupScheduler | None = None,
    ) -> None:
        with self._lock:
            parent = self._parents.setdefault(root_session_id, _ParentSession())
            parent.handler = handler if enabled else None
            parent.schedule_wakeup = schedule
            parent.session_generation = session_generation

    def _schedule_wakeup_if_needed(self, root_session_id: str) -> None:
        parent = self._parents[root_session_id]
        if (
            parent.handler is None or parent.session_generation <= parent.retired_through
            or (parent.active_turn_count and parent.schedule_wakeup is None)
            or (parent.wakeup_task is not None and not parent.wakeup_task.done())
            or not self.mailbox.list_deliverable(
                root_session_id, session_generation=parent.session_generation,
            )
        ):
            return
        parent.wakeup_task = asyncio.create_task(
            self._dispatch_wakeup(root_session_id, parent), name=f"subtask-wakeup:{root_session_id}",
        )

    async def _dispatch_wakeup(self, root_session_id: str, parent: _ParentSession) -> None:
        if parent.schedule_wakeup is None:
            await asyncio.sleep(0.02)
            await self._run_wakeup(root_session_id, parent)
            return
        finished = asyncio.Event()

        async def run() -> None:
            try:
                await self._run_wakeup(root_session_id, parent)
            finally:
                finished.set()

        await parent.schedule_wakeup(run)
        await finished.wait()

    async def _run_wakeup(self, root_session_id: str, parent: _ParentSession) -> None:
        retry_if_new = False
        try:
            async with parent.turn_lock:
                with self._lock:
                    handler = parent.handler
                    if (
                        handler is None or parent.active_turn_count
                        or parent.session_generation <= parent.retired_through
                    ):
                        return
                    generation = parent.session_generation
                    completion_count = parent.completion_count
                    owner = f"wakeup_{uuid4().hex[:8]}"
                    envelopes = self.mailbox.lease_pending(
                        root_session_id, lease_owner=owner, session_generation=generation,
                    )
                    if not envelopes:
                        return
                    self.begin_parent_turn(root_session_id, session_generation=generation)
                ids = [env.envelope_id for env in envelopes]
                try:
                    await handler(root_session_id, envelopes)
                    self.mailbox.ack(root_session_id, ids, lease_owner=owner)
                    retry_if_new = True
                except BaseException as exc:
                    self.mailbox.release_lease(root_session_id, ids, lease_owner=owner)
                    retry_if_new = parent.completion_count != completion_count
                    if not isinstance(exc, Exception):
                        raise
                    logger.warning(f"Subtask wake-up failed for {root_session_id}: {exc}")
                finally:
                    await self.end_parent_turn(root_session_id)
        finally:
            with self._lock:
                parent.wakeup_task = None
                if retry_if_new:
                    self._schedule_wakeup_if_needed(root_session_id)

    def render_prompt_projection(
        self, root_session_id: str, *, session_generation: int | None = None, limit: int = 12,
    ) -> str:
        records = [
            record for record in self.list_records(root_session_id)
            if session_generation is None or record.session_generation == session_generation
        ]
        records.sort(key=lambda record: record.updated_at, reverse=True)
        records.sort(key=lambda record: record.status not in _ACTIVE_STATUSES)
        lines = []
        for record in records[:max(0, limit)]:
            attributes = {
                "task_id": record.sub_task_id,
                "subagent": record.subagent_name,
                "status": record.status,
            }
            if record.checkpoint_version is not None:
                attributes["checkpoint_version"] = str(record.checkpoint_version)
            opening = " ".join(f"{name}={quoteattr(value)}" for name, value in attributes.items())
            summary = escape((record.result_summary or record.error or record.directive)[:240])
            lines.append(f"<subtask {opening}>{summary}</subtask>")
        if not lines:
            return ""
        return "\n".join(["<async_subtasks>", *lines, "</async_subtasks>"])
