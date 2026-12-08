from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

from aworld.core.context.session_resume import atomic_write_json

from .errors import AWORLD_ACP_INVALID_CWD
from .session_runtime import normalize_requested_mcp_servers


@dataclass(slots=True)
class AcpSessionRecord:
    acp_session_id: str
    aworld_session_id: str
    cwd: str
    requested_mcp_servers: Any = field(default_factory=list)


class AcpSessionStore:
    def __init__(self, storage_root: Path | None = None) -> None:
        self._records: dict[str, AcpSessionRecord] = {}
        self._storage_root = storage_root

    def create_session(
        self,
        cwd: str,
        requested_mcp_servers: Any,
    ) -> AcpSessionRecord:
        resolved_cwd = Path(cwd).expanduser().resolve()
        if not resolved_cwd.exists() or not resolved_cwd.is_dir():
            raise ValueError(AWORLD_ACP_INVALID_CWD)
        normalize_requested_mcp_servers(requested_mcp_servers)

        record = AcpSessionRecord(
            acp_session_id=f"acp_{uuid4().hex}",
            aworld_session_id=f"aworld_{uuid4().hex}",
            cwd=str(resolved_cwd),
            requested_mcp_servers=requested_mcp_servers,
        )
        if self._storage_root is not None:
            atomic_write_json(self._storage_root / f"{record.acp_session_id}.json", asdict(record))
        self._records[record.acp_session_id] = record
        return record

    def get(self, acp_session_id: str) -> AcpSessionRecord | None:
        record = self._records.get(acp_session_id)
        if record is not None or self._storage_root is None:
            return record
        if not re.fullmatch(r"acp_[0-9a-f]{32}", acp_session_id):
            return None
        path = self._storage_root / f"{acp_session_id}.json"
        try:
            record = AcpSessionRecord(**json.loads(path.read_text(encoding="utf-8")))
        except (OSError, TypeError, ValueError):
            return None
        if record.acp_session_id != acp_session_id:
            return None
        self._records[acp_session_id] = record
        return record
