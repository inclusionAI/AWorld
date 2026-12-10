"""Sandbox implementation that attaches AWorld tools to a Floo sandbox.

Modeled on :class:`DockerSandbox`: AWorld keeps a host-side MCP bridge
(``aworld/sandbox/tool_servers/floo/src/server.py``) that exposes the
terminal and filesystem tools, and the bridge owns the remote sandbox
lifecycle through the ``floo-sandbox`` Python SDK
(https://pypi.org/project/floo-sandbox/). ``cleanup()`` only closes
AWorld's host-side MCP bridge; the bridge terminates its Floo sandbox
when it exits.
"""

from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional

from aworld.sandbox.config.templates import (
    build_stdio_server_config,
    get_server_env,
)
from aworld.sandbox.implementations.sandbox import Sandbox
from aworld.sandbox.models import SandboxEnvType, SandboxLocalResponse, SandboxStatus

# Environment variables shared with the host-side Floo MCP bridge.
ENV_FLOO_APP = "AWORLD_FLOO_APP"
ENV_FLOO_TIMEOUT = "AWORLD_FLOO_TIMEOUT"
ENV_FLOO_WORKDIR = "AWORLD_FLOO_WORKDIR"
ENV_FLOO_ALLOWED_DIRECTORIES = "AWORLD_FLOO_ALLOWED_DIRECTORIES"
# AWorld-facing name for the user's Floo API key. The floo-sandbox SDK
# reads FLOO_API_KEY, so the bridge receives both names with the same value.
ENV_FLOO_KEY = "FLOO_KEY"
ENV_FLOO_API_KEY = "FLOO_API_KEY"
ENV_FLOO_ORG_ID = "FLOO_ORG_ID"

DEFAULT_FLOO_APP = "aworld"
DEFAULT_FLOO_TIMEOUT_SECONDS = 300
DEFAULT_FLOO_WORKDIR = "/"


def get_floo_script_path() -> str:
    """Absolute path to the host-side Floo MCP bridge."""
    return str(
        Path(__file__).resolve().parent.parent
        / "tool_servers"
        / "floo"
        / "src"
        / "server.py"
    )


class FlooSandbox(Sandbox):
    """Attach an AWorld sandbox to a remote Floo sandbox.

    The Floo sandbox is created by the host-side MCP bridge on first use
    and terminated when the bridge process exits, so ``cleanup()`` never
    destroys work the caller still holds through the bridge.
    """

    def __init__(
        self,
        app_name: str = DEFAULT_FLOO_APP,
        *,
        api_key: Optional[str] = None,
        timeout_seconds: int = DEFAULT_FLOO_TIMEOUT_SECONDS,
        workdir: Optional[str] = None,
        allowed_directories: Optional[List[str]] = None,
        metadata: Optional[Dict[str, str]] = None,
        mcp_config: Optional[Any] = None,
        **kwargs: Any,
    ) -> None:
        resolved_key = (
            api_key
            or os.environ.get(ENV_FLOO_KEY)
            or os.environ.get(ENV_FLOO_API_KEY)
        )
        if not resolved_key:
            raise RuntimeError(
                "Floo API key not found: pass api_key or set the "
                f"{ENV_FLOO_KEY} environment variable"
            )
        if timeout_seconds < 1:
            raise ValueError("timeout_seconds must be positive")

        effective_workdir = workdir or DEFAULT_FLOO_WORKDIR
        self._validate_absolute_sandbox_path(effective_workdir, "workdir")
        effective_allowed = allowed_directories or [effective_workdir]
        for path in effective_allowed:
            self._validate_absolute_sandbox_path(path, "allowed directory")

        self.app_name = app_name
        self.sandbox_workdir = effective_workdir
        self.allowed_directories = list(effective_allowed)
        self.timeout_seconds = timeout_seconds

        bridge_env = get_server_env()
        bridge_env.update(
            {
                ENV_FLOO_APP: app_name,
                ENV_FLOO_TIMEOUT: str(timeout_seconds),
                ENV_FLOO_WORKDIR: effective_workdir,
                ENV_FLOO_ALLOWED_DIRECTORIES: json.dumps(effective_allowed),
                ENV_FLOO_KEY: resolved_key,
                ENV_FLOO_API_KEY: resolved_key,
            }
        )
        org_id = os.environ.get(ENV_FLOO_ORG_ID)
        if org_id:
            bridge_env[ENV_FLOO_ORG_ID] = org_id
        bridge_config = {
            "mcpServers": {
                "floo": {
                    **build_stdio_server_config(
                        # Use the interpreter that imported AWorld, as in
                        # DockerSandbox.
                        command=sys.executable,
                        args=[get_floo_script_path(), "--stdio"],
                        env=bridge_env,
                    ),
                    # Used only by AWorld's logical namespace resolver. Stdio
                    # transports do not send these values to the child process.
                    "headers": {"MCP_SERVERS": "terminal,filesystem"},
                }
            }
        }
        merged_config = self._merge_user_config(mcp_config, bridge_config)
        floo_metadata = dict(metadata or {})
        floo_metadata.update(
            {
                "floo_app": app_name,
                "floo_workdir": effective_workdir,
                "sandbox_lifecycle": "bridge",
                "floo_timeout_seconds": timeout_seconds,
            }
        )

        kwargs.pop("builtin_tools", None)
        kwargs.pop("mode", None)
        kwargs.pop("workspaces", None)
        super().__init__(
            metadata=floo_metadata,
            mcp_config=merged_config,
            mode="remote",
            builtin_tools=None,
            **kwargs,
        )
        self._env_type = SandboxEnvType.FLOO
        self._metadata.update(floo_metadata)
        self._metadata["env_type"] = SandboxEnvType.FLOO

    @staticmethod
    def _merge_user_config(user_config: Optional[Any], bridge_config: Dict[str, Any]) -> Dict[str, Any]:
        merged = copy.deepcopy(user_config) if user_config else {"mcpServers": {}}
        servers = merged.setdefault("mcpServers", {})
        if "floo" in servers:
            raise ValueError("mcp_config server name 'floo' is reserved by FlooSandbox")
        servers.update(copy.deepcopy(bridge_config["mcpServers"]))
        return merged

    @staticmethod
    def _validate_absolute_sandbox_path(path: str, label: str) -> None:
        if not path or not PurePosixPath(path).is_absolute():
            raise ValueError(f"{label} must be an absolute sandbox path: {path!r}")

    @classmethod
    def _create_sandbox(cls, **kwargs: Any) -> SandboxLocalResponse:
        return SandboxLocalResponse(
            sandbox_id=kwargs.get("sandbox_id"),
            status=SandboxStatus.RUNNING,
            mcp_config=kwargs.get("mcp_config"),
            env_type=SandboxEnvType.FLOO,
            skill_configs=kwargs.get("skill_configs"),
        )

    async def remove(self) -> bool:
        """Detach AWorld without terminating the bridge-owned Floo sandbox."""
        return True

    async def cleanup(self) -> None:
        await super().cleanup()
