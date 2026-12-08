"""Fenced ownership and provider-based re-attachment for remote sandboxes."""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Protocol

from aworld.core.distributed_async import (
    AsyncKeyValueStreamBackend,
    AtomicTransaction,
    InMemoryRedisStreamEmulator,
    StaleFencingTokenError,
    _decode,
    _encode,
)

if TYPE_CHECKING:
    from aworld.sandbox.base import BaseSandbox


@dataclass(frozen=True)
class SandboxLease:
    sandbox_id: str
    owner_id: str
    fencing_token: int
    acquired_at_epoch: float
    expires_at_epoch: float
    attach_descriptor: dict[str, Any] = field(default_factory=dict)


class SandboxLeaseBusyError(RuntimeError):
    """A live lease is already held by a different owner."""


_default_backend = InMemoryRedisStreamEmulator()


class SandboxLeaseManager:
    def __init__(
        self, backend: AsyncKeyValueStreamBackend | None = None, *,
        clock: Callable[[], float] = time.time, default_ttl_seconds: float = 120,
    ):
        self.backend = backend if backend is not None else _default_backend
        self.clock = clock
        self.default_ttl_seconds = default_ttl_seconds

    def _ttl(self, ttl_seconds: float | None) -> float:
        ttl = self.default_ttl_seconds if ttl_seconds is None else ttl_seconds
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("Sandbox lease TTL must be finite and positive")
        return ttl

    @staticmethod
    async def _current(tx: AtomicTransaction, sandbox_id: str) -> SandboxLease | None:
        data = await tx.get(f"sandbox:lease:{sandbox_id}")
        return SandboxLease(**_decode(data)) if data is not None else None

    @staticmethod
    async def _max_fencing(tx: AtomicTransaction, sandbox_id: str) -> int:
        return int(await tx.get(f"sandbox:fencing:{sandbox_id}") or 0)

    async def acquire(
        self, sandbox_id: str, *, owner_id: str, ttl_seconds: float | None = None,
        attach_descriptor: Mapping[str, Any] | None = None,
    ) -> SandboxLease:
        ttl = self._ttl(ttl_seconds)

        async def acquire(tx: AtomicTransaction) -> SandboxLease:
            existing = await self._current(tx, sandbox_id)
            now = self.clock()
            descriptor = dict(attach_descriptor) if attach_descriptor is not None else (
                existing.attach_descriptor if existing is not None else {}
            )
            if existing is not None and now < existing.expires_at_epoch:
                if existing.owner_id != owner_id:
                    raise SandboxLeaseBusyError(
                        f"Sandbox {sandbox_id} is leased by {existing.owner_id}"
                    )
                lease = replace(existing, expires_at_epoch=now + ttl, attach_descriptor=descriptor)
            else:
                token = await tx.incr(f"sandbox:fencing:{sandbox_id}")
                lease = SandboxLease(sandbox_id, owner_id, token, now, now + ttl, descriptor)
            await tx.set(f"sandbox:lease:{sandbox_id}", _encode(lease))
            return lease

        return await self.backend.eval_atomic(acquire)

    async def _require_active(
        self, tx: AtomicTransaction, sandbox_id: str, owner_id: str, fencing_token: int,
    ) -> SandboxLease:
        current = await self._current(tx, sandbox_id)
        highest = await self._max_fencing(tx, sandbox_id)
        if (
            current is None or current.owner_id != owner_id
            or current.fencing_token != fencing_token or fencing_token < highest
            or self.clock() >= current.expires_at_epoch
        ):
            raise StaleFencingTokenError(
                f"Sandbox {sandbox_id} has no active lease for {owner_id} with token {fencing_token}"
            )
        return current

    async def renew(
        self, sandbox_id: str, *, owner_id: str, fencing_token: int, ttl_seconds: float | None = None,
    ) -> SandboxLease:
        ttl = self._ttl(ttl_seconds)

        async def renew(tx: AtomicTransaction) -> SandboxLease:
            current = await self._require_active(tx, sandbox_id, owner_id, fencing_token)
            lease = replace(current, expires_at_epoch=self.clock() + ttl)
            await tx.set(f"sandbox:lease:{sandbox_id}", _encode(lease))
            return lease

        return await self.backend.eval_atomic(renew)

    async def release(self, sandbox_id: str, *, owner_id: str, fencing_token: int) -> bool:
        async def release(tx: AtomicTransaction) -> bool:
            current = await self._current(tx, sandbox_id)
            if (
                current is None or current.owner_id != owner_id or current.fencing_token != fencing_token
                or self.clock() >= current.expires_at_epoch
            ):
                return False
            await tx.delete(f"sandbox:lease:{sandbox_id}")
            return True

        return await self.backend.eval_atomic(release)

    async def assert_fencing_token_valid(self, sandbox_id: str, fencing_token: int) -> None:
        async def check(tx: AtomicTransaction) -> None:
            highest = await self._max_fencing(tx, sandbox_id)
            if fencing_token < highest:
                raise StaleFencingTokenError(
                    f"Stale fencing token {fencing_token} < {highest} for sandbox {sandbox_id}"
                )

        await self.backend.eval_atomic(check)


class AttachableSandboxProvider(Protocol):
    provider_name: str

    def attach(self, descriptor: Mapping[str, Any], **overrides: Any) -> BaseSandbox: ...


class SandboxAttachRegistry:
    def __init__(self):
        from aworld.sandbox.implementations.docker import DockerSandbox

        self._providers: dict[str, Callable[..., BaseSandbox]] = {
            "docker": DockerSandbox.from_attach_descriptor,
        }

    def register_provider(
        self, name: str, factory: Callable[..., BaseSandbox] | AttachableSandboxProvider,
    ) -> None:
        self._providers[name] = factory if callable(factory) else factory.attach

    def attach_sandbox(self, descriptor: Mapping[str, Any], **overrides: Any) -> BaseSandbox:
        provider = descriptor.get("provider")
        factory = self._providers.get(provider) if isinstance(provider, str) else None
        if factory is None:
            raise ValueError(f"Unsupported sandbox attach provider: {provider!r}")
        return factory(descriptor, **overrides)


_attach_registry: SandboxAttachRegistry | None = None


def attach_sandbox(descriptor: Mapping[str, Any], **overrides: Any) -> BaseSandbox:
    global _attach_registry
    if _attach_registry is None:
        _attach_registry = SandboxAttachRegistry()
    return _attach_registry.attach_sandbox(descriptor, **overrides)
