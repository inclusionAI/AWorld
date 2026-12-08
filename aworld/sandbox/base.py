import abc
import asyncio
from copy import deepcopy
import json
import logging
import os
import threading
import uuid
from datetime import datetime
from typing import Dict, List, Any, Optional, TYPE_CHECKING

from aworld.logs.util import logger
from aworld.sandbox.api.setup import SandboxSetup
from aworld.sandbox.models import SandboxStatus, SandboxEnvType, SandboxInfo
from aworld.sandbox.run.mcp_servers import McpServers
from aworld.sandbox.runtime import SandboxManager
from aworld.core.tool_action_journal import (
    append_tool_action_event,
    tool_action_batch_id,
    tool_action_request_fingerprint,
)
from aworld.core.common import ActionResult
from aworld.sandbox.tool_observation import (
    SandboxToolObservationRuntime,
    canonical_tool_identity,
    classify_tool_effect,
)
from aworld.sandbox.declared_write import (
    ControllerWriteBarrierTimeout,
    controller_public_write_barrier,
)

if TYPE_CHECKING:
    from aworld.sandbox.lease import SandboxLease, SandboxLeaseManager


class BaseSandbox(SandboxSetup):
    """
    Abstract base class for sandbox implementations.
    Defines minimal attributes and interface; concrete behavior is in Sandbox (implementations/sandbox.py).
    """

    default_sandbox_timeout = 3000

    @property
    def sandbox_id(self) -> str:
        """Unique identifier of the sandbox."""
        return self._sandbox_id

    @property
    def status(self) -> SandboxStatus:
        """Current status of the sandbox."""
        return self._status

    @property
    def timeout(self) -> int:
        """Timeout value for sandbox operations."""
        return self._timeout

    @property
    def metadata(self) -> Dict[str, Any]:
        """Sandbox metadata."""
        return self._metadata

    @property
    def env_type(self) -> SandboxEnvType:
        """Environment type of the sandbox."""
        return self._env_type

    @property
    @abc.abstractmethod
    def mcpservers(self) -> McpServers:
        """MCP servers instance. Implemented by Sandbox."""
        pass

    def __init__(
        self,
        sandbox_id: Optional[str] = None,
        env_type: Optional[int] = None,
        metadata: Optional[Dict[str, str]] = None,
        timeout: Optional[int] = None,
    ):
        """
        Initialize minimal sandbox state. Only base attributes are set here.
        Subclasses (e.g. Sandbox) set MCP/workspace/agents etc. in their own __init__.
        """
        self._sandbox_id = sandbox_id or str(uuid.uuid4())
        self._status = SandboxStatus.INIT
        self._timeout = timeout or self.default_sandbox_timeout
        self._metadata = metadata or {}
        self._env_type = env_type or SandboxEnvType.LOCAL
        self._task_ref_lock = threading.RLock()
        self._active_task_refs: set[str] = set()
        self._detach_on_cleanup = False
        self._locally_detached = False
        self._active_lease: Optional["SandboxLease"] = None
        self._lease_manager: Optional["SandboxLeaseManager"] = None
        # Tool execution state belongs to the Sandbox control plane, not to an
        # individual terminal/filesystem provider or transport implementation.
        self._tool_observation_runtime = SandboxToolObservationRuntime()
        # create = Sandbox object constructed; bound (in manager) = first time this sandbox_id gets a worker/loop
        logger.info(
            f"[sandbox create] sandbox_id={self._sandbox_id} pid={os.getpid()} tid={threading.get_ident()} at={datetime.now().isoformat(timespec='milliseconds')}"
        )
        if self._sandbox_id:
            SandboxManager.get_instance().register_sandbox(self._sandbox_id, self)

    @abc.abstractmethod
    def get_info(self) -> SandboxInfo:
        """Returns information about the sandbox."""
        pass

    @abc.abstractmethod
    async def remove(self) -> bool:
        """Remove the sandbox and clean up all resources."""
        pass

    @abc.abstractmethod
    def get_skill_list(self) -> Optional[Any]:
        """Get the skill configurations."""
        pass

    def acquire_task_ref(self, task_id: str) -> None:
        with self._task_ref_lock:
            self._active_task_refs.add(task_id)
            task_list = self._metadata.get("task_list")
            if task_list is None:
                task_list = self._metadata["task_list"] = []
            if task_id not in task_list:
                task_list.append(task_id)

    def release_task_ref(self, task_id: str) -> int:
        with self._task_ref_lock:
            self._active_task_refs.discard(task_id)
            task_list = self._metadata.get("task_list") or []
            if task_id in task_list:
                task_list.remove(task_id)
            return max(len(self._active_task_refs), len(task_list))

    def has_active_task_refs(self) -> bool:
        with self._task_ref_lock:
            return bool(self._active_task_refs or self._metadata.get("task_list"))

    def bind_lease(
        self, lease: "SandboxLease", *, lease_manager: Optional["SandboxLeaseManager"] = None,
        detach_on_cleanup: bool = True,
    ) -> None:
        if lease.sandbox_id != self.sandbox_id:
            raise ValueError(f"Lease for {lease.sandbox_id} cannot bind to sandbox {self.sandbox_id}")
        self._active_lease = lease
        self._lease_manager = lease_manager
        self._detach_on_cleanup = detach_on_cleanup

    def supports_remote_attach(self) -> bool:
        return False

    def get_attach_descriptor(self) -> dict[str, Any]:
        raise NotImplementedError(f"{type(self).__name__} does not provide an attach descriptor")

    async def detach(self) -> bool:
        """Close this sandbox's local MCP bridge and registration."""
        if self._locally_detached:
            return True
        manager = SandboxManager.get_instance()
        try:
            mcpservers = getattr(self, "_mcpservers", None)
            if mcpservers:
                await mcpservers.cleanup()
        except Exception as exc:
            logger.warning(f"Failed to cleanup MCP servers for sandbox {self.sandbox_id}: {exc}")
            return False
        finally:
            if any(sandbox is self for sandbox in manager.get_sandbox_instances()):
                manager.unregister_sandbox(self.sandbox_id)
        self._locally_detached = True
        return True

    async def destroy(self) -> bool:
        """Detach the local bridge and remove provider-owned resources."""
        detached = await self.detach()
        try:
            removed = await self.remove()
        except Exception as exc:
            logger.warning(f"Failed to remove sandbox {self.sandbox_id}: {exc}")
            return False
        return detached and removed is not False

    async def cleanup(self) -> None:
        """Clean up the resources owned by this sandbox instance."""
        if not getattr(self, "_detach_on_cleanup", False):
            await self.destroy()
            return
        lease = self._active_lease
        manager = self._lease_manager
        if await self.detach() and lease is not None and manager is not None:
            await manager.release(
                lease.sandbox_id, owner_id=lease.owner_id, fencing_token=lease.fencing_token,
            )
            if self._active_lease is lease:
                self._active_lease = None

    async def __aenter__(self):
        """Async context manager entry. Returns self for use in `async with sandbox:`."""
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        """
        Async context manager exit. Ensures cleanup runs when leaving the `async with` block.
        Caller does not need to manually call await sandbox.cleanup() when using async with.
        """
        try:
            await self.cleanup()
        except Exception as e:
            logger.warning(f"Sandbox cleanup during async with exit failed: {e}")
        return False

    async def list_tools(
        self,
        context: Any = None,
        *,
        server_names: List[str] | None = None,
        black_tool_actions: Dict[str, List[str]] | None = None,
    ) -> List[Dict[str, Any]]:
        """Return one Sandbox-owned capability catalog.

        ``server_names`` is a compatibility spelling for an Agent capability
        allowlist. Transport discovery remains private to the Sandbox.
        """
        if hasattr(self, "mcpservers") and self.mcpservers is not None:
            tools = await self.mcpservers.list_tools(context=context)
            if server_names is not None:
                from aworld.mcp_client.utils import filter_mcp_tools_by_servers

                tools = filter_mcp_tools_by_servers(
                    tools,
                    allowed_servers=server_names,
                )
            if black_tool_actions:
                filtered = []
                for tool in tools:
                    identity = tool.get("function", {}).get("name", "")
                    if "__" in identity:
                        server, action = identity.split("__", 1)
                        if action in black_tool_actions.get(server, ()):
                            continue
                    filtered.append(tool)
                tools = filtered
            return tools
        return []

    def _sandbox_tool_observations(self) -> SandboxToolObservationRuntime:
        runtime = getattr(self, "_tool_observation_runtime", None)
        if not isinstance(runtime, SandboxToolObservationRuntime):
            runtime = SandboxToolObservationRuntime()
            self._tool_observation_runtime = runtime
        return runtime

    async def call_tool(
        self,
        action_list: List[Dict[str, Any]] = None,
        task_id: str = None,
        session_id: str = None,
        context: Any = None,
        event_message: Any = None,
        allowed_servers: List[str] | None = None,
        black_tool_actions: Dict[str, List[str]] | None = None,
    ) -> List[Any]:
        """Call a tool on MCP servers. Delegates to mcpservers.call_tool()."""
        actions = action_list or []
        batch_id = tool_action_batch_id(actions)

        def journal(event_type: str, status: str, results=None, metadata=None) -> None:
            if context is None:
                return
            try:
                append_tool_action_event(
                    context=context,
                    event_type=event_type,
                    actions=actions,
                    results=results,
                    status=status,
                    batch_id=batch_id,
                    metadata=metadata,
                )
            except Exception as exc:
                logger.warning(
                    "Tool action journal append failed open; "
                    f"event_type={event_type} error_type={type(exc).__name__}"
                )

        journal(
            "sandbox_call_started",
            "in_progress",
            metadata={
                "sandbox_id": self.sandbox_id,
                "env_type": str(self.env_type),
                "execution_boundaries": self._tool_execution_boundaries(actions),
            },
        )
        try:
            results = []
            interception = (
                event_message.headers.get("tool_interception")
                if event_message is not None
                and isinstance(getattr(event_message, "headers", None), dict)
                else None
            )
            blocked_call_ids = set(
                interception.get("tool_call_ids") or ()
                if isinstance(interception, dict)
                and interception.get("schema_version") == "aworld.tool-interception/v1"
                and interception.get("kind") == "block"
                else ()
            )
            block_all = bool(
                isinstance(interception, dict)
                and interception.get("schema_version")
                == "aworld.tool-interception/v1"
                and interception.get("kind") == "block"
                and interception.get("block_all") is True
            )
            current_call_ids = {
                str(
                    (action if isinstance(action, dict) else vars(action)).get(
                        "tool_call_id"
                    )
                    or ""
                )
                for action in actions
            }
            current_call_ids.discard("")
            expected_fingerprint = (
                interception.get("action_request_fingerprint")
                if isinstance(interception, dict)
                else None
            )
            if (
                isinstance(interception, dict)
                and not block_all
                and (
                    not blocked_call_ids
                    or len(current_call_ids) != len(actions)
                    or not blocked_call_ids.issubset(current_call_ids)
                    or (
                        expected_fingerprint is not None
                        and expected_fingerprint
                        != tool_action_request_fingerprint(actions)
                    )
                )
            ):
                block_all = True
            # Preserve one canonical execution boundary for every capability.
            # Existing MCP/local/docker details remain private transports below
            # this method. Sequential execution also makes workspace generation
            # ordering deterministic for a model-emitted action batch.
            for action in actions:
                action_value = action if isinstance(action, dict) else vars(action)
                server_name = action_value.get("tool_name") or ""
                action_name = action_value.get("action_name") or ""
                tool_call_id = str(action_value.get("tool_call_id") or "")
                if block_all or (tool_call_id and tool_call_id in blocked_call_ids):
                    effect = classify_tool_effect(action)
                    canonical_tool, canonical_action = canonical_tool_identity(action)
                    error_code = str(
                        interception.get("error_code") or "tool_call_intercepted"
                    )
                    content_type = str(
                        interception.get("content_type") or "tool_call_intercepted"
                    )
                    message = str(
                        interception.get("message") or "Tool call intercepted by Hook"
                    )
                    receipt = {
                        "schema_version": "aworld.sandbox-tool-observation/v1",
                        "tool_call_id": tool_call_id or None,
                        "canonical_tool": effect.identity,
                        "effect": (
                            "blocked_read_only"
                            if effect.effect == "read_only"
                            else "blocked"
                        ),
                        "cache_hit": False,
                        "changed": False,
                        "workspace_mutated": False,
                        "workspace_generation": self._sandbox_tool_observations().current_generation(
                            context
                        ),
                        "operation_hash": effect.operation_hash,
                        "hook_interception": dict(interception),
                    }
                    results.append(
                        ActionResult(
                            success=False,
                            tool_call_id=tool_call_id or None,
                            tool_name=canonical_tool,
                            action_name=canonical_action,
                            content=json.dumps(
                                {
                                    "type": content_type,
                                    "message": message,
                                },
                                ensure_ascii=False,
                            ),
                            error=error_code,
                            keep=True,
                            metadata={"sandbox_observation": receipt},
                            parameter=action_value.get("params") or {},
                        )
                    )
                    continue
                if allowed_servers is not None and server_name not in set(
                    allowed_servers
                ):
                    results.append(
                        ActionResult(
                            success=False,
                            tool_name=server_name,
                            action_name=action_name,
                            content="Sandbox capability is not available to this Agent",
                            error="sandbox_capability_denied",
                            keep=True,
                            parameter=action_value.get("params") or {},
                        )
                    )
                    continue
                if action_name in (black_tool_actions or {}).get(server_name, ()):
                    results.append(
                        ActionResult(
                            success=False,
                            tool_name=server_name,
                            action_name=action_name,
                            content="Sandbox capability action is denied",
                            error="sandbox_capability_action_denied",
                            keep=True,
                            parameter=action_value.get("params") or {},
                        )
                    )
                    continue
                cached = (
                    self._sandbox_tool_observations().lookup(action, context=context)
                    if context is not None
                    else None
                )
                if cached is not None:
                    results.append(cached)
                    continue
                from aworld.core.context.tool_output_runtime import (
                    is_context_output_artifact_read,
                    read_context_output_artifact,
                )

                observation_recorded = False
                if is_context_output_artifact_read(action):
                    observed = [read_context_output_artifact(context, action)]
                elif hasattr(self, "mcpservers") and self.mcpservers is not None:
                    # MCP parameter validation injects framework-only fields
                    # such as env_content in place.  Keep the model action
                    # immutable so observation hashes remain stable; the
                    # lowered ActionResult still carries the actual dispatched
                    # parameters for receipt validation.
                    transport_action = deepcopy(action_value)
                    timeout_resolver = getattr(
                        self.mcpservers, "controller_write_barrier_timeout", None
                    )
                    barrier_timeout = (
                        timeout_resolver(
                            [transport_action],
                            context=context,
                            event_message=event_message,
                        )
                        if callable(timeout_resolver)
                        else 120.0
                    )
                    try:
                        async with controller_public_write_barrier(
                            context,
                            timeout_seconds=barrier_timeout,
                        ) as controller_write_lease:
                            observed = await self.mcpservers.call_tool(
                                action_list=[transport_action],
                                task_id=task_id,
                                session_id=session_id,
                                context=context,
                                event_message=event_message,
                                controller_write_lease=controller_write_lease,
                            )
                            for result_index, result in enumerate(observed or []):
                                if context is not None:
                                    observed[result_index] = (
                                        self._sandbox_tool_observations().record(
                                            action,
                                            result,
                                            context=context,
                                        )
                                    )
                            observation_recorded = True
                    except ControllerWriteBarrierTimeout as exc:
                        observed = [
                            ActionResult(
                                success=False,
                                tool_call_id=tool_call_id or None,
                                tool_name=server_name,
                                action_name=action_name,
                                content=str(exc),
                                error=exc.failure_code,
                                keep=True,
                                metadata={
                                    "failure_category": exc.failure_category,
                                    "failure_code": exc.failure_code,
                                },
                                parameter=action_value.get("params") or {},
                            )
                        ]
                else:
                    observed = []
                for result in observed or []:
                    if context is not None and not observation_recorded:
                        result = self._sandbox_tool_observations().record(
                            action,
                            result,
                            context=context,
                        )
                    results.append(result)
        except BaseException as exc:
            journal(
                "sandbox_call_failed",
                "failed",
                results=results or [],
                metadata={"error_type": type(exc).__name__},
            )
            raise
        journal("sandbox_call_completed", "completed", results=results or [])
        return results

    def _tool_execution_boundaries(self, actions: List[Any]) -> list[dict[str, Any]]:
        """Return de-duplicated, redacted execution-boundary receipts."""

        resolver = getattr(self, "get_tool_execution_boundary", None)
        if not callable(resolver):
            return []
        server_names: list[str] = []
        for action in actions:
            server_name = (
                action.get("tool_name")
                if isinstance(action, dict)
                else getattr(action, "tool_name", None)
            )
            if (
                isinstance(server_name, str)
                and server_name
                and server_name not in server_names
            ):
                server_names.append(server_name)
        receipts: list[dict[str, Any]] = []
        for server_name in server_names:
            try:
                receipt = resolver(server_name)
                to_dict = getattr(receipt, "to_dict", None)
                if callable(to_dict):
                    receipts.append(to_dict())
            except Exception as exc:
                logger.warning(
                    "Tool execution-boundary observation failed open; "
                    f"server={server_name} error_type={type(exc).__name__}"
                )
        return receipts

    def __del__(self):
        """Ensure resources are cleaned up when the object is garbage collected."""
        if getattr(self, "_locally_detached", False):
            return
        try:
            try:
                asyncio.get_running_loop()
                logging.warning(
                    "Cannot clean up sandbox in __del__ when event loop is already running"
                )
                return
            except RuntimeError:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                loop.run_until_complete(self.cleanup())
                loop.close()
        except Exception as e:
            logging.debug(
                f"Failed to cleanup sandbox resources during garbage collection: {e}"
            )
