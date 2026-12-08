# coding: utf-8
# Copyright (c) 2025 inclusionAI.
"""
Built-in SpawnSubagent Tool

This is a pre-registered tool for subagent delegation, avoiding the dynamic
code generation issues of @be_tool decorator.

Supports multiple execution modes:
- spawn: Execute single subagent task (blocking)
- spawn_parallel: Execute multiple subagent tasks concurrently (blocking)
- spawn_background: Start subagent in background, returns immediately (non-blocking)
- check_task: Check status of background task
- wait_task: Wait for background task to complete
- cancel_task: Cancel a running background task
"""

import asyncio
import json
import time
import traceback
import uuid
from dataclasses import replace
from datetime import datetime
from typing import List, Dict, Any, Tuple, Optional
from aworld.core.agent.subagent_manager import SubagentManager
from aworld.core.async_policy import (
    ASYNC_SUBAGENT_ACTIONS,
    ASYNC_SUBAGENT_TOOL_NAMES,
    async_action_disabled_observation,
    check_async_action_execution_allowed,
    get_agent_async_policy,
    get_async_action_agent,
    get_effective_async_policy,
)
from aworld.core.async_subtask import SubTaskRecord, SubTaskRegistry
from aworld.core.context.session_resume import resolve_checkpoint_scope
from aworld.core.distributed_async import get_distributed_async_runtime
from aworld.core.tool.base import AsyncTool, ToolFactory
from aworld.core.tool.action import ToolAction
from aworld.core.common import Observation, ActionModel, ToolActionInfo, ParamInfo, ActionResult
from aworld.logs.util import logger


def cancel_session_background_subagent(session_id: str, task_id: str, *, workspace_path=None) -> bool | None:
    """Return None when the task belongs to a different task system."""
    registry = SubTaskRegistry.for_workspace(workspace_path)
    record = registry.get_record(session_id, task_id)
    if record is None or record.origin_source != "agent_spawn":
        return None
    return registry.request_cancel(session_id, task_id)


_RESUMABLE_STATUSES = {"paused", "interrupted", "failed", "timeout"}
_CONTINUE_DIRECTIVE = "Continue from the last checkpoint and complete the task."


def resume_registered_subtask(registry, record, directive=None) -> None:
    if record.status not in _RESUMABLE_STATUSES:
        raise ValueError(f"Task '{record.sub_task_id}' cannot resume from status '{record.status}'")
    handle = registry.get_handle(record.root_session_id, record.sub_task_id)
    if handle is None or handle.resume_runner is None:
        raise ValueError(f"Task '{record.sub_task_id}' needs a session context to resume")
    handle.resume_runner(record, directive or _CONTINUE_DIRECTIVE)


async def steer_registered_subtask(registry, record, directive, *, strategy="enqueue") -> None:
    if strategy not in {"enqueue", "interrupt"}:
        raise ValueError("Strategy must be enqueue or interrupt")
    if not isinstance(directive, str) or not directive.strip():
        raise ValueError("A steering directive is required")
    if record.status in {"paused", "interrupted"}:
        resume_registered_subtask(registry, record, directive)
        return
    handle = registry.get_handle(record.root_session_id, record.sub_task_id)
    task = handle.asyncio_task if handle else None
    if record.status != "running" or task is None or task.done() or handle.interrupt_for_resume:
        raise ValueError(f"Task '{record.sub_task_id}' cannot be steered from status '{record.status}'")
    if strategy == "enqueue":
        if handle.child_steering is None:
            raise ValueError("This host has no background steering coordinator")
        handle.child_steering.enqueue_text(record.sub_session_id, directive, strategy="enqueue")
        return
    task = interrupt_registered_subtask(registry, record)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        if not asyncio.current_task().cancelling() and task.cancelled():
            raise ValueError(f"Task '{record.sub_task_id}' was cancelled while pausing") from None
        raise
    settled = registry.get_record(record.root_session_id, record.sub_task_id)
    resume_registered_subtask(registry, settled, directive)


def interrupt_registered_subtask(registry, record) -> asyncio.Task:
    handle = registry.get_handle(record.root_session_id, record.sub_task_id)
    task = handle.asyncio_task if handle else None
    if record.status != "running" or task is None or task.done() or handle.interrupt_for_resume:
        raise ValueError(f"Task '{record.sub_task_id}' cannot be interrupted from status '{record.status}'")
    if handle.aworld_task is None:
        raise ValueError(f"Task '{record.sub_task_id}' has not started executing yet")
    handle.interrupt_for_resume = True
    handle.aworld_task.request_pause()
    return task


async def drain_background_subagents(task) -> None:
    """Wait for tasks from this one-shot run, including nested dispatches."""
    policy = get_effective_async_policy(task.context)
    if policy is None or not policy.drain_before_exit:
        return
    active = getattr(task, "_active_background_subagents", None)
    if not active:
        return
    deadline = asyncio.get_running_loop().time() + policy.background_timeout_seconds
    while pending := {child for child in active if not child.done()}:
        remaining = max(0, deadline - asyncio.get_running_loop().time())
        _, expired = await asyncio.wait(pending, timeout=remaining)
        if expired:
            for child in expired:
                child.cancel()
            await asyncio.gather(*expired, return_exceptions=True)
            raise TimeoutError("Timed out while draining background subagents")


class SpawnSubagentAction(ToolAction):
    """Action definitions for SpawnSubagentTool"""
    SPAWN = ToolActionInfo(
        name="spawn",
        desc="Delegate a subtask to a specialized subagent",
        input_params={
            "name": ParamInfo(
                name="name",
                type="string",
                required=True,
                desc=(
                    "Name of the subagent to invoke (must match an available subagent). "
                    "Check the 'Available Subagents' section in your system prompt for valid names. "
                    "Examples: 'code_analyzer', 'web_searcher', 'report_writer'."
                )
            ),
            "directive": ParamInfo(
                name="directive",
                type="string",
                required=True,
                desc=(
                    "Clear, specific instruction for the subagent. Be explicit about: "
                    "(1) what task to perform, (2) what output format you expect, "
                    "(3) any constraints or requirements. Example: 'Analyze the code in "
                    "src/parser.py and identify performance bottlenecks. Return a bulleted "
                    "list with line numbers and improvement suggestions.'"
                )
            ),
            "model": ParamInfo(
                name="model",
                type="string",
                required=False,
                desc=(
                    "Optional: Override the subagent's default model. Use 'inherit' (default) "
                    "to use the same model as the parent agent. Examples: 'gpt-4o', 'claude-sonnet-4'"
                )
            ),
            "disallowedTools": ParamInfo(
                name="disallowedTools",
                type="string",
                required=False,
                desc=(
                    "Optional: Comma-separated list of tools to deny access to. Use for security: "
                    "prevent subagent from executing dangerous operations. "
                    "Example: 'terminal,write_file,git_commit'. Leave empty to allow all "
                    "subagent's configured tools (subject to parent agent's tool set)."
                )
            )
        }
    )

    SPAWN_PARALLEL = ToolActionInfo(
        name="spawn_parallel",
        desc="Delegate multiple independent subtasks to subagents in parallel for faster execution",
        input_params={
            "tasks": ParamInfo(
                name="tasks",
                type="array",
                required=True,
                items={"type": "object"},  # Array of task objects
                desc=(
                    "Array of task objects, each containing: "
                    "{'name': '<subagent_name>', 'directive': '<task_instruction>', "
                    "'model': '<optional_model>', 'disallowedTools': '<optional_comma_separated_list>'}. "
                    "Example: [{\"name\": \"code_analyzer\", \"directive\": \"Analyze module A\"}, "
                    "{\"name\": \"doc_writer\", \"directive\": \"Write docs for module B\"}]. "
                    "Use this when you have multiple independent subtasks that can run concurrently."
                )
            ),
            "max_concurrent": ParamInfo(
                name="max_concurrent",
                type="integer",
                required=False,
                default_value=10,
                desc=(
                    "Optional: Maximum number of subagents to run concurrently (default: 10). "
                    "Use lower values to limit resource usage, higher values for faster execution "
                    "when tasks are I/O-bound."
                )
            ),
            "aggregate": ParamInfo(
                name="aggregate",
                type="boolean",
                required=False,
                default_value=True,
                desc=(
                    "Optional: Whether to aggregate results into a single summary (default: true). "
                    "Set to false to get structured JSON output with individual task results."
                )
            ),
            "fail_fast": ParamInfo(
                name="fail_fast",
                type="boolean",
                required=False,
                default_value=False,
                desc=(
                    "Optional: Whether to stop execution on first task failure (default: false). "
                    "When true, remaining tasks are cancelled if any task fails. "
                    "When false, all tasks complete and failures are reported in results."
                )
            )
        }
    )

    SPAWN_BACKGROUND = ToolActionInfo(
        name="spawn_background",
        desc="Start a subagent in background, returns immediately with task_id (non-blocking)",
        input_params={
            "name": ParamInfo(
                name="name",
                type="string",
                required=True,
                desc=(
                    "Name of the subagent to invoke (must match an available subagent). "
                    "Check the 'Available Subagents' section in your system prompt for valid names."
                )
            ),
            "directive": ParamInfo(
                name="directive",
                type="string",
                required=True,
                desc=(
                    "Clear, specific instruction for the subagent. Be explicit about task requirements."
                )
            ),
            "model": ParamInfo(
                name="model",
                type="string",
                required=False,
                desc=(
                    "Optional: Override the subagent's default model. Use 'inherit' (default) "
                    "to use the same model as the parent agent."
                )
            ),
            "disallowedTools": ParamInfo(
                name="disallowedTools",
                type="string",
                required=False,
                desc=(
                    "Optional: Comma-separated list of tools to deny access to."
                )
            ),
            "task_id": ParamInfo(
                name="task_id",
                type="string",
                required=False,
                desc=(
                    "Optional: Custom task ID. If not provided, one will be generated automatically. "
                    "Must be unique among active background tasks."
                )
            )
        }
    )

    CHECK_TASK = ToolActionInfo(
        name="check_task",
        desc="Check status of a background task (running, completed, or error)",
        input_params={
            "task_id": ParamInfo(
                name="task_id",
                type="string",
                required=True,
                desc=(
                    "Task ID returned by spawn_background. "
                    "Use 'all' to check status of all background tasks."
                )
            ),
            "include_result": ParamInfo(
                name="include_result",
                type="boolean",
                required=False,
                default_value=True,
                desc=(
                    "Optional: Whether to include the full result if task is completed (default: true). "
                    "Set to false to only get status without retrieving large results."
                )
            )
        }
    )

    WAIT_TASK = ToolActionInfo(
        name="wait_task",
        desc="Wait for one or more background tasks to complete (blocking)",
        input_params={
            "task_ids": ParamInfo(
                name="task_ids",
                type="string",
                required=True,
                desc=(
                    "Comma-separated list of task IDs to wait for. "
                    "Use 'any' to wait for the first task to complete. "
                    "Use 'all' to wait for all background tasks to complete."
                )
            ),
            "timeout": ParamInfo(
                name="timeout",
                type="number",
                required=False,
                default_value=300,
                desc=(
                    "Optional: Maximum time to wait in seconds (default: 300). "
                    "Returns early if tasks complete before timeout. "
                    "Set to 0 for unlimited wait."
                )
            )
        }
    )

    CANCEL_TASK = ToolActionInfo(
        name="cancel_task",
        desc="Cancel a running background task",
        input_params={
            "task_id": ParamInfo(
                name="task_id",
                type="string",
                required=True,
                desc=(
                    "Task ID returned by spawn_background. "
                    "Use 'all' to cancel all background tasks."
                )
            )
        }
    )

    UPDATE_TASK = ToolActionInfo(
        name="update_task",
        desc="Steer a background task while it runs, or interrupt and resume it",
        input_params={
            "task_id": ParamInfo(name="task_id", type="string", required=True),
            "directive": ParamInfo(name="directive", type="string", required=True),
            "strategy": ParamInfo(
                name="strategy", type="string", required=False, default_value="enqueue",
                desc="enqueue or interrupt",
            ),
        },
    )

    RESUME_TASK = ToolActionInfo(
        name="resume_task",
        desc="Resume a background task using its saved child checkpoint",
        input_params={
            "task_id": ParamInfo(name="task_id", type="string", required=True),
            "directive": ParamInfo(name="directive", type="string", required=False),
        },
    )


@ToolFactory.register(
    name='spawn_subagent',
    desc='Delegate subtask to specialized subagent',
    supported_action=SpawnSubagentAction,  # Provide ToolAction enum
    asyn=True  # AsyncTool must set asyn=True
)
class SpawnSubagentTool(AsyncTool):
    """
    Built-in tool for delegating subtasks to specialized subagents.

    This tool allows LLM to spawn subagents dynamically based on task requirements.
    Unlike dynamically generated tools, this is a fixed class that can be reliably
    registered and discovered by ToolFactory.

    Supports multiple execution modes:
        - Foreground (blocking): spawn, spawn_parallel
        - Background (non-blocking): spawn_background
        - Task management: check_task, wait_task, cancel_task

    Design:
        - Registered once globally to ToolFactory (as a class)
        - SubagentManager instance obtained dynamically from agent context
        - Each agent's SubagentManager accessible via BaseAgent._get_current_agent()
        - Implements AsyncTool interface for aworld tool system
        - Background tasks managed via asyncio.create_task() with task registry

    Usage:
        # Global registration (once, in module import):
        @ToolFactory.register(name='spawn_subagent', desc='Delegate to subagent')
        class SpawnSubagentTool(AsyncTool): ...
    """

    def __init__(self, subagent_manager=None, conf=None, **kwargs):
        """
        Initialize SpawnSubagentTool.

        Args:
            subagent_manager: Optional SubagentManager instance.
                             If None, will be retrieved from current agent at runtime.
            conf: Optional tool configuration. If None, an empty dict is used.
            **kwargs: Additional configuration passed to AsyncTool
        """
        # subagent_manager can be None for global registration
        # It will be obtained from current agent context during execution
        self.subagent_manager = subagent_manager

        self._standalone_session_id = f"standalone_{uuid.uuid4().hex}"
        self._last_background_scope = None

        # Use empty dict as conf if not provided (for testing)
        if conf is None:
            conf = {}

        super().__init__(conf=conf, **kwargs)

        if subagent_manager:
            # Try to get agent name for logging, but don't fail if not available (e.g., in tests)
            try:
                agent_name = subagent_manager.agent.name()
                logger.info(f"SpawnSubagentTool initialized for agent '{agent_name}'")
            except (AttributeError, TypeError):
                logger.info("SpawnSubagentTool initialized with subagent_manager")
        else:
            logger.debug("SpawnSubagentTool initialized (global registration, no agent context)")

    async def reset(self, *, seed: int | None = None, options: Dict[str, str] | None = None) -> Tuple[
            Any, dict[str, Any]]:
        """
        Reset tool state (required by AsyncTool interface).

        For spawn_subagent, there's no persistent state to reset.
        """
        return (Observation(content="SpawnSubagentTool ready"), {})

    async def do_step(
        self,
        action: List[ActionModel],
        **kwargs
    ) -> Tuple[Observation, float, bool, bool, Dict[str, Any]]:
        """
        Execute subagent spawning (single or parallel).

        This is called when LLM invokes the spawn_subagent tool.

        Args:
            action: List of ActionModel containing tool call parameters
            **kwargs: Additional context (message, etc.)

        Returns:
            Tuple of (observation, reward, terminated, truncated, info)
            - observation: Subagent's result wrapped in Observation
            - reward: 1.0 for success, 0.0 for failure
            - terminated: Always False (tool execution doesn't end episode)
            - truncated: Always False
            - info: Metadata about the spawn operation
        """
        if not action or len(action) == 0:
            error_msg = "spawn_subagent: No action provided"
            logger.error(error_msg)
            return self._error_response(error_msg, {'error': 'No action'})

        # Extract action_name to route to appropriate handler
        action_model = action[0]
        action_name = action_model.action_name if hasattr(action_model, 'action_name') else 'spawn'
        if action_name in ASYNC_SUBAGENT_ACTIONS:
            context = self._resolve_context(kwargs)
            agent = self._get_calling_agent(action_model, context)
            tool_name = getattr(action_model, "tool_name", None)
            if tool_name not in ASYNC_SUBAGENT_TOOL_NAMES:
                tool_name = "async_spawn_subagent"
            if not check_async_action_execution_allowed(
                tool_name, action_name, context=context, agent=agent
            ):
                observation = async_action_disabled_observation(action_model)
                return observation, 0.0, False, False, observation.info

        logger.debug(f"spawn_subagent: Routing to action '{action_name}'")

        # Route to appropriate handler
        if action_name == 'spawn' or not action_name:  # Default to spawn for backward compatibility
            return await self._spawn_single(action_model, **kwargs)
        elif action_name == 'spawn_parallel':
            return await self._spawn_parallel(action_model, **kwargs)
        elif action_name == 'spawn_background':
            return await self._spawn_background(action_model, **kwargs)
        elif action_name == 'check_task':
            return await self._check_task(action_model, **kwargs)
        elif action_name == 'wait_task':
            return await self._wait_task(action_model, **kwargs)
        elif action_name == 'cancel_task':
            return await self._cancel_task(action_model, **kwargs)
        elif action_name == 'update_task':
            return await self._update_task(action_model, **kwargs)
        elif action_name == 'resume_task':
            return await self._resume_task(action_model, **kwargs)
        else:
            error_msg = f"spawn_subagent: Unknown action '{action_name}'"
            logger.error(error_msg)
            return self._error_response(error_msg, {'error': f'Unknown action: {action_name}'})

    async def _spawn_single(
        self,
        action_model: ActionModel,
        **kwargs
    ) -> Tuple[Observation, float, bool, bool, Dict[str, Any]]:
        """
        Execute single subagent spawning (original behavior).

        Args:
            action_model: ActionModel containing tool call parameters
            **kwargs: Additional context

        Returns:
            Tuple of (observation, reward, terminated, truncated, info)
        """
        params = action_model.params if hasattr(action_model, 'params') else {}

        name = params.get('name')
        directive = params.get('directive')
        model = params.get('model')
        disallowed_tools_str = params.get('disallowedTools')

        # Validate required parameters
        if not name:
            error_msg = "spawn_subagent: 'name' parameter is required"
            logger.error(error_msg)
            return self._error_response(error_msg, {'error': 'Missing name parameter'})

        if not directive:
            error_msg = "spawn_subagent: 'directive' parameter is required"
            logger.error(error_msg)
            return self._error_response(error_msg, {'error': 'Missing directive parameter'})

        # Parse disallowedTools
        disallowed_tools = []
        if disallowed_tools_str:
            disallowed_tools = [t.strip() for t in disallowed_tools_str.split(',') if t.strip()]

        # Build spawn kwargs
        spawn_kwargs = {}
        if model:
            spawn_kwargs['model'] = model
        if disallowed_tools:
            spawn_kwargs['disallowedTools'] = disallowed_tools

        # Log the spawn operation
        logger.debug(
            f"spawn_subagent: Delegating to subagent '{name}' "
            f"with directive: {directive[:100]}..."
        )
        parent_context = self._resolve_context(kwargs)

        try:
            # Get SubagentManager
            subagent_manager = self._get_subagent_manager(
                action_model=action_model,
                context=parent_context
            )
            if not subagent_manager:
                error_msg = "spawn_subagent: No SubagentManager available"
                logger.error(error_msg)
                return self._error_response(error_msg, {'error': 'No SubagentManager'})

            # Call SubagentManager.spawn()
            result = await subagent_manager.spawn(
                name=name,
                directive=directive,
                context=parent_context,
                **spawn_kwargs
            )

            logger.info(
                f"spawn_subagent: Successfully spawned '{name}', "
                f"result length: {len(str(result))}"
            )

            # Return successful observation
            return (
                Observation(content=str(result)),
                1.0,  # Success reward
                False,  # Not terminated
                False,  # Not truncated
                {
                    'action': 'spawn',
                    'subagent': name,
                    'directive_length': len(directive),
                    'result_length': len(str(result))
                }
            )

        except Exception as e:
            error_msg = f"spawn_subagent: Failed to spawn '{name}': {str(e)}"
            logger.error(f"{error_msg}\n{traceback.format_exc()}")
            return self._error_response(error_msg, {'error': str(e), 'subagent': name})

    async def _spawn_parallel(
        self,
        action_model: ActionModel,
        **kwargs
    ) -> Tuple[Observation, float, bool, bool, Dict[str, Any]]:
        """
        Execute parallel subagent spawning (batch mode).

        Args:
            action_model: ActionModel containing tasks array and options
            **kwargs: Additional context

        Returns:
            Tuple of (observation, reward, terminated, truncated, info)
        """
        import time
        start_time = time.time()

        params = action_model.params if hasattr(action_model, 'params') else {}
        parent_context = self._resolve_context(kwargs)

        tasks = params.get('tasks', [])
        max_concurrent = params.get('max_concurrent', 10)
        aggregate = params.get('aggregate', True)
        fail_fast = params.get('fail_fast', False)

        # Validate required parameters
        if not tasks:
            error_msg = "spawn_parallel: 'tasks' parameter is required and cannot be empty"
            logger.error(error_msg)
            return self._error_response(error_msg, {'error': 'Missing or empty tasks parameter'})

        if not isinstance(tasks, list):
            error_msg = f"spawn_parallel: 'tasks' must be an array, got {type(tasks)}"
            logger.error(error_msg)
            return self._error_response(error_msg, {'error': 'Invalid tasks type'})

        logger.info(
            f"spawn_parallel: Starting {len(tasks)} subagents in parallel "
            f"(max_concurrent={max_concurrent}, aggregate={aggregate}, fail_fast={fail_fast})"
        )

        try:
            # Get SubagentManager
            subagent_manager = self._get_subagent_manager(
                action_model=action_model,
                context=parent_context
            )
            if not subagent_manager:
                error_msg = "spawn_parallel: No SubagentManager available"
                logger.error(error_msg)
                return self._error_response(error_msg, {'error': 'No SubagentManager'})

            # Execute tasks in parallel with concurrency control
            results = await self._execute_tasks_parallel(
                subagent_manager,
                tasks,
                parent_context,
                max_concurrent,
                fail_fast
            )

            elapsed = time.time() - start_time

            # Check if any tasks failed
            failed_count = sum(1 for r in results if r.get('status') == 'error')
            success_count = len(results) - failed_count

            logger.info(
                f"spawn_parallel: Completed {len(results)} tasks in {elapsed:.2f}s "
                f"({success_count} succeeded, {failed_count} failed)"
            )

            # Format results
            if aggregate:
                formatted_result = self._aggregate_results(results)
            else:
                formatted_result = self._format_structured_results(results)

            # Determine reward (1.0 if all succeeded, proportional otherwise)
            reward = success_count / len(results) if results else 0.0

            return (
                Observation(content=formatted_result),
                reward,
                False,  # Not terminated
                False,  # Not truncated
                {
                    'action': 'spawn_parallel',
                    'total_tasks': len(results),
                    'success_count': success_count,
                    'failed_count': failed_count,
                    'elapsed_seconds': round(elapsed, 2),
                    'aggregate': aggregate
                }
            )

        except Exception as e:
            elapsed = time.time() - start_time
            error_msg = f"spawn_parallel: Exception during execution after {elapsed:.2f}s: {str(e)}"
            logger.error(f"{error_msg}\n{traceback.format_exc()}")
            return self._error_response(error_msg, {'error': str(e), 'elapsed_seconds': round(elapsed, 2)})

    async def _execute_tasks_parallel(
        self,
        subagent_manager,
        tasks: List[Dict[str, Any]],
        parent_context,
        max_concurrent: int,
        fail_fast: bool
    ) -> List[Dict[str, Any]]:
        """
        Execute multiple subagent tasks in parallel with concurrency control.

        Args:
            subagent_manager: SubagentManager instance
            tasks: List of task configurations
            max_concurrent: Maximum number of concurrent executions
            fail_fast: Whether to stop on first failure

        Returns:
            List of result dictionaries, each containing:
            - name: Subagent name
            - status: 'success' or 'error'
            - result: Result string (for success)
            - error: Error message (for error)
            - elapsed: Execution time in seconds
        """
        semaphore = asyncio.Semaphore(max_concurrent)

        async def spawn_with_limit(task: Dict[str, Any], task_idx: int):
            """Execute single task with semaphore limit and error handling"""
            import time
            task_start = time.time()

            # Extract task configuration
            name = task.get('name')
            directive = task.get('directive')

            if not name or not directive:
                logger.warning(
                    f"spawn_parallel: Task #{task_idx} missing required fields "
                    f"(name={name}, directive={'<present>' if directive else '<missing>'}), skipping"
                )
                return {
                    'name': name or f'task_{task_idx}',
                    'status': 'error',
                    'error': 'Missing required field: name or directive',
                    'elapsed': 0.0,
                    'task_index': task_idx
                }

            # Parse optional parameters
            model = task.get('model')
            disallowed_tools_str = task.get('disallowedTools')
            disallowed_tools = []
            if disallowed_tools_str:
                if isinstance(disallowed_tools_str, str):
                    disallowed_tools = [t.strip() for t in disallowed_tools_str.split(',') if t.strip()]
                elif isinstance(disallowed_tools_str, list):
                    disallowed_tools = disallowed_tools_str

            spawn_kwargs = {}
            if model:
                spawn_kwargs['model'] = model
            if disallowed_tools:
                spawn_kwargs['disallowedTools'] = disallowed_tools

            # Execute with concurrency control
            async with semaphore:
                try:
                    logger.debug(
                        f"spawn_parallel: Task #{task_idx} ({name}) starting "
                        f"with directive: {directive[:80]}..."
                    )

                    result = await subagent_manager.spawn(
                        name=name,
                        directive=directive,
                        context=parent_context,
                        **spawn_kwargs
                    )

                    elapsed = time.time() - task_start

                    logger.debug(
                        f"spawn_parallel: Task #{task_idx} ({name}) succeeded "
                        f"in {elapsed:.2f}s, result length: {len(str(result))}"
                    )

                    return {
                        'name': name,
                        'status': 'success',
                        'result': str(result),
                        'elapsed': round(elapsed, 2),
                        'task_index': task_idx
                    }

                except Exception as e:
                    elapsed = time.time() - task_start

                    logger.error(
                        f"spawn_parallel: Task #{task_idx} ({name}) failed "
                        f"after {elapsed:.2f}s: {str(e)}"
                    )

                    return {
                        'name': name,
                        'status': 'error',
                        'error': str(e),
                        'elapsed': round(elapsed, 2),
                        'task_index': task_idx
                    }

        # Create all tasks (wrap coroutines as Tasks for proper cancellation support)
        spawn_tasks = [
            asyncio.create_task(spawn_with_limit(task, idx))
            for idx, task in enumerate(tasks, start=1)
        ]

        # Execute based on fail_fast setting
        if fail_fast:
            # Stop on first failure
            results = []
            for coro in asyncio.as_completed(spawn_tasks):
                result = await coro
                results.append(result)

                if result.get('status') == 'error':
                    logger.warning(
                        f"spawn_parallel: Task {result.get('name')} failed, "
                        f"cancelling remaining tasks (fail_fast=True)"
                    )
                    # Cancel remaining tasks
                    for task in spawn_tasks:
                        if not task.done():
                            task.cancel()
                    break

            # Sort by task_index to maintain order
            results.sort(key=lambda r: r.get('task_index', 0))
            return results
        else:
            # Wait for all tasks to complete (return_exceptions=False, exceptions already caught)
            results = await asyncio.gather(*spawn_tasks)
            return list(results)

    def _aggregate_results(self, results: List[Dict[str, Any]]) -> str:
        """
        Aggregate multiple subagent results into a human-readable summary.

        Args:
            results: List of result dictionaries

        Returns:
            Formatted markdown summary
        """
        summary = "## Parallel Subagent Execution Results\n\n"

        # Summary statistics
        total = len(results)
        success_count = sum(1 for r in results if r.get('status') == 'success')
        failed_count = total - success_count
        total_time = sum(r.get('elapsed', 0) for r in results)

        summary += f"**Summary:** {success_count}/{total} tasks succeeded "
        summary += f"(Total execution time: {total_time:.2f}s)\n\n"

        if failed_count > 0:
            summary += f"⚠️ **Warning:** {failed_count} task(s) failed\n\n"

        summary += "---\n\n"

        # Individual task results
        for idx, res in enumerate(results, 1):
            name = res.get('name', f'task_{idx}')
            status = res.get('status', 'unknown')
            elapsed = res.get('elapsed', 0)

            # Status emoji
            status_emoji = "✅" if status == 'success' else "❌"

            summary += f"### {status_emoji} Task {idx}: {name}\n"
            summary += f"**Status:** {status} (took {elapsed}s)\n\n"

            if status == 'success':
                result_text = res.get('result', '')

                # Truncate very long results
                max_length = 800
                if len(result_text) > max_length:
                    summary += f"**Result (truncated):**\n```\n{result_text[:max_length]}\n... (truncated {len(result_text) - max_length} chars)\n```\n\n"
                else:
                    summary += f"**Result:**\n```\n{result_text}\n```\n\n"
            else:
                error_msg = res.get('error', 'Unknown error')
                summary += f"**Error:** {error_msg}\n\n"

            summary += "---\n\n"

        return summary

    def _format_structured_results(self, results: List[Dict[str, Any]]) -> str:
        """
        Format results as structured JSON output.

        Args:
            results: List of result dictionaries

        Returns:
            JSON string with structured results
        """
        # Create structured output
        output = {
            'summary': {
                'total_tasks': len(results),
                'success_count': sum(1 for r in results if r.get('status') == 'success'),
                'failed_count': sum(1 for r in results if r.get('status') == 'error'),
                'total_elapsed': round(sum(r.get('elapsed', 0) for r in results), 2)
            },
            'tasks': []
        }

        for res in results:
            task_result = {
                'name': res.get('name'),
                'status': res.get('status'),
                'elapsed': res.get('elapsed')
            }

            if res.get('status') == 'success':
                task_result['result'] = res.get('result')
            else:
                task_result['error'] = res.get('error')

            output['tasks'].append(task_result)

        return json.dumps(output, indent=2, ensure_ascii=False)

    def _resolve_context(self, kwargs: Dict[str, Any]) -> Any:
        message = kwargs.get('message')
        if message is not None and getattr(message, 'context', None) is not None:
            return message.context
        if kwargs.get('context') is not None:
            return kwargs['context']
        return getattr(self, 'context', None)

    def _background_scope(self, context):
        session_id = getattr(context, "session_id", None)
        root_id = (session_id or self._standalone_session_id).split("__sub__", 1)[0]
        return SubTaskRegistry.for_workspace(getattr(context, "workspace_path", None)), root_id

    @property
    def _background_tasks(self) -> Dict[str, Dict[str, Any]]:
        """Expose the legacy per-tool view backed by the workspace registry."""
        if self._last_background_scope is None:
            return {}
        registry, root_id = self._last_background_scope
        return {
            record.sub_task_id: {
                "task": getattr(registry.get_handle(root_id, record.sub_task_id), "asyncio_task", None),
                "name": record.subagent_name,
                "directive": record.directive,
                "start_time": datetime.fromisoformat(record.created_at).timestamp(),
                "status": record.status,
                "result": record.result_summary,
                "error": record.error,
            }
            for record in registry.list_records(root_id)
            if record.origin_source == "agent_spawn"
        }

    @staticmethod
    def _get_agent_info_value(agent_info: Any, key: str) -> Any:
        """Read an agent_info value from either a mapping or an object."""
        if agent_info is None:
            return None
        if isinstance(agent_info, dict):
            return agent_info.get(key)
        return getattr(agent_info, key, None)

    def _get_calling_agent(self, action_model, context):
        if self.subagent_manager is not None:
            return getattr(self.subagent_manager, "agent", None)
        agent_name = getattr(action_model, "agent_name", None)
        agent_info = getattr(context, "agent_info", None)
        current_id = self._get_agent_info_value(agent_info, "current_agent_id")
        agent = get_async_action_agent(context, agent_name or current_id)
        if agent is not None:
            return agent
        from aworld.core.agent.base import BaseAgent

        return BaseAgent._get_current_agent()

    def _get_subagent_manager(self, action_model: Optional[ActionModel] = None, context=None):
        if self.subagent_manager is not None:
            return self.subagent_manager
        agent = self._get_calling_agent(action_model, context)
        if callable(getattr(type(agent), "get_subagent_manager", None)):
            return agent.get_subagent_manager(context)
        return getattr(agent, "subagent_manager", None)

    def _error_response(
        self,
        error_msg: str,
        info: Dict[str, Any]
    ) -> Tuple[Observation, float, bool, bool, Dict[str, Any]]:
        """
        Create standardized error response.

        Args:
            error_msg: Error message
            info: Additional info dict

        Returns:
            Error response tuple
        """
        observation = Observation(
            content=error_msg,
            action_result=[
                ActionResult(
                    is_done=True,
                    success=False,
                    content=error_msg,
                    error=info.get('error', error_msg)
                )
            ]
        )
        return (
            observation,
            0.0,  # Failed reward
            False,  # Not terminated
            False,  # Not truncated
            info
        )

    async def _prepare_background_manager(self, action_model, context):
        manager = self._get_subagent_manager(action_model, context)
        if isinstance(manager, SubagentManager):
            swarm = getattr(context, "swarm", None)
            if swarm is None:
                caller_task = getattr(context, "_task", None)
                swarm = getattr(caller_task, "_async_action_swarm", None)
            if swarm is not None:
                await manager.register_team_members(swarm)
            await manager.ensure_candidates_discovered()
        return manager

    @staticmethod
    def _shared_background_sandbox(manager, name, policy):
        if policy.sandbox_sharing == "shared":
            resolve_sandbox = getattr(type(manager), "background_sandbox", None)
            if callable(resolve_sandbox):
                return resolve_sandbox(manager, name)
        return None

    def _launch_background(self, registry, record, manager, context, policy, *, resume=False):
        sandbox = self._shared_background_sandbox(manager, record.subagent_name, policy)
        if not callable(getattr(sandbox, "acquire_task_ref", None)):
            sandbox = None
        # CLI hosts register the provider hook when their executor package is
        # imported. Core-only installations can still run detached children.
        try:
            from aworld_cli.steering import SteeringCoordinator
        except ModuleNotFoundError as exc:
            if exc.name != "aworld_cli":
                raise
            steering = None
        else:
            steering = SteeringCoordinator(workspace_path=registry.workspace_path)

        drain_tasks = None
        if policy.drain_before_exit:
            owner = getattr(context, "_task", None)
            while owner is not None and owner.parent_task is not None:
                owner = owner.parent_task
            if owner is not None:
                drain_tasks = getattr(owner, "_active_background_subagents", None)
                if drain_tasks is None:
                    drain_tasks = owner._active_background_subagents = set()

        def resume_runner(previous, directive):
            updated = replace(
                previous, directive=directive, run_epoch=previous.run_epoch + 1,
                started_at=None, completed_at=None, result_summary=None,
                error=None, progress_percentage=0.0,
            )
            return self._launch_background(registry, updated, manager, context, policy, resume=True)

        async def run(handle):
            def on_task_created(task):
                handle.aworld_task = task
                if drain_tasks is not None:
                    task._active_background_subagents = drain_tasks
                if steering is not None:
                    steering.bind_active_task(record.sub_session_id, task.id, task)

            def on_stream_output(text):
                registry.append_log(record.sub_task_id, text + "\n")

            try:
                registry.append_log(record.sub_task_id, f"Run {record.run_epoch} started\n")
                result = await manager.spawn(
                    name=record.subagent_name, directive=record.directive,
                    task_type="background", context=context, sub_task_id=record.sub_task_id,
                    root_session_id=record.root_session_id,
                    disallowedTools=record.disallowed_tools, child_steering=steering,
                    background_timeout=policy.background_timeout_seconds,
                    resume_from_checkpoint=resume, run_epoch=record.run_epoch,
                    on_task_created=on_task_created, on_stream_output=on_stream_output,
                    retained_sandbox=sandbox,
                    **({"model": record.model} if record.model else {}),
                )
                if result:
                    registry.append_log(record.sub_task_id, str(result) + "\n")
                return result
            finally:
                if steering is not None:
                    steering.end_task(record.sub_session_id)

        task = registry.launch(
            record, run, child_steering=steering, resume_runner=resume_runner,
            max_concurrent_subtasks=policy.max_concurrent_subtasks,
            trigger_wakeup=policy.enable_wakeup_merge and not policy.one_shot_host and not policy.drain_before_exit,
            sandbox=sandbox,
        )
        if drain_tasks is not None:
            drain_tasks.add(task)
            task.add_done_callback(drain_tasks.discard)
        return task

    @staticmethod
    def _background_response(content, action, reward=1.0, **info):
        return Observation(content=content), reward, False, False, {"action": action, **info}

    async def _spawn_background(self, action_model: ActionModel, **kwargs):
        params = action_model.params or {}
        name, directive = params.get("name"), params.get("directive")
        if not name or not directive:
            return self._error_response(
                "spawn_background requires a name and a directive",
                {"error": "Missing name or directive"},
            )
        context = self._resolve_context(kwargs)
        manager = await self._prepare_background_manager(action_model, context)
        if not manager:
            return self._error_response(
                "spawn_background: No SubagentManager available", {"error": "No SubagentManager"},
            )
        has_candidates = getattr(manager, "has_available_subagents", None)
        if callable(has_candidates) and has_candidates() is False:
            return self._error_response(
                "spawn_background: No subagents available for delegation",
                {"error": "no_available_subagents", "action": "spawn_background"},
            )
        registry, root_id = self._background_scope(context)
        task_id = params.get("task_id") or f"bg_{name}_{uuid.uuid4().hex[:8]}"
        if registry.get_record(root_id, task_id):
            return self._error_response(
                f"spawn_background: Task ID '{task_id}' already exists", {"error": "Duplicate task_id"},
            )
        scope = resolve_checkpoint_scope(root_id, task_id)
        disallowed = params.get("disallowedTools") or ""
        if isinstance(disallowed, str):
            disallowed = [tool.strip() for tool in disallowed.split(",") if tool.strip()]
        context_info = getattr(context, "context_info", None) or {}
        reply_target = context_info.get("channel_reply_target")
        session_generation = int(
            context_info.get("session_generation", getattr(context, "session_generation", 0)) or 0
        )
        policy = get_agent_async_policy(context, getattr(manager, "agent", None))
        descriptor = None
        sandbox = self._shared_background_sandbox(manager, name, policy)
        if getattr(sandbox, "supports_remote_attach", lambda: False)():
            descriptor = sandbox.get_attach_descriptor()
        runtime = get_distributed_async_runtime() if policy.backend == "distributed" else None
        dispatch = bool(
            runtime is not None and runtime.dispatch_to_worker
            and (sandbox is None or descriptor is not None)
        )
        record = SubTaskRecord(
            sub_task_id=task_id, root_session_id=root_id, sub_session_id=scope.scope_id,
            parent_task_id=getattr(context, "task_id", None), subagent_name=name,
            directive=directive, model=params.get("model"), disallowed_tools=disallowed,
            session_generation=session_generation, reply_target=reply_target,
            checkpoint_scope_id=scope.scope_id, output_log_path=str(registry.log_path(task_id)),
            sandbox_attach_descriptor=descriptor, dispatched_to_worker=dispatch,
        )
        registry.put(record)
        registry.bind_subtask_before_launch(record)
        if dispatch:
            try:
                await registry.enqueue_distributed(
                    record, worker=runtime.worker,
                    sandbox_id=sandbox.sandbox_id if sandbox is not None else None,
                    timeout_seconds=policy.background_timeout_seconds,
                )
            except Exception as exc:
                registry.finish(root_id, task_id, "failed", publish=False, error=str(exc))
                return self._error_response(f"Could not queue background task '{task_id}'", {"error": str(exc)})
            if sandbox is not None:
                sandbox._detach_on_cleanup = True
        else:
            self._launch_background(registry, record, manager, context, policy)
        self._last_background_scope = registry, root_id
        status = "queued" if dispatch else "started"
        return self._background_response(
            f"Background task {status}: {task_id}", "spawn_background",
            task_id=task_id, subagent=name, directive_length=len(directive),
        )

    async def _check_task(self, action_model: ActionModel, **kwargs):
        params = action_model.params or {}
        task_id = params.get("task_id")
        registry, root_id = self._background_scope(self._resolve_context(kwargs))
        if task_id == "all":
            records = [record for record in registry.list_records(root_id) if record.origin_source == "agent_spawn"]
        else:
            record = registry.get_record(root_id, task_id)
            if record is None or record.origin_source != "agent_spawn":
                return self._error_response(f"Task '{task_id}' not found", {"error": "Task not found"})
            records = [record]
        lines = []
        for record in records:
            lines.append(f"Task '{record.sub_task_id}' ({record.subagent_name}): **{record.status}**")
            if params.get("include_result") and record.result_summary:
                lines.append(record.result_summary)
            if record.error:
                lines.append(record.error)
        info = {"task_id": task_id}
        if task_id == "all":
            info["total_tasks"] = len(records)
        else:
            info["status"] = records[0].status
        return self._background_response(
            "\n".join(lines) or "No background tasks", "check_task", **info,
        )

    async def _wait_task(self, action_model: ActionModel, **kwargs):
        params = action_model.params or {}
        selection = params.get("task_ids") or ""
        registry, root_id = self._background_scope(self._resolve_context(kwargs))
        if selection in {"all", "any"}:
            ids = [
                record.sub_task_id for record in registry.list_records(root_id)
                if record.origin_source == "agent_spawn"
            ]
        else:
            ids = [task_id.strip() for task_id in selection.split(",") if task_id.strip()]
        if not ids:
            return self._error_response("No tasks to wait for", {"error": "No tasks specified"})
        active = set()
        for task_id in ids:
            record = registry.get_record(root_id, task_id)
            if record is None or record.origin_source != "agent_spawn":
                return self._error_response(f"Task '{task_id}' not found", {"error": "Task not found"})
            handle = registry.get_handle(root_id, task_id)
            task = handle.asyncio_task if handle else None
            if task is not None and not task.done():
                active.add(task)
            elif selection == "any":
                active.clear()
                break
        if not active:
            return self._background_response(
                f"Specified tasks have settled: {', '.join(ids)}", "wait_task",
                task_ids=ids, already_completed=True,
            )
        timeout = params.get("timeout", 300)
        start = time.monotonic()
        done, pending = await asyncio.wait(
            active, timeout=timeout if timeout > 0 else None,
            return_when=asyncio.FIRST_COMPLETED if selection == "any" else asyncio.ALL_COMPLETED,
        )
        lines = [f"{task_id}: {registry.get_record(root_id, task_id).status}" for task_id in ids]
        timed_out = not done or bool(pending and selection != "any")
        return self._background_response(
            "\n".join(lines), "wait_task", 0.5 if timed_out else 1.0,
            task_ids=ids, completed_count=len(done), pending_count=len(pending),
            elapsed=round(time.monotonic() - start, 2), timed_out=timed_out,
        )

    async def _cancel_task(self, action_model: ActionModel, **kwargs):
        task_id = (action_model.params or {}).get("task_id")
        registry, root_id = self._background_scope(self._resolve_context(kwargs))
        if task_id == "all":
            cancelled = await asyncio.gather(*(
                registry.cancel(root_id, record.sub_task_id)
                for record in registry.list_records(root_id)
                if record.origin_source == "agent_spawn"
            ))
            count = cancelled.count(True)
            return self._background_response(
                f"Cancelled {count} background tasks", "cancel_task",
                task_id=task_id, cancelled_count=count,
            )
        if not await registry.cancel(root_id, task_id):
            return self._error_response(
                f"Task '{task_id}' is not running or was not found", {"error": "Task not running"},
            )
        return self._background_response(
            f"Task '{task_id}' cancelled successfully", "cancel_task", task_id=task_id, cancelled=True,
        )

    async def _update_task(self, action_model: ActionModel, **kwargs):
        context = self._resolve_context(kwargs)
        policy = get_agent_async_policy(context, self._get_calling_agent(action_model, context))
        if not policy.enable_live_steering:
            return self._error_response("Live steering is disabled", {"error": "live_steering_disabled"})
        params = action_model.params or {}
        task_id, directive = params.get("task_id"), params.get("directive")
        strategy = params.get("strategy", "enqueue")
        registry, root_id = self._background_scope(context)
        record = registry.get_record(root_id, task_id)
        if record is None or record.origin_source != "agent_spawn":
            return self._error_response(f"Task '{task_id}' not found", {"error": "Task not found"})
        if strategy not in {"enqueue", "interrupt"} or not isinstance(directive, str) or not directive.strip():
            return self._error_response("A directive and a valid strategy are required", {"error": "Invalid steering"})
        if record.status in {"paused", "interrupted"}:
            return await self._resume_task(action_model, **kwargs)
        try:
            await steer_registered_subtask(registry, record, directive, strategy=strategy)
        except ValueError as exc:
            return self._error_response(str(exc), {"error": str(exc)})
        return self._background_response(
            f"Steered task '{task_id}'", "update_task", task_id=task_id, strategy=strategy,
        )

    async def _resume_task(self, action_model: ActionModel, **kwargs):
        params = action_model.params or {}
        task_id = params.get("task_id")
        context = self._resolve_context(kwargs)
        registry, root_id = self._background_scope(context)
        record = registry.get_record(root_id, task_id)
        if record is None or record.origin_source != "agent_spawn":
            return self._error_response(f"Task '{task_id}' not found", {"error": "Task not found"})
        if record.status not in _RESUMABLE_STATUSES:
            return self._error_response(
                f"Task '{task_id}' cannot resume from status '{record.status}'",
                {"error": "Task cannot resume", "status": record.status},
            )
        directive = params.get("directive") or _CONTINUE_DIRECTIVE
        handle = registry.get_handle(root_id, task_id)
        try:
            if handle is not None and handle.resume_runner is not None:
                resume_registered_subtask(registry, record, directive)
            else:
                manager = await self._prepare_background_manager(action_model, context)
                if manager is None:
                    raise ValueError("No SubagentManager available to resume this task")
                if registry.get_record(root_id, task_id) is not record:
                    raise ValueError(f"Task '{task_id}' changed while preparing to resume")
                policy = get_agent_async_policy(context, getattr(manager, "agent", None))
                updated = replace(
                    record, directive=directive, run_epoch=record.run_epoch + 1,
                    started_at=None, completed_at=None, result_summary=None,
                    error=None, progress_percentage=0.0,
                )
                self._launch_background(registry, updated, manager, context, policy, resume=True)
        except ValueError as exc:
            return self._error_response(str(exc), {"error": str(exc)})
        return self._background_response(f"Resumed task '{task_id}'", "resume_task", task_id=task_id)
