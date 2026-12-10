"""Host-side MCP bridge for a remote Floo sandbox.

Modeled on the Docker bridge (``tool_servers/docker/src/server.py``): this
process exposes AWorld's terminal and filesystem tools over MCP stdio and
forwards them to one Floo sandbox through the ``floo-sandbox`` Python SDK
(https://pypi.org/project/floo-sandbox/).

Configuration comes from the environment, set by ``FlooSandbox``:

- ``FLOO_KEY`` (or ``FLOO_API_KEY``): the user's Floo API key. The SDK
  reads ``FLOO_API_KEY``, so both names are honored here.
- ``FLOO_ORG_ID``: optional org id for person keys, forwarded to the SDK.
- ``AWORLD_FLOO_APP``: Floo app name the sandbox is created under.
- ``AWORLD_FLOO_TIMEOUT``: sandbox timeout in seconds.
- ``AWORLD_FLOO_WORKDIR``: default working directory inside the sandbox.
- ``AWORLD_FLOO_ALLOWED_DIRECTORIES``: JSON list of absolute sandbox
  paths the filesystem tools may touch.

The Floo sandbox is created lazily on the first tool call and terminated
when this bridge process exits.
"""

from __future__ import annotations

import asyncio
import atexit
import base64
import fnmatch
import json
import os
import posixpath
import sys
import threading
from pathlib import PurePosixPath
from typing import Any, Optional

from mcp.server import FastMCP
from mcp.types import TextContent
from pydantic import Field


def _required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} is required by the Floo MCP bridge")
    return value


class FlooBridge:
    """Owns one Floo sandbox and serves AWorld tools against it."""

    def __init__(self) -> None:
        api_key = (
            os.environ.get("FLOO_KEY")
            or os.environ.get("FLOO_API_KEY")
            or ""
        ).strip()
        if not api_key:
            raise RuntimeError(
                "Floo API key not found: set FLOO_KEY or FLOO_API_KEY"
            )
        # The floo-sandbox SDK reads FLOO_API_KEY from the environment.
        os.environ["FLOO_API_KEY"] = api_key
        self.app_name = os.environ.get("AWORLD_FLOO_APP", "aworld")
        self.timeout_seconds = int(os.environ.get("AWORLD_FLOO_TIMEOUT", "300"))
        self.workdir = os.environ.get("AWORLD_FLOO_WORKDIR", "/")
        raw_allowed = os.environ.get("AWORLD_FLOO_ALLOWED_DIRECTORIES", "")
        self.allowed_directories = (
            [str(p) for p in json.loads(raw_allowed)] if raw_allowed else [self.workdir]
        )
        self._sandbox: Any = None
        self._lock = threading.Lock()

    def sandbox(self) -> Any:
        """Create the Floo sandbox on first use and return it."""
        with self._lock:
            if self._sandbox is None:
                import floo_sandbox

                app = floo_sandbox.App.lookup(
                    self.app_name, create_if_missing=True
                )
                self._sandbox = floo_sandbox.Sandbox.create(
                    app=app, timeout=self.timeout_seconds
                )
                atexit.register(self._terminate)
            return self._sandbox

    def _terminate(self) -> None:
        if self._sandbox is not None:
            try:
                self._sandbox.terminate()
            except Exception:
                pass
            self._sandbox = None

    def validate_path(self, path: str) -> str:
        candidate = posixpath.normpath(path)
        if not PurePosixPath(candidate).is_absolute():
            raise ValueError(f"path must be absolute: {path!r}")
        if any(
            candidate == allowed or candidate.startswith(allowed.rstrip("/") + "/")
            for allowed in self.allowed_directories
        ):
            return candidate
        raise ValueError(f"path is outside the allowed directories: {path!r}")

    def execute_sync(
        self,
        argv: list[str],
        *,
        timeout: Optional[int] = None,
        workdir: Optional[str] = None,
        env: Optional[dict[str, str]] = None,
    ) -> tuple[int, str, str]:
        process = self.sandbox().exec(
            *argv,
            timeout=timeout,
            workdir=workdir or self.workdir,
            env=env,
        )
        stdout = process.stdout.read()
        stderr = process.stderr.read()
        returncode = process.wait()
        return returncode, stdout or "", stderr or ""


bridge = FlooBridge()

mcp = FastMCP(
    "aworld-floo-bridge",
    instructions="Terminal and filesystem tools scoped to one Floo sandbox.",
)


def _text(payload: Any) -> TextContent:
    if not isinstance(payload, str):
        payload = json.dumps(payload, ensure_ascii=False)
    return TextContent(type="text", text=payload)


@mcp.tool(description="Run a shell command (or Python code) in the Floo sandbox.")
async def run_code(
    ctx: Any,
    code: str = Field(description="Shell command or Python source to run"),
    timeout: Optional[float] = Field(default=None, description="Timeout in seconds"),
    cwd: Optional[str] = Field(default=None, description="Working directory"),
    env: Optional[dict[str, Any]] = Field(default=None, description="Extra env vars"),
    language: str = Field(default="shell", description="'shell' or 'python'"),
    env_content: Optional[dict[str, Any]] = Field(default=None),
) -> TextContent:
    del ctx, env_content
    workdir = bridge.validate_path(cwd) if cwd else bridge.workdir
    argv = (
        ["python3", "-c", code]
        if language == "python"
        else ["/bin/sh", "-c", code]
    )
    returncode, stdout, stderr = await asyncio.to_thread(
        bridge.execute_sync,
        argv,
        timeout=int(timeout) if timeout else None,
        workdir=workdir,
        env={str(k): str(v) for k, v in (env or {}).items()} or None,
    )
    return _text(
        {
            "success": returncode == 0,
            "return_code": returncode,
            "stdout": stdout,
            "stderr": stderr,
        }
    )


@mcp.tool(description="Read a text file from the Floo sandbox.")
async def read_file(
    ctx: Any,
    path: str = Field(description="Absolute sandbox path"),
    env_content: Optional[dict[str, Any]] = Field(default=None),
) -> TextContent:
    del ctx, env_content
    valid_path = bridge.validate_path(path)
    content = await asyncio.to_thread(
        bridge.sandbox().filesystem.read_text, valid_path
    )
    return _text(content)


@mcp.tool(description="Create or overwrite a text file in the Floo sandbox.")
async def write_file(
    ctx: Any,
    path: str = Field(description="Absolute sandbox path"),
    content: str = Field(description="File content"),
) -> TextContent:
    del ctx
    valid_path = bridge.validate_path(path)
    await asyncio.to_thread(
        bridge.sandbox().filesystem.write_text, content, valid_path
    )
    return _text(f"Successfully wrote {path}")


@mcp.tool(description="Create or overwrite a file from base64-encoded bytes.")
async def write_file_base64(
    ctx: Any,
    path: str = Field(description="Absolute sandbox path"),
    content_base64: str = Field(description="Base64-encoded file content"),
) -> TextContent:
    del ctx
    valid_path = bridge.validate_path(path)
    data = base64.b64decode(content_base64)
    await asyncio.to_thread(
        bridge.sandbox().filesystem.write_bytes, data, valid_path
    )
    return _text(f"Successfully wrote {path}")


@mcp.tool(description="Edit an inclusive 1-based line range in a sandbox file.")
async def edit_file(
    ctx: Any,
    path: str = Field(description="Absolute sandbox path"),
    start_line: int = Field(description="First line to replace (1-based)"),
    end_line: int = Field(description="Last line to replace (1-based)"),
    new_content: str = Field(description="Replacement content"),
) -> TextContent:
    del ctx
    valid_path = bridge.validate_path(path)
    sandbox = bridge.sandbox()
    original = await asyncio.to_thread(sandbox.filesystem.read_text, valid_path)
    lines = original.splitlines(keepends=True)
    replacement = new_content if new_content.endswith("\n") or not new_content else new_content + "\n"
    updated = "".join(lines[: start_line - 1]) + replacement + "".join(lines[end_line:])
    await asyncio.to_thread(sandbox.filesystem.write_text, updated, valid_path)
    return _text(f"Successfully edited {path}")


@mcp.tool(description="Copy a file between two allowed paths inside the sandbox.")
async def upload_file(
    ctx: Any,
    source_path: str = Field(description="Absolute source path inside the sandbox"),
    target_path: str = Field(description="Absolute target path inside the sandbox"),
) -> TextContent:
    del ctx
    valid_source = bridge.validate_path(source_path)
    valid_target = bridge.validate_path(target_path)
    returncode, _, stderr = await asyncio.to_thread(
        bridge.execute_sync, ["cp", valid_source, valid_target]
    )
    if returncode != 0:
        raise RuntimeError(stderr)
    return _text(f"Successfully copied {source_path} to {target_path}")


@mcp.tool(description="Download a sandbox file as base64.")
async def download_file(
    ctx: Any,
    path: str = Field(description="Absolute sandbox path"),
    env_content: Optional[dict[str, Any]] = Field(default=None),
) -> TextContent:
    del ctx, env_content
    valid_path = bridge.validate_path(path)
    data = await asyncio.to_thread(bridge.sandbox().filesystem.read_bytes, valid_path)
    return _text(
        {"type": "base64", "content": base64.b64encode(data).decode("ascii")}
    )


@mcp.tool(description="Create a directory recursively in the Floo sandbox.")
async def create_directory(
    ctx: Any,
    path: str = Field(description="Absolute sandbox path"),
) -> TextContent:
    del ctx
    valid_path = bridge.validate_path(path)
    await asyncio.to_thread(bridge.sandbox().filesystem.make_directory, valid_path)
    return _text(f"Successfully created directory {path}")


@mcp.tool(description="List direct children of a directory in the Floo sandbox.")
async def list_directory(
    ctx: Any,
    path: str = Field(description="Absolute sandbox path"),
) -> TextContent:
    del ctx
    valid_path = bridge.validate_path(path)
    entries = await asyncio.to_thread(
        bridge.sandbox().filesystem.list_files, valid_path
    )
    return _text([str(getattr(entry, "path", entry)) for entry in entries])


@mcp.tool(description="Move or rename a path inside the Floo sandbox.")
async def move_file(
    ctx: Any,
    source: str = Field(description="Absolute source path"),
    destination: str = Field(description="Absolute destination path"),
) -> TextContent:
    del ctx
    valid_source = bridge.validate_path(source)
    valid_target = bridge.validate_path(destination)
    returncode, _, stderr = await asyncio.to_thread(
        bridge.execute_sync, ["mv", valid_source, valid_target]
    )
    if returncode != 0:
        raise RuntimeError(stderr)
    return _text(f"Successfully moved {source} to {destination}")


@mcp.tool(description="List sandbox directories allowed for filesystem tools.")
async def list_allowed_directories(ctx: Any) -> TextContent:
    del ctx
    return _text("Allowed directories:\n" + "\n".join(bridge.allowed_directories))


@mcp.tool(description="Search file contents recursively with an extended regex.")
async def search_content(
    ctx: Any,
    path: str = Field(description="Absolute file or directory path"),
    pattern: str = Field(description="Extended regular expression"),
    max_matches: Optional[int] = Field(default=None),
) -> TextContent:
    del ctx
    valid_path = bridge.validate_path(path)
    returncode, stdout, stderr = await asyncio.to_thread(
        bridge.execute_sync,
        ["grep", "-RInE", pattern, valid_path],
        timeout=30,
    )
    if returncode not in (0, 1):
        raise RuntimeError(stderr)
    lines = stdout.splitlines()
    if max_matches is not None:
        lines = lines[:max_matches]
    return _text("\n".join(lines) if lines else "No matches found")


@mcp.tool(description="Search recursively for sandbox files matching a glob.")
async def search_files(
    ctx: Any,
    path: str = Field(description="Absolute directory path"),
    pattern: str = Field(description="Glob pattern"),
    excludePatterns: list[str] = Field(default_factory=list),
) -> TextContent:
    del ctx
    valid_path = bridge.validate_path(path)
    returncode, stdout, stderr = await asyncio.to_thread(
        bridge.execute_sync, ["find", valid_path, "-type", "f"], timeout=30
    )
    if returncode != 0:
        raise RuntimeError(stderr)
    matches = []
    for candidate in stdout.splitlines():
        relative = posixpath.relpath(candidate, valid_path)
        if not (
            fnmatch.fnmatch(relative, pattern)
            or fnmatch.fnmatch(posixpath.basename(candidate), pattern)
        ):
            continue
        if any(fnmatch.fnmatch(relative, excluded) for excluded in excludePatterns):
            continue
        matches.append(candidate)
    return _text("\n".join(matches) if matches else "No matches found")


if __name__ == "__main__":
    use_stdio = "--stdio" in sys.argv
    mcp.run(transport="stdio" if use_stdio else "streamable-http")
