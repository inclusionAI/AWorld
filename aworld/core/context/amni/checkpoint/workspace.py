import asyncio
import fcntl
import json
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from aworld.checkpoint import BaseCheckpointRepository, Checkpoint
from aworld.core.context.session_resume import (
    CheckpointScope,
    CheckpointVersionConflictError,
    atomic_write_json,
    encode_checkpoint_json,
    resolve_checkpoint_scope,
)
from aworld.output import Artifact, ArtifactType, WorkSpace

from ..worksapces import Workspaces

CHECKPOINT_LATEST = "checkpoint_latest"


class CheckpointArtifact(Artifact):
    def __init__(self, content: dict[str, Any], **kwargs):
        kwargs.pop("artifact_type", None)
        super().__init__(artifact_type=ArtifactType.JSON, content=content, **kwargs)


@contextmanager
def _locked_scope(directory: Path, *, exclusive: bool):
    with (directory / ".checkpoint.lock").open("a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


class WorkspaceCheckpointRepository(BaseCheckpointRepository):
    def __init__(
        self, workspaces: Workspaces | None = None, *, storage_root: Path | str | None = None
    ):
        self._workspaces = workspaces if workspaces is not None else Workspaces(storage_root)

    def _directory(
        self, session_id: str, workspace: WorkSpace | None, scope: CheckpointScope | None
    ) -> Path:
        storage_path = workspace.repository.super_path() if workspace and workspace.repository else None
        if isinstance(storage_path, (str, Path)):
            directory = Path(storage_path)
            if scope is not None and len(scope.relative_path.parts) == 5:
                child_path = scope.relative_path.parts[-2:]
                if directory.parts[-2:] != child_path:
                    if directory.parent.name == "subtasks":
                        directory = directory.parent.parent
                    directory = directory.joinpath(*child_path)
            return directory
        if scope is not None:
            return self._workspaces.scope_path(scope)
        directory = self._workspaces.scope_path(resolve_checkpoint_scope(session_id))
        if self._head_path(directory).exists() or self._legacy_head_path(directory).exists():
            return directory
        root, separator, child = session_id.rpartition("__sub__")
        if separator:
            return self._workspaces.scope_path(resolve_checkpoint_scope(root, child))
        return directory

    @staticmethod
    def _head_path(directory: Path) -> Path:
        return directory / f"{CHECKPOINT_LATEST}.json"

    @staticmethod
    def _legacy_head_path(directory: Path) -> Path:
        return directory / "artifact" / CHECKPOINT_LATEST / "index.json"

    @staticmethod
    def _read_checkpoint(path: Path, *, legacy: bool = False) -> Checkpoint | None:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        if legacy and isinstance(payload, dict):
            payload = payload.get("content")
        checkpoint = Checkpoint.model_validate(payload)
        if checkpoint.version < 1:
            raise ValueError(f"Invalid checkpoint version in {path}")
        return checkpoint

    def _read_head(self, directory: Path) -> Checkpoint | None:
        return self._read_checkpoint(self._head_path(directory)) or self._read_checkpoint(
            self._legacy_head_path(directory), legacy=True
        )

    @staticmethod
    def _version_paths(directory: Path) -> list[tuple[int, Path]]:
        versions = (
            (path.stem.removeprefix("checkpoint_"), path)
            for path in directory.glob("checkpoint_*.json")
        )
        return sorted((int(value), path) for value, path in versions if value.isascii() and value.isdigit())

    def get(self, checkpoint_id: str) -> Checkpoint | None:
        return next(iter(self.list({"id": checkpoint_id})), None)

    def list(self, params: dict[str, Any]) -> list[Checkpoint]:
        scope_id = params.get("checkpoint_scope_id")
        if scope_id is not None:
            directories = [self._directory(scope_id, None, None)]
        else:
            root = self._workspaces.storage_root
            directories = [
                *root.glob("*/checkpoint_latest.json"),
                *root.glob("*/subtasks/*/checkpoint_latest.json"),
            ]
            directories = [path.parent for path in directories]
            directories.extend(
                path.parents[2] for path in root.glob("*/artifact/checkpoint_latest/index.json")
            )

        checkpoints = []
        for directory in sorted(set(directories)):
            if not directory.is_dir():
                continue
            with _locked_scope(directory, exclusive=False):
                head = self._read_head(directory)
                if head is None:
                    continue
                versions = [head]
                for version, path in self._version_paths(directory):
                    if version < head.version:
                        checkpoint = self._read_checkpoint(path)
                        if checkpoint is not None:
                            versions.append(checkpoint)
                checkpoints.extend(
                    checkpoint for checkpoint in versions
                    if all(
                        getattr(checkpoint, key, getattr(checkpoint.metadata, key, None)) == value
                        for key, value in params.items()
                    )
                )
        return checkpoints

    def put(
        self,
        checkpoint: Checkpoint,
        *,
        workspace: WorkSpace | None = None,
        scope: CheckpointScope | None = None,
        auto_version: bool = False,
        expected_version: int | None = None,
        retention: int = 3,
    ) -> None:
        scope_id = getattr(checkpoint.metadata, "checkpoint_scope_id", None)
        session_id = checkpoint.metadata.session_id
        if scope is None and scope_id is None:
            scope = resolve_checkpoint_scope(session_id)
        directory = self._directory(scope_id or session_id, workspace, scope)
        directory.mkdir(parents=True, exist_ok=True)
        with _locked_scope(directory, exclusive=True):
            versions = self._version_paths(directory)
            try:
                head = self._read_head(directory)
                head_version = head.version if head else 0
            except ValueError:
                # Preserve immutable versions when recovering from a damaged head.
                head_version = versions[-1][0] if versions else 0
            if expected_version is not None and head_version != expected_version:
                raise CheckpointVersionConflictError(
                    f"Expected checkpoint head {expected_version}, found {head_version}"
                )
            version = head_version + 1 if auto_version else checkpoint.version
            if version <= head_version:
                raise CheckpointVersionConflictError(
                    f"Checkpoint version {version} must be greater than head {head_version}"
                )

            metadata = checkpoint.metadata.model_copy(update={
                "artifact_id": CHECKPOINT_LATEST,
                "checkpoint_scope_id": scope.scope_id if scope else scope_id or session_id,
            })
            committed = checkpoint.model_copy(update={"version": version, "metadata": metadata})
            payload = json.loads(encode_checkpoint_json(committed))
            # A failed head replacement can leave a version beyond the last commit.
            for candidate, path in versions:
                if candidate > head_version:
                    path.unlink(missing_ok=True)

            version_path = directory / f"checkpoint_{version}.json"
            atomic_write_json(version_path, payload)
            atomic_write_json(self._head_path(directory), payload)
            checkpoint.version = version
            checkpoint.metadata = metadata

            previous = [path for candidate, path in versions if candidate <= head_version]
            keep_previous = max(1, retention) - 1
            for path in previous[:max(0, len(previous) - keep_previous)]:
                path.unlink(missing_ok=True)

    async def aput(self, checkpoint: Checkpoint, **kwargs) -> None:
        await asyncio.to_thread(self.put, checkpoint, **kwargs)

    def get_by_session(
        self, session_id: str, *, workspace: WorkSpace | None = None,
        scope: CheckpointScope | None = None,
    ) -> Checkpoint | None:
        directory = self._directory(session_id, workspace, scope)
        if not directory.is_dir():
            return None
        with _locked_scope(directory, exclusive=False):
            return self._read_head(directory)

    async def aget_by_session(self, session_id: str, **kwargs) -> Checkpoint | None:
        return await asyncio.to_thread(self.get_by_session, session_id, **kwargs)

    def delete_by_session(
        self, session_id: str, *, workspace: WorkSpace | None = None,
        scope: CheckpointScope | None = None,
    ) -> None:
        directory = self._directory(session_id, workspace, scope)
        if not directory.is_dir():
            return
        with _locked_scope(directory, exclusive=True):
            for _, path in self._version_paths(directory):
                path.unlink(missing_ok=True)
            self._legacy_head_path(directory).unlink(missing_ok=True)
            self._head_path(directory).unlink(missing_ok=True)

    async def adelete_by_session(self, session_id: str, **kwargs) -> None:
        await asyncio.to_thread(self.delete_by_session, session_id, **kwargs)

    async def get_session_workspace(
        self, session_id: str, *, scope: CheckpointScope | None = None
    ) -> WorkSpace:
        if scope is None:
            directory = self._directory(session_id, None, None)
            relative = directory.relative_to(self._workspaces.storage_root)
            scope = CheckpointScope(session_id, Path(".aworld", "workspaces") / relative)
        return await self._workspaces.get_session_workspace(session_id, scope=scope)
