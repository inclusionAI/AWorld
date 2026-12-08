import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from threading import RLock
from typing import Any

from aworld.logs.util import logger

from .store import DurableSteeringStore, SteeringRecord, SteeringState, SteeringStrategy, _utcnow


@dataclass
class SteeringInput:
    sequence: int
    text: str
    created_at: str
    steer_id: str = field(default_factory=lambda: f"steer_{uuid.uuid4().hex[:16]}")
    scope_id: str = ""
    strategy: SteeringStrategy = "enqueue"
    state: SteeringState = "queued"
    run_id: str | None = None
    task_id: str | None = None
    task_epoch: int | None = None


@dataclass
class SteeringSessionState:
    active_task_id: str | None = None
    steerable: bool = False
    interrupt_requested: bool = False
    next_sequence: int = 1
    applied_inputs: list[SteeringInput] = field(default_factory=list)
    pending_inputs: list[SteeringInput] = field(default_factory=list)
    active_run_id: str | None = None
    active_task_epoch: int | None = None
    interrupt_callback: Callable[[], Any] | None = None
    hydrated_from_store: bool = False


class SteeringCoordinator:
    def __init__(
        self,
        *,
        store: DurableSteeringStore | None = None,
        workspace_path: str | Path | None = None,
    ) -> None:
        self._lock = RLock()
        self._sessions: dict[str, SteeringSessionState] = {}
        self._store = store
        self.bind_workspace(workspace_path)

    def bind_workspace(self, workspace_path: str | Path | None) -> None:
        with self._lock:
            if self._store is None and workspace_path is not None:
                self._store = DurableSteeringStore(workspace_path)

    def _ensure_session_state(self, session_id: str) -> SteeringSessionState:
        state = self._sessions.setdefault(session_id, SteeringSessionState())
        if self._store is None or state.hydrated_from_store:
            return state
        records = self._store.load_records(session_id)
        if records:
            state.next_sequence = max(state.next_sequence, records[-1].sequence + 1)
        known_ids = {record.steer_id for record in records}
        pending = [
            SteeringInput(
                sequence=record.sequence, text=record.text, created_at=record.created_at,
                steer_id=record.steer_id, scope_id=record.scope_id, strategy=record.strategy,
                state=record.state, run_id=record.run_id, task_id=record.task_id,
                task_epoch=record.task_epoch,
            )
            for record in records if record.state in ("queued", "committed")
        ]
        for item in state.pending_inputs:
            if item.steer_id not in known_ids:
                item.sequence = state.next_sequence
                self._transition(item, item.state)
                state.next_sequence += 1
                pending.append(item)
        state.pending_inputs = pending
        state.hydrated_from_store = True
        return state

    def _transition(self, item: SteeringInput, state: SteeringState) -> None:
        if self._store is not None:
            self._store.append_event(SteeringRecord(
                **{**vars(item), "state": state}, updated_at=_utcnow(),
            ))
        item.state = state

    def begin_task(
        self,
        session_id: str,
        task_id: str,
        *,
        steerable: bool = True,
        run_id: str | None = None,
        task_epoch: int | None = None,
        on_interrupt: Callable[[], Any] | None = None,
    ) -> None:
        with self._lock:
            state = self._ensure_session_state(session_id)
            if state.active_task_id is None:
                state.applied_inputs.clear()
            if (
                state.active_task_id != task_id
                or (run_id is not None and state.active_run_id != run_id)
                or (task_epoch is not None and state.active_task_epoch != task_epoch)
            ):
                state.interrupt_requested = False
            state.active_task_id = task_id
            state.steerable = steerable
            if run_id is not None:
                state.active_run_id = run_id
            if task_epoch is not None:
                state.active_task_epoch = task_epoch
            if on_interrupt is not None:
                state.interrupt_callback = on_interrupt

    def bind_active_task(self, session_id: str, task_id: str, task: Any) -> None:
        context = getattr(task, "context", None)
        self.begin_task(
            session_id, task_id,
            run_id=getattr(task, "run_id", None) or getattr(context, "run_id", None) or task_id,
            task_epoch=getattr(context, "task_epoch", None),
            on_interrupt=getattr(task, "request_pause", None),
        )

    def enqueue_text(
        self,
        session_id: str,
        text: str,
        *,
        strategy: SteeringStrategy = "enqueue",
        steer_id: str | None = None,
    ) -> SteeringInput:
        with self._lock:
            state = self._ensure_session_state(session_id)
            item = self._enqueue(state, session_id, text, strategy, steer_id)
            if strategy == "interrupt" and state.steerable and state.active_task_id:
                self._signal_interrupt(state)
            return item

    def _enqueue(
        self,
        state: SteeringSessionState,
        session_id: str,
        text: str,
        strategy: SteeringStrategy,
        steer_id: str | None = None,
    ) -> SteeringInput:
        normalized = str(text).strip()
        if not normalized:
            raise ValueError("steering text must not be empty")

        item = SteeringInput(
            sequence=state.next_sequence,
            text=normalized,
            created_at=_utcnow(),
            scope_id=session_id,
            strategy=strategy,
            run_id=state.active_run_id,
            task_id=state.active_task_id,
            task_epoch=state.active_task_epoch,
        )
        if steer_id is not None:
            item.steer_id = steer_id
        self._transition(item, "queued")
        state.next_sequence += 1
        state.pending_inputs.append(item)
        return item

    @staticmethod
    def _signal_interrupt(state: SteeringSessionState) -> None:
        if state.interrupt_requested:
            return
        state.interrupt_requested = True
        if callable(state.interrupt_callback):
            try:
                state.interrupt_callback()
            except Exception as exc:
                logger.warning(f"Steering interrupt callback failed: {exc}")

    def request_interrupt(
        self,
        session_id: str,
        *,
        target_task_id: str | None = None,
        target_run_id: str | None = None,
        target_task_epoch: int | None = None,
        text: str | None = None,
    ) -> bool:
        with self._lock:
            state = self._sessions.get(session_id)
            if state is None or not state.steerable or not state.active_task_id:
                return False
            if target_task_id is not None and state.active_task_id != target_task_id:
                return False
            if target_run_id is not None and state.active_run_id not in (None, target_run_id):
                return False
            if target_task_epoch is not None and state.active_task_epoch not in (None, target_task_epoch):
                return False
            if text is not None:
                self._enqueue(self._ensure_session_state(session_id), session_id, text, "interrupt")
            self._signal_interrupt(state)
            return True

    def end_task(self, session_id: str, *, clear_pending: bool = False) -> None:
        with self._lock:
            state = self._sessions.get(session_id)
            if state is None:
                return

            if clear_pending:
                self._drain(self._ensure_session_state(session_id), "cancelled")
                state.applied_inputs.clear()
            state.active_task_id = None
            state.active_run_id = None
            state.active_task_epoch = None
            state.interrupt_callback = None
            state.steerable = False
            state.interrupt_requested = False

    def snapshot(self, session_id: str) -> dict[str, object]:
        with self._lock:
            state = self._ensure_session_state(session_id)
            excerpt = state.pending_inputs[-1].text if state.pending_inputs else None
            return {
                "active": bool(state.steerable and state.active_task_id),
                "task_id": state.active_task_id,
                "pending_count": len(state.pending_inputs),
                "interrupt_requested": state.interrupt_requested,
                "last_steer_excerpt": excerpt,
            }

    def _drain(self, state: SteeringSessionState, transition: SteeringState) -> list[SteeringInput]:
        drained = list(state.pending_inputs)
        for item in drained:
            self._transition(item, transition)
        state.pending_inputs.clear()
        return drained

    def drain_for_checkpoint(self, session_id: str, *, mark_applied: bool = False) -> list[SteeringInput]:
        with self._lock:
            state = self._ensure_session_state(session_id)
            return self._drain(state, "applied" if mark_applied else "committed")

    def mark_applied(self, session_id: str, items: Sequence[SteeringInput]) -> None:
        with self._lock:
            for item in items:
                if item.scope_id == session_id and item.state != "applied":
                    self._transition(item, "applied")

    def retry_committed(self, session_id: str, items: Sequence[SteeringInput]) -> None:
        with self._lock:
            state = self._sessions[session_id]
            pending_ids = {item.steer_id for item in state.pending_inputs}
            state.pending_inputs.extend(
                item for item in items
                if item.state == "committed" and item.steer_id not in pending_ids
            )
            state.pending_inputs.sort(key=lambda item: item.sequence)

    def consume_terminal_fallback(self, session_id: str) -> tuple[str | None, list[SteeringInput], bool]:
        with self._lock:
            state = self._ensure_session_state(session_id)
            drained = self._drain(state, "applied")
            if drained:
                state.applied_inputs.extend(drained)
            applied = list(state.applied_inputs)
            interrupt_requested = state.interrupt_requested
            state.interrupt_requested = False

        if not drained and not interrupt_requested:
            return None, [], False

        lines = [
            "Continue the current task with this additional operator steering:",
            "",
        ]
        if interrupt_requested:
            lines.append(
                "Interrupt requested by operator. Pause at the next safe checkpoint before continuing."
            )
            if drained:
                lines.append("")

        for index, item in enumerate(applied, start=1):
            lines.append(f"{index}. {item.text}")

        return "\n".join(lines).strip(), applied, interrupt_requested

    def consume_terminal_fallback_prompt(self, session_id: str) -> str | None:
        prompt, _drained, _interrupt_requested = self.consume_terminal_fallback(session_id)
        return prompt
