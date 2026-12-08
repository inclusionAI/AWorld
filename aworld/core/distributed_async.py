"""Distributed checkpoint, steering, output and task delivery backends."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from threading import RLock, Thread
from typing import TYPE_CHECKING, Any, Protocol, TypeVar

from pydantic import TypeAdapter

from aworld.checkpoint import BaseCheckpointRepository, Checkpoint
from aworld.core.context.session_resume import (
    CheckpointScope,
    CheckpointVersionConflictError,
    encode_checkpoint_json,
)

if TYPE_CHECKING:
    from aworld_cli.steering.store import SteeringRecord

    from aworld.core.async_subtask import SubTaskCompletionEnvelope
    from aworld.sandbox.lease import SandboxLeaseManager

T = TypeVar("T")
StreamEntry = tuple[str, dict[str, str]]
Delivery = tuple[str, dict[str, str], int]


class StaleFencingTokenError(CheckpointVersionConflictError):
    """A newer lease has fenced off the writer."""


def _encode(value: Any) -> str:
    return encode_checkpoint_json(value).decode("utf-8")


def _decode(value: str) -> Any:
    def reject_constant(constant: str) -> None:
        raise ValueError(f"Invalid JSON constant: {constant}")

    return json.loads(value, parse_constant=reject_constant)


def _run_sync(fn: Callable[..., Awaitable[T]], *args: Any, **kwargs: Any) -> T:
    async def run() -> T:
        return await fn(*args, **kwargs)

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(run())

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(run())).result()


class AtomicTransaction(Protocol):
    """Read through the transaction and stage writes for commit."""

    async def get(self, key: str) -> str | None: ...
    async def set(self, key: str, value: str) -> None: ...
    async def delete(self, key: str) -> None: ...
    async def incr(self, key: str) -> int: ...
    async def hget(self, key: str, field: str) -> str | None: ...
    async def hset(self, key: str, field: str, value: str) -> None: ...
    async def hgetall(self, key: str) -> dict[str, str]: ...
    async def xadd(self, stream: str, fields: Mapping[str, str]) -> None: ...


class AsyncKeyValueStreamBackend(Protocol):
    async def get(self, key: str) -> str | None: ...
    async def set(self, key: str, value: str) -> None: ...
    async def delete(self, key: str) -> None: ...
    async def incr(self, key: str) -> int: ...
    async def hget(self, key: str, field: str) -> str | None: ...
    async def hset(self, key: str, field: str, value: str) -> None: ...
    async def hgetall(self, key: str) -> dict[str, str]: ...
    async def eval_atomic(self, fn: Callable[[AtomicTransaction], Awaitable[T]]) -> T:
        """Run a retryable callback that awaits only operations on its transaction."""
        ...

    async def xadd(
        self, stream: str, fields: Mapping[str, str], *, maxlen: int | None = None,
    ) -> str: ...

    async def xread(
        self, stream: str, *, cursor: str = "0-0", count: int = 100,
    ) -> list[StreamEntry]: ...

    async def xgroup_create(self, stream: str, group: str) -> None: ...

    async def xreadgroup(
        self, group: str, consumer: str, stream: str, *, count: int = 10,
    ) -> list[Delivery]: ...

    async def xautoclaim(
        self, group: str, consumer: str, stream: str, *, min_idle_ms: int, count: int = 10,
    ) -> list[Delivery]: ...

    async def xack(self, stream: str, group: str, *entry_ids: str) -> int: ...


class _BufferedTransaction:
    def __init__(self, reader: Any):
        self.reader = reader
        self.operations: list[tuple[str, tuple[Any, ...]]] = []
        self.values: dict[str, str | None] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.reset_hashes: set[str] = set()

    async def get(self, key: str) -> str | None:
        if key not in self.values:
            self.values[key] = await self.reader.get(key)
        return self.values[key]

    async def set(self, key: str, value: str) -> None:
        self.values[key] = value
        self.hashes[key] = {}
        self.reset_hashes.add(key)
        self.operations.append(("set", (key, value)))

    async def delete(self, key: str) -> None:
        self.values[key] = None
        self.hashes[key] = {}
        self.reset_hashes.add(key)
        self.operations.append(("delete", (key,)))

    async def incr(self, key: str) -> int:
        value = int(await self.get(key) or 0) + 1
        await self.set(key, str(value))
        return value

    async def hget(self, key: str, field: str) -> str | None:
        staged = self.hashes.get(key, {})
        if field in staged or key in self.reset_hashes:
            return staged.get(field)
        return await self.reader.hget(key, field)

    async def hset(self, key: str, field: str, value: str) -> None:
        self.hashes.setdefault(key, {})[field] = value
        self.operations.append(("hset", (key, field, value)))

    async def hgetall(self, key: str) -> dict[str, str]:
        current = {} if key in self.reset_hashes else await self.reader.hgetall(key)
        return {**current, **self.hashes.get(key, {})}

    async def xadd(self, stream: str, fields: Mapping[str, str]) -> None:
        self.operations.append(("xadd", (stream, dict(fields))))


def _stream_id(value: str) -> tuple[int, int]:
    ms, _, seq = value.partition("-")
    return int(ms), int(seq or 0)


@dataclass
class _PendingEntry:
    consumer: str
    claimed_at_ms: int
    deliveries: int = 1


@dataclass
class _ConsumerGroup:
    cursor: str = "0-0"
    pending: dict[str, _PendingEntry] = field(default_factory=dict)


class InMemoryRedisStreamEmulator:
    """A Redis-shaped backend shared safely by workers on separate threads or loops."""

    def __init__(self, *, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._lock = RLock()
        self._values: dict[str, str] = {}
        self._hashes: dict[str, dict[str, str]] = {}
        self._streams: dict[str, dict[str, dict[str, str]]] = {}
        self._last_ids: dict[str, tuple[int, int]] = {}
        self._groups: dict[tuple[str, str], _ConsumerGroup] = {}

    async def get(self, key: str) -> str | None:
        with self._lock:
            return self._values.get(key)

    async def set(self, key: str, value: str) -> None:
        with self._lock:
            await self.delete(key)
            self._values[key] = value

    async def delete(self, key: str) -> None:
        with self._lock:
            self._values.pop(key, None)
            self._hashes.pop(key, None)
            if self._streams.pop(key, None) is not None:
                self._last_ids.pop(key, None)
                for address in [address for address in self._groups if address[0] == key]:
                    del self._groups[address]

    async def incr(self, key: str) -> int:
        with self._lock:
            value = int(self._values.get(key, "0")) + 1
            self._values[key] = str(value)
            return value

    async def hget(self, key: str, field: str) -> str | None:
        with self._lock:
            return self._hashes.get(key, {}).get(field)

    async def hset(self, key: str, field: str, value: str) -> None:
        with self._lock:
            self._hashes.setdefault(key, {})[field] = value

    async def hgetall(self, key: str) -> dict[str, str]:
        with self._lock:
            return dict(self._hashes.get(key, {}))

    async def eval_atomic(self, fn: Callable[[AtomicTransaction], Awaitable[T]]) -> T:
        with self._lock:
            tx = _BufferedTransaction(self)

            async def commit() -> T:
                result = await fn(tx)
                for command, args in tx.operations:
                    await getattr(self, command)(*args)
                return result

            # The lock covers threads. Require operations to complete without yielding
            # so a second task on the same thread cannot re-enter the transaction.
            operation = commit()
            try:
                operation.send(None)
            except StopIteration as done:
                return done.value
            finally:
                operation.close()
            raise RuntimeError("Atomic callbacks may await only transaction operations")

    async def xadd(
        self, stream: str, fields: Mapping[str, str], *, maxlen: int | None = None,
    ) -> str:
        with self._lock:
            previous_ms, previous_seq = self._last_ids.get(stream, (0, 0))
            ms = max(previous_ms, int(self._clock() * 1000))
            seq = previous_seq + 1 if ms == previous_ms else 0
            entry_id = f"{ms}-{seq}"
            self._last_ids[stream] = (ms, seq)
            entries = self._streams.setdefault(stream, {})
            entries[entry_id] = dict(fields)
            if maxlen is not None:
                while len(entries) > max(0, maxlen):
                    del entries[next(iter(entries))]
            return entry_id

    async def xread(
        self, stream: str, *, cursor: str = "0-0", count: int = 100,
    ) -> list[StreamEntry]:
        with self._lock:
            if count <= 0:
                return []
            after = _stream_id(cursor)
            entries = []
            for entry_id, fields in self._streams.get(stream, {}).items():
                if _stream_id(entry_id) > after:
                    entries.append((entry_id, dict(fields)))
                    if len(entries) == count:
                        break
            return entries

    async def xgroup_create(self, stream: str, group: str) -> None:
        with self._lock:
            self._streams.setdefault(stream, {})
            self._groups.setdefault((stream, group), _ConsumerGroup())

    async def xreadgroup(
        self, group: str, consumer: str, stream: str, *, count: int = 10,
    ) -> list[Delivery]:
        with self._lock:
            state = self._groups[stream, group]
            entries = await self.xread(stream, cursor=state.cursor, count=count)
            now = int(self._clock() * 1000)
            for entry_id, _ in entries:
                state.pending[entry_id] = _PendingEntry(consumer, now)
                state.cursor = entry_id
            return [(entry_id, fields, 1) for entry_id, fields in entries]

    async def xautoclaim(
        self, group: str, consumer: str, stream: str, *, min_idle_ms: int, count: int = 10,
    ) -> list[Delivery]:
        with self._lock:
            if count <= 0:
                return []
            state = self._groups[stream, group]
            entries = self._streams[stream]
            now = int(self._clock() * 1000)
            claimed = []
            for entry_id, pending in list(state.pending.items()):
                if now - pending.claimed_at_ms < min_idle_ms:
                    continue
                fields = entries.get(entry_id)
                if fields is None:
                    del state.pending[entry_id]
                    continue
                pending.consumer = consumer
                pending.claimed_at_ms = now
                pending.deliveries += 1
                claimed.append((entry_id, dict(fields), pending.deliveries))
                if len(claimed) == count:
                    break
            return claimed

    async def xack(self, stream: str, group: str, *entry_ids: str) -> int:
        with self._lock:
            state = self._groups.get((stream, group))
            if state is None:
                return 0
            return sum(state.pending.pop(entry_id, None) is not None for entry_id in entry_ids)


def _redis_text(value: str | bytes) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else value


def _redis_fields(values: Mapping) -> dict[str, str]:
    return {_redis_text(key): _redis_text(value) for key, value in values.items()}


class _WatchedRedisReader:
    def __init__(self, pipeline: Any):
        self.pipeline = pipeline

    async def get(self, key: str) -> str | None:
        await self.pipeline.watch(key)
        value = await self.pipeline.get(key)
        return None if value is None else _redis_text(value)

    async def hgetall(self, key: str) -> dict[str, str]:
        await self.pipeline.watch(key)
        return _redis_fields(await self.pipeline.hgetall(key))

    async def hget(self, key: str, field: str) -> str | None:
        await self.pipeline.watch(key)
        value = await self.pipeline.hget(key, field)
        return None if value is None else _redis_text(value)


class RedisAsyncKeyValueStreamAdapter:
    """Adapt a dedicated redis.asyncio or aioredis client on an owned event loop.

    Use a fresh client. Its connection pool stays on the adapter's loop so sync
    checkpoint and steering calls can share it with async callers. Close with
    aclose() when the runtime shuts down.
    """

    def __init__(self, client: Any):
        self.client = client
        self._loop = asyncio.new_event_loop()
        self._thread = Thread(target=self._loop.run_forever, name="aworld-redis", daemon=True)
        self._thread.start()

    @classmethod
    def from_url(cls, url: str, **options: Any) -> RedisAsyncKeyValueStreamAdapter:
        from redis.asyncio import Redis

        return cls(Redis.from_url(url, **options))

    async def _run(self, fn: Callable[..., Awaitable[T]], *args: Any, **kwargs: Any) -> T:
        if asyncio.get_running_loop() is self._loop:
            return await fn(*args, **kwargs)

        async def run() -> T:
            return await fn(*args, **kwargs)

        operation = run()
        try:
            future = asyncio.run_coroutine_threadsafe(operation, self._loop)
        except RuntimeError:
            operation.close()
            raise
        return await asyncio.wrap_future(future)

    async def aclose(self) -> None:
        close = getattr(self.client, "aclose", None) or self.client.close
        try:
            await self._run(close)
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            await asyncio.to_thread(self._thread.join)
            self._loop.close()

    async def _call(self, command: str, *args: Any, **kwargs: Any) -> Any:
        return await self._run(getattr(self.client, command), *args, **kwargs)

    async def get(self, key: str) -> str | None:
        value = await self._call("get", key)
        return None if value is None else _redis_text(value)

    async def set(self, key: str, value: str) -> None:
        await self._call("set", key, value)

    async def delete(self, key: str) -> None:
        await self._call("delete", key)

    async def incr(self, key: str) -> int:
        return await self._call("incr", key)

    async def hget(self, key: str, field: str) -> str | None:
        value = await self._call("hget", key, field)
        return None if value is None else _redis_text(value)

    async def hset(self, key: str, field: str, value: str) -> None:
        await self._call("hset", key, field, value)

    async def hgetall(self, key: str) -> dict[str, str]:
        return _redis_fields(await self._call("hgetall", key))

    async def eval_atomic(self, fn: Callable[[AtomicTransaction], Awaitable[T]]) -> T:
        async def transact() -> T:
            while True:
                try:
                    async with self.client.pipeline(transaction=True) as pipeline:
                        tx = _BufferedTransaction(_WatchedRedisReader(pipeline))
                        result = await fn(tx)
                        pipeline.multi()
                        for command, args in tx.operations:
                            getattr(pipeline, command)(*args)
                        await pipeline.execute()
                        return result
                except Exception as exc:
                    # Both redis.asyncio and aioredis expose their own WatchError.
                    if type(exc).__name__ != "WatchError":
                        raise

        return await self._run(transact)

    async def xadd(
        self, stream: str, fields: Mapping[str, str], *, maxlen: int | None = None,
    ) -> str:
        entry_id = await self._call("xadd", stream, dict(fields), maxlen=maxlen, approximate=False)
        return _redis_text(entry_id)

    async def xread(
        self, stream: str, *, cursor: str = "0-0", count: int = 100,
    ) -> list[StreamEntry]:
        if count <= 0:
            return []
        streams = await self._call("xread", {stream: cursor}, count=count)
        return [
            (_redis_text(entry_id), _redis_fields(fields))
            for _, entries in streams for entry_id, fields in entries
        ]

    async def xgroup_create(self, stream: str, group: str) -> None:
        try:
            await self._call("xgroup_create", stream, group, id="0-0", mkstream=True)
        except Exception as exc:
            if type(exc).__name__ != "ResponseError" or not str(exc).startswith("BUSYGROUP "):
                raise

    async def xreadgroup(
        self, group: str, consumer: str, stream: str, *, count: int = 10,
    ) -> list[Delivery]:
        if count <= 0:
            return []
        streams = await self._call("xreadgroup", group, consumer, {stream: ">"}, count=count)
        return [
            (_redis_text(entry_id), _redis_fields(fields), 1)
            for _, entries in streams for entry_id, fields in entries
        ]

    async def xautoclaim(
        self, group: str, consumer: str, stream: str, *, min_idle_ms: int, count: int = 10,
    ) -> list[Delivery]:
        if count <= 0:
            return []

        async def claim() -> list[Delivery]:
            cursor = "0-0"
            claimed = []
            while len(claimed) < count:
                cursor, entries, *_ = await self.client.xautoclaim(
                    stream, group, consumer, min_idle_ms,
                    start_id=cursor, count=count - len(claimed),
                )
                if entries:
                    async with self.client.pipeline(transaction=False) as pipeline:
                        for entry_id, _ in entries:
                            pipeline.xpending_range(stream, group, entry_id, entry_id, 1)
                        pending = await pipeline.execute()
                    for (entry_id, fields), info in zip(entries, pending):
                        if info and _redis_text(info[0]["consumer"]) == consumer:
                            claimed.append((
                                _redis_text(entry_id), _redis_fields(fields),
                                info[0]["times_delivered"],
                            ))
                if _redis_text(cursor) == "0-0":
                    break
            return claimed

        return await self._run(claim)

    async def xack(self, stream: str, group: str, *entry_ids: str) -> int:
        return await self._call("xack", stream, group, *entry_ids) if entry_ids else 0


class DistributedCheckpointRepository(BaseCheckpointRepository):
    def __init__(self, backend: AsyncKeyValueStreamBackend):
        self.backend = backend

    @staticmethod
    def _scope_id(session_id: str, scope: CheckpointScope | str | None) -> str:
        return scope.scope_id if isinstance(scope, CheckpointScope) else scope or session_id

    def put(self, checkpoint: Checkpoint, **kwargs: Any) -> None:
        _run_sync(self.aput, checkpoint, **kwargs)

    async def aput(
        self, checkpoint: Checkpoint, *, scope: CheckpointScope | str | None = None,
        auto_version: bool = False, expected_version: int | None = None,
        retention: int = 3, fencing_token: int | None = None,
    ) -> None:
        session_id = checkpoint.metadata.session_id
        scope_id = self._scope_id(
            session_id, scope or getattr(checkpoint.metadata, "checkpoint_scope_id", None),
        )
        prefix = f"ckpt:{scope_id}"

        async def commit(tx: AtomicTransaction) -> Checkpoint | CheckpointVersionConflictError:
            if fencing_token is not None:
                token_key = f"{prefix}:max_fencing_token"
                highest = int(await tx.get(token_key) or 0)
                if fencing_token < highest:
                    raise StaleFencingTokenError(
                        f"Stale fencing token {fencing_token} < {highest} for scope {scope_id}"
                    )
                await tx.set(token_key, str(fencing_token))
            head = await tx.get(f"{prefix}:head")
            head_version = _decode(head)["version"] if head is not None else 0
            if expected_version is not None and head_version != expected_version:
                return CheckpointVersionConflictError(
                    f"Expected checkpoint head {expected_version}, found {head_version}"
                )
            version = head_version + 1 if auto_version else checkpoint.version
            if version <= head_version:
                return CheckpointVersionConflictError(
                    f"Checkpoint version {version} must be greater than head {head_version}"
                )

            metadata = checkpoint.metadata.model_copy(update={"checkpoint_scope_id": scope_id})
            committed = checkpoint.model_copy(update={"version": version, "metadata": metadata})
            payload = _encode(committed)
            versions = _decode(await tx.get(f"{prefix}:versions") or "[]")
            versions.append(version)
            keep = max(1, retention)
            await tx.set(f"{prefix}:v:{version}", payload)
            await tx.set(f"{prefix}:head", payload)
            await tx.set(f"{prefix}:versions", _encode(versions[-keep:]))
            if head is None:
                await tx.hset("ckpt:scopes", scope_id, "1")
            for old_version in versions[:-keep]:
                await tx.delete(f"{prefix}:v:{old_version}")
            return committed

        committed = await self.backend.eval_atomic(commit)
        if isinstance(committed, CheckpointVersionConflictError):
            raise committed
        checkpoint.version = committed.version
        checkpoint.metadata = committed.metadata

    def get_by_session(
        self, session_id: str, *, scope: CheckpointScope | str | None = None,
    ) -> Checkpoint | None:
        return _run_sync(self.aget_by_session, session_id, scope=scope)

    async def aget_by_session(
        self, session_id: str, *, scope: CheckpointScope | str | None = None,
    ) -> Checkpoint | None:
        scope_id = self._scope_id(session_id, scope)
        head = await self.backend.get(f"ckpt:{scope_id}:head")
        return Checkpoint.model_validate_json(head) if head is not None else None

    def delete_by_session(
        self, session_id: str, *, scope: CheckpointScope | str | None = None,
    ) -> None:
        _run_sync(self.adelete_by_session, session_id, scope=scope)

    async def adelete_by_session(
        self, session_id: str, *, scope: CheckpointScope | str | None = None,
    ) -> None:
        prefix = f"ckpt:{self._scope_id(session_id, scope)}"

        async def delete(tx: AtomicTransaction) -> None:
            versions = _decode(await tx.get(f"{prefix}:versions") or "[]")
            for version in versions:
                await tx.delete(f"{prefix}:v:{version}")
            await tx.delete(f"{prefix}:versions")
            await tx.delete(f"{prefix}:head")

        await self.backend.eval_atomic(delete)

    def get(self, checkpoint_id: str) -> Checkpoint | None:
        return _run_sync(self.aget, checkpoint_id)

    async def aget(self, checkpoint_id: str) -> Checkpoint | None:
        return next(iter(await self.alist({"id": checkpoint_id})), None)

    def list(self, params: dict[str, Any]) -> list[Checkpoint]:
        return _run_sync(self.alist, params)

    async def alist(self, params: dict[str, Any]) -> list[Checkpoint]:
        scope_id = params.get("checkpoint_scope_id")
        scopes = [scope_id] if scope_id is not None else sorted(await self.backend.hgetall("ckpt:scopes"))
        checkpoints = []
        for scope in scopes:
            prefix = f"ckpt:{scope}"

            async def read(tx: AtomicTransaction) -> list[Checkpoint]:
                versions = _decode(await tx.get(f"{prefix}:versions") or "[]")
                return [
                    Checkpoint.model_validate_json(payload)
                    for version in reversed(versions)
                    if (payload := await tx.get(f"{prefix}:v:{version}")) is not None
                ]

            checkpoints.extend(await self.backend.eval_atomic(read))
        return [
            checkpoint for checkpoint in checkpoints
            if all(
                getattr(checkpoint, key, getattr(checkpoint.metadata, key, None)) == value
                for key, value in params.items()
            )
        ]


class RedisSteeringStore:
    def __init__(self, backend: AsyncKeyValueStreamBackend):
        self.backend = backend

    def append_event(self, record: SteeringRecord) -> None:
        _run_sync(self.aappend_event, record)

    async def aappend_event(self, record: SteeringRecord) -> None:
        prefix = f"steer:{record.scope_id}"
        payload = _encode(record)

        async def append(tx: AtomicTransaction) -> None:
            await tx.xadd(f"{prefix}:events", {"record": payload})
            await tx.hset(f"{prefix}:state", record.steer_id, payload)

        await self.backend.eval_atomic(append)

    def load_records(self, scope_id: str) -> list[SteeringRecord]:
        return _run_sync(self.aload_records, scope_id)

    async def aload_records(self, scope_id: str) -> list[SteeringRecord]:
        from aworld_cli.steering.store import SteeringRecord

        latest = await self.backend.hgetall(f"steer:{scope_id}:state")
        return sorted(
            (SteeringRecord(**_decode(record)) for record in latest.values()),
            key=lambda record: (record.sequence, record.created_at, record.steer_id),
        )

    def load_unapplied(self, scope_id: str) -> list[SteeringRecord]:
        return _run_sync(self.aload_unapplied, scope_id)

    async def aload_unapplied(self, scope_id: str) -> list[SteeringRecord]:
        return [
            record for record in await self.aload_records(scope_id)
            if record.state in ("queued", "committed")
        ]


class RedisStreamOutputBus:
    def __init__(self, backend: AsyncKeyValueStreamBackend, *, maxlen: int | None = None):
        self.backend = backend
        self.maxlen = maxlen

    async def publish_output(
        self, scope_id: str, run_id: str, *, event_type: str, payload: Any,
        seq: int | None = None, is_terminal: bool = False,
    ) -> str:
        event = _encode({
            "event_type": event_type, "payload": payload, "seq": seq, "is_terminal": is_terminal,
        })
        return await self.backend.xadd(f"out:{scope_id}:{run_id}", {"event": event}, maxlen=self.maxlen)

    async def read_from_cursor(
        self, scope_id: str, run_id: str, *, cursor: str = "0-0", count: int = 100,
    ) -> tuple[list[dict[str, Any]], str]:
        entries = await self.backend.xread(f"out:{scope_id}:{run_id}", cursor=cursor, count=count)
        return [_decode(fields["event"]) for _, fields in entries], entries[-1][0] if entries else cursor


@dataclass
class DistributedSubTaskSpec:
    sub_task_id: str
    root_session_id: str
    sub_session_id: str
    subagent_name: str
    directive: str
    schema_version: str = "aworld.subtask-spec/v1"
    model: str | None = None
    disallowed_tools: list[str] = field(default_factory=list)
    session_generation: int = 0
    run_epoch: int = 1
    sandbox_id: str | None = None
    sandbox_attach_descriptor: dict[str, Any] | None = None
    reply_target: dict[str, Any] | None = None
    timeout_seconds: int = 1800

    __pydantic_config__ = {"extra": "forbid"}

    def to_json(self) -> str:
        payload = _encode(self)
        self.from_json(payload)
        return payload

    @classmethod
    def from_json(cls, payload: str) -> DistributedSubTaskSpec:
        data = _decode(payload)
        if not isinstance(data, dict) or data.get("schema_version") != "aworld.subtask-spec/v1":
            raise ValueError("Unsupported distributed subtask schema version")
        spec = _SPEC_ADAPTER.validate_json(payload, strict=True)
        if spec.session_generation < 0 or spec.run_epoch < 1 or spec.timeout_seconds <= 0:
            raise ValueError("Invalid subtask generation, epoch or timeout")
        return spec


_SPEC_ADAPTER = TypeAdapter(DistributedSubTaskSpec)


async def _dead_letter(
    backend: AsyncKeyValueStreamBackend, stream: str, group: str, dlq: str,
    delivery: Delivery, error: str, *, worker_id: str,
) -> None:
    entry_id, raw_fields, delivery_count = delivery

    async def append(tx: AtomicTransaction) -> None:
        routed = f"{dlq}:routed"
        if await tx.hget(routed, entry_id) is None:
            await tx.xadd(dlq, {
                "entry_id": entry_id, "raw_fields": _encode(raw_fields), "error": error,
                "delivery_count": str(delivery_count), "worker_id": worker_id,
            })
            await tx.hset(routed, entry_id, "1")

    await backend.eval_atomic(append)
    await backend.xack(stream, group, entry_id)


class DistributedSessionMailbox:
    group = "aworld-parent-mailbox"

    def __init__(self, backend: AsyncKeyValueStreamBackend):
        self.backend = backend

    async def publish_envelope(
        self, envelope: SubTaskCompletionEnvelope, *,
        _before_publish: Callable[[AtomicTransaction], Awaitable[None]] | None = None,
    ) -> None:
        stream = f"mailbox:{envelope.root_session_id}"
        payload = _encode(envelope)

        async def publish(tx: AtomicTransaction) -> None:
            if _before_publish is not None:
                await _before_publish(tx)
            published = f"{stream}:published"
            if await tx.hget(published, envelope.envelope_id) is None:
                await tx.xadd(stream, {"envelope": payload})
                await tx.hset(published, envelope.envelope_id, "1")

        await self.backend.eval_atomic(publish)

    async def claim_envelopes(
        self, root_session_id: str, *, consumer_id: str, min_idle_ms: int = 30_000,
        max_deliveries: int = 3, count: int = 20,
    ) -> list[tuple[str, SubTaskCompletionEnvelope]]:
        from aworld.core.async_subtask import SubTaskCompletionEnvelope

        stream = f"mailbox:{root_session_id}"
        await self.backend.xgroup_create(stream, self.group)
        deliveries = await self.backend.xautoclaim(
            self.group, consumer_id, stream, min_idle_ms=min_idle_ms, count=count,
        )
        if len(deliveries) < count:
            deliveries += await self.backend.xreadgroup(
                self.group, consumer_id, stream, count=count - len(deliveries),
            )

        adapter = TypeAdapter(SubTaskCompletionEnvelope)
        claimed = []
        for delivery in deliveries:
            entry_id, fields, delivery_count = delivery
            if await self.backend.hget(f"{stream}:acked", entry_id) is not None:
                await self.backend.xack(stream, self.group, entry_id)
                continue
            try:
                if delivery_count > max_deliveries:
                    raise ValueError("Mailbox delivery limit exceeded")
                payload = fields["envelope"]
                _decode(payload)
                envelope = adapter.validate_json(payload, strict=True)
                if envelope.root_session_id != root_session_id or not envelope.envelope_id:
                    raise ValueError("Invalid mailbox envelope identity")
            except (KeyError, TypeError, ValueError) as exc:
                await _dead_letter(
                    self.backend, stream, self.group, f"{stream}:dlq", delivery, str(exc),
                    worker_id=consumer_id,
                )
                continue
            claimed.append((entry_id, envelope))
        return claimed

    async def ack_envelopes(self, root_session_id: str, entry_ids: Sequence[str]) -> None:
        stream = f"mailbox:{root_session_id}"

        async def mark_acked(tx: AtomicTransaction) -> None:
            for entry_id in entry_ids:
                await tx.hset(f"{stream}:acked", entry_id, "1")

        await self.backend.eval_atomic(mark_acked)
        await self.backend.xack(stream, self.group, *entry_ids)


class DistributedSubTaskWorker:
    queue = "subtask:queue"
    group = "aworld-subtask-workers"
    dlq = "subtask:dlq"

    def __init__(
        self, backend: AsyncKeyValueStreamBackend, mailbox: DistributedSessionMailbox | None = None,
    ):
        self.backend = backend
        self.mailbox = mailbox if mailbox is not None else DistributedSessionMailbox(backend)

    async def enqueue_spec(self, spec: DistributedSubTaskSpec) -> str:
        return await self.backend.xadd(self.queue, {"spec": spec.to_json()})

    async def process_next(
        self, *, worker_id: str,
        executor_fn: Callable[[DistributedSubTaskSpec, int | None], Awaitable[SubTaskCompletionEnvelope]],
        lease_manager: SandboxLeaseManager | None = None,
        min_idle_ms: int = 30_000, max_deliveries: int = 3,
    ) -> dict[str, Any] | None:
        """Execute a delivery whose executor commits its checkpoint before returning."""
        from aworld.sandbox.lease import SandboxLeaseBusyError

        await self.backend.xgroup_create(self.queue, self.group)
        deliveries = await self.backend.xautoclaim(
            self.group, worker_id, self.queue, min_idle_ms=min_idle_ms, count=1,
        )
        if not deliveries:
            deliveries = await self.backend.xreadgroup(self.group, worker_id, self.queue, count=1)
        if not deliveries:
            return None
        delivery = deliveries[0]
        entry_id, fields, delivery_count = delivery

        async def dead_letter(error: str) -> dict[str, Any]:
            await _dead_letter(
                self.backend, self.queue, self.group, self.dlq, delivery, error, worker_id=worker_id,
            )
            return {"status": "dead_lettered", "entry_id": entry_id, "error": error}

        if await self.mailbox.backend.hget("subtask:completed", entry_id) is not None:
            await self.backend.xack(self.queue, self.group, entry_id)
            return {"status": "completed", "entry_id": entry_id}
        try:
            if delivery_count > max_deliveries:
                raise ValueError("Subtask delivery limit exceeded")
            spec = DistributedSubTaskSpec.from_json(fields["spec"])
        except (KeyError, TypeError, ValueError) as exc:
            return await dead_letter(str(exc))

        lease = None
        try:
            if spec.sandbox_id and lease_manager is not None:
                lease = await lease_manager.acquire(
                    spec.sandbox_id, owner_id=worker_id, attach_descriptor=spec.sandbox_attach_descriptor,
                )
            envelope = await executor_fn(spec, lease.fencing_token if lease else None)
            if (
                envelope.root_session_id, envelope.sub_task_id, envelope.sub_session_id,
                envelope.session_generation,
            ) != (
                spec.root_session_id, spec.sub_task_id, spec.sub_session_id, spec.session_generation,
            ):
                raise ValueError("Completion envelope does not match its subtask")

            shared_lease_backend = lease is not None and lease_manager.backend is self.mailbox.backend
            if lease is not None and not shared_lease_backend:
                await lease_manager.assert_fencing_token_valid(lease.sandbox_id, lease.fencing_token)

            async def mark_completed(tx: AtomicTransaction) -> None:
                if shared_lease_backend:
                    await lease_manager._require_active(
                        tx, lease.sandbox_id, lease.owner_id, lease.fencing_token,
                    )
                await tx.hset("subtask:completed", entry_id, "1")

            await self.mailbox.publish_envelope(envelope, _before_publish=mark_completed)
        except SandboxLeaseBusyError as exc:
            return {"status": "lease_busy", "entry_id": entry_id, "error": str(exc)}
        except StaleFencingTokenError as exc:
            return {"status": "stale", "entry_id": entry_id, "error": str(exc)}
        except Exception as exc:
            if delivery_count >= max_deliveries:
                return await dead_letter(str(exc))
            return {"status": "failed", "entry_id": entry_id, "error": str(exc)}
        finally:
            if lease is not None:
                await lease_manager.release(
                    lease.sandbox_id, owner_id=lease.owner_id, fencing_token=lease.fencing_token,
                )

        await self.backend.xack(self.queue, self.group, entry_id)
        return {"status": "completed", "entry_id": entry_id, "envelope": envelope}


class DistributedAsyncRuntime:
    def __init__(self, backend: AsyncKeyValueStreamBackend, *, dispatch_to_worker: bool = False):
        from aworld.sandbox.lease import SandboxLeaseManager

        self.backend = backend
        self.dispatch_to_worker = dispatch_to_worker
        self.checkpoint_repo = DistributedCheckpointRepository(backend)
        self.steering_store = RedisSteeringStore(backend)
        self.output_bus = RedisStreamOutputBus(backend)
        self.mailbox = DistributedSessionMailbox(backend)
        self.worker = DistributedSubTaskWorker(backend, self.mailbox)
        self.lease_manager = SandboxLeaseManager(backend)


_runtime: DistributedAsyncRuntime | None = None


def configure_distributed_async_runtime(runtime: DistributedAsyncRuntime | None) -> None:
    global _runtime
    _runtime = runtime


def get_distributed_async_runtime() -> DistributedAsyncRuntime | None:
    return _runtime
