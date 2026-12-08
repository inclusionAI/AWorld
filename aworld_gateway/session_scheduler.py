from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal

SessionSlotState = Literal["IDLE", "RUNNING_USER", "RUNNING_WAKEUP"]
SessionEventKind = Literal["USER_MESSAGE", "SUBTASK_WAKEUP"]

logger = logging.getLogger(__name__)


@dataclass
class _QueuedUserTurn:
    run: Callable[[], Awaitable[str]]
    result: asyncio.Future[str]
    task: asyncio.Future[str] | None = None


@dataclass
class _SessionSlot:
    state: SessionSlotState = "IDLE"
    pending_user_queue: deque[_QueuedUserTurn] = field(default_factory=deque)
    pending_wakeup_runner: Callable[[], Awaitable[None]] | None = None
    worker: asyncio.Task[None] | None = None


class SessionRunScheduler:
    """Own a session slot through each turn's checkpoint and resource cleanup."""

    def __init__(self) -> None:
        self._slots: dict[str, _SessionSlot] = {}
        self._lock = asyncio.Lock()

    def get_slot_state(self, session_id: str) -> SessionSlotState:
        slot = self._slots.get(session_id)
        return slot.state if slot else "IDLE"

    async def submit_user_message(
        self,
        session_id: str,
        *,
        run_turn: Callable[[], Awaitable[str]],
        on_steer_running_user: Callable[[], str],
    ) -> str:
        async with self._lock:
            slot = self._slots.setdefault(session_id, _SessionSlot())
            if slot.state == "RUNNING_USER":
                return on_steer_running_user()
            result = asyncio.get_running_loop().create_future()
            turn = _QueuedUserTurn(run_turn, result)
            if slot.state == "RUNNING_WAKEUP":
                slot.pending_user_queue.append(turn)
            else:
                slot.state = "RUNNING_USER"
                slot.worker = asyncio.create_task(self._drain(session_id, slot, user_turn=turn))
        try:
            return await result
        except asyncio.CancelledError:
            if turn.task is not None and not turn.task.done():
                turn.task.cancel()
                await asyncio.gather(turn.task, return_exceptions=True)
            raise

    async def submit_subtask_wakeup(
        self,
        session_id: str,
        *,
        run_wakeup: Callable[[], Awaitable[None]],
    ) -> bool:
        async with self._lock:
            slot = self._slots.setdefault(session_id, _SessionSlot())
            if slot.state != "IDLE":
                slot.pending_wakeup_runner = run_wakeup
                return False
            slot.state = "RUNNING_WAKEUP"
            result = asyncio.get_running_loop().create_future()
            slot.worker = asyncio.create_task(
                self._drain(session_id, slot, wakeup=run_wakeup, wakeup_result=result)
            )
        await result
        return True

    async def _drain(
        self,
        session_id: str,
        slot: _SessionSlot,
        *,
        user_turn: _QueuedUserTurn | None = None,
        wakeup: Callable[[], Awaitable[None]] | None = None,
        wakeup_result: asyncio.Future[None] | None = None,
    ) -> None:
        while True:
            if user_turn is not None and not user_turn.result.cancelled():
                user_turn.task = asyncio.ensure_future(user_turn.run())
                await self._run(user_turn.task, user_turn.result)
            elif wakeup is not None:
                await self._run(wakeup(), wakeup_result)

            async with self._lock:
                user_turn = None
                wakeup = None
                wakeup_result = None
                while slot.pending_user_queue:
                    candidate = slot.pending_user_queue.popleft()
                    if not candidate.result.cancelled():
                        user_turn = candidate
                        break
                if user_turn is not None:
                    slot.state = "RUNNING_USER"
                elif slot.pending_wakeup_runner is not None:
                    wakeup = slot.pending_wakeup_runner
                    slot.pending_wakeup_runner = None
                    slot.state = "RUNNING_WAKEUP"
                else:
                    del self._slots[session_id]
                    return

    @staticmethod
    async def _run(run: Awaitable, result: asyncio.Future | None) -> None:
        try:
            value = await run
        except asyncio.CancelledError:
            if result is not None:
                result.cancel()
        except Exception as exc:
            if result is not None and not result.done():
                result.set_exception(exc)
            else:
                logger.exception("Scheduled session turn failed")
        else:
            if result is not None and not result.done():
                result.set_result(value)
