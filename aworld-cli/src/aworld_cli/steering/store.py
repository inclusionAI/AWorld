"""Workspace-scoped storage for steering state transitions."""

import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Literal

from aworld.core.context.session_resume import resolve_checkpoint_scope


SteeringStrategy = Literal["enqueue", "interrupt"]
SteeringState = Literal["queued", "committed", "applied", "cancelled"]


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass
class SteeringRecord:
    steer_id: str
    scope_id: str
    sequence: int
    text: str
    strategy: SteeringStrategy = "enqueue"
    state: SteeringState = "queued"
    run_id: str | None = None
    task_id: str | None = None
    task_epoch: int | None = None
    created_at: str = field(default_factory=_utcnow)
    updated_at: str = field(default_factory=_utcnow)


class DurableSteeringStore:
    def __init__(self, workspace_path: str | Path) -> None:
        self.workspace_path = Path(workspace_path).expanduser().resolve()
        self._lock = RLock()

    def _path(self, scope_id: str) -> Path:
        root, _, subtask = scope_id.partition("__sub__")
        scope = resolve_checkpoint_scope(root, subtask or None)
        return self.workspace_path / scope.relative_path / "steering.jsonl"

    def append_event(self, record: SteeringRecord) -> None:
        path = self._path(record.scope_id)
        line = json.dumps(asdict(record), ensure_ascii=False).encode("utf-8") + b"\n"
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a+b") as stream:
                if stream.tell():
                    stream.seek(-1, os.SEEK_END)
                    if stream.read(1) != b"\n":
                        stream.write(b"\n")
                stream.write(line)
                stream.flush()
                os.fsync(stream.fileno())

    def load_records(self, scope_id: str) -> list[SteeringRecord]:
        latest: dict[str, SteeringRecord] = {}
        with self._lock:
            try:
                stream = self._path(scope_id).open("rb")
            except FileNotFoundError:
                return []
            with stream:
                for line in stream:
                    try:
                        record = SteeringRecord(**json.loads(line))
                    except (ValueError, TypeError):
                        continue
                    if (
                        record.scope_id == scope_id
                        and isinstance(record.steer_id, str)
                        and type(record.sequence) is int
                        and isinstance(record.text, str)
                        and record.strategy in ("enqueue", "interrupt")
                        and record.state in ("queued", "committed", "applied", "cancelled")
                    ):
                        latest[record.steer_id] = record
        return sorted(latest.values(), key=lambda record: record.sequence)

    def load_unapplied(self, scope_id: str) -> list[SteeringRecord]:
        return [record for record in self.load_records(scope_id) if record.state in ("queued", "committed")]
