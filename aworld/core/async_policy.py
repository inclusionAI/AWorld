# coding: utf-8
# Copyright (c) 2025 inclusionAI.
"""Resolve and enforce the async subagent policy for a task turn."""

import os
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Literal

from aworld.config.conf import AsyncExecutionConfig
from aworld.core.common import ActionModel, ActionResult, Observation


ASYNC_SUBAGENT_TOOL_NAMES = frozenset({"async_spawn_subagent", "spawn_subagent"})
ASYNC_SUBAGENT_ACTIONS = (
    "spawn_background",
    "check_task",
    "wait_task",
    "cancel_task",
    "update_task",
    "resume_task",
)
SYNC_SUBAGENT_ACTIONS = ("spawn", "spawn_parallel")

ASYNC_MODES = ("off", "on", "local", "distributed")
_POLICY_KEY = "effective_async_policy"


@dataclass(frozen=True, slots=True)
class EffectiveAsyncPolicy:
    enabled: bool = False
    backend: Literal["local_file", "distributed"] = "local_file"
    source: str = "default_sync"
    one_shot_host: bool = False
    drain_before_exit: bool = False
    enable_wakeup_merge: bool = True
    enable_live_steering: bool = True
    background_timeout_seconds: int = 1800
    max_concurrent_subtasks: int = 4
    sandbox_sharing: Literal["shared", "isolated"] = "shared"
    checkpoint_retention: int = 3


def parse_strict_tri_state_bool(value: object, field_name: str) -> bool | None:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if not normalized:
            return None
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off"}:
            return False
    raise ValueError(f"{field_name} must be a boolean, got {value!r}")


def resolve_effective_async_policy(
    *,
    cli_mode: str | None = None,
    session_mode: str | None = None,
    one_shot_host: bool = False,
    enable_async: bool | None = None,
    channel_enable_async: bool | None = None,
    agent_enable_async: bool | None = None,
    async_config: AsyncExecutionConfig | None = None,
) -> EffectiveAsyncPolicy:
    """Resolve host overrides, agent declarations and environment defaults."""
    config = async_config if async_config is not None else AsyncExecutionConfig()
    if agent_enable_async is None:
        agent_enable_async = config.enabled
    for name, mode in (("cli_mode", cli_mode), ("session_mode", session_mode)):
        if mode is not None and mode not in ASYNC_MODES:
            raise ValueError(f"Invalid {name}: {mode!r}")

    mode = cli_mode if cli_mode is not None else session_mode
    mode_source = "cli" if cli_mode is not None else "session"
    drain = False
    if mode == "off":
        enabled, source = False, f"{mode_source}_off"
    elif one_shot_host:
        enabled = cli_mode is not None or enable_async is True
        drain = enabled
        if cli_mode is not None:
            source = "cli_on_one_shot"
        elif enabled:
            source = "sync_run_on_one_shot"
            mode = "on"
        else:
            source = "one_shot_sync_guard"
    elif mode is not None:
        enabled, source = True, f"{mode_source}_on"
    elif channel_enable_async is not None:
        enabled, source = channel_enable_async, "channel_config"
    elif agent_enable_async is not None:
        enabled, source = agent_enable_async, "agent_declaration"
    else:
        env_mode = os.environ.get("AWORLD_ASYNC_MODE", "").strip().lower()
        if not env_mode:
            enabled, source = False, "default_sync"
        elif env_mode in {"off", "false", "0"}:
            enabled, source = False, "env"
        elif env_mode in {"on", "true", "1", "local", "distributed"}:
            enabled, source = True, "env"
            mode = "distributed" if env_mode == "distributed" else "local"
        else:
            raise ValueError(f"Invalid AWORLD_ASYNC_MODE: {env_mode!r}")

    backend = "local_file"
    if mode == "distributed" or (mode != "local" and config.backend == "distributed"):
        backend = "distributed"
    return EffectiveAsyncPolicy(
        enabled=enabled,
        backend=backend,
        source=source,
        one_shot_host=one_shot_host,
        drain_before_exit=drain,
        enable_wakeup_merge=config.enable_wakeup_merge,
        enable_live_steering=config.enable_live_steering,
        background_timeout_seconds=config.background_timeout_seconds,
        max_concurrent_subtasks=config.max_concurrent_subtasks,
        sandbox_sharing=config.sandbox_sharing,
        checkpoint_retention=config.checkpoint_retention,
    )


def bind_effective_async_policy(context, policy: EffectiveAsyncPolicy) -> None:
    context._effective_async_policy = policy
    context.context_info[_POLICY_KEY] = asdict(policy)


def get_effective_async_policy(context) -> EffectiveAsyncPolicy | None:
    while context is not None:
        policy = getattr(context, "_effective_async_policy", None)
        if isinstance(policy, EffectiveAsyncPolicy):
            return policy
        # Context copies and transport preserve the serializable summary.
        state = getattr(context, "context_info", None)
        summary = state.get(_POLICY_KEY) if state is not None else None
        if isinstance(summary, Mapping):
            return EffectiveAsyncPolicy(**summary)
        context = vars(context).get("_parent") if hasattr(context, "__dict__") else None
    return None


def get_agent_async_policy(context, agent) -> EffectiveAsyncPolicy:
    policy = get_effective_async_policy(context)
    if policy is not None:
        return policy
    declaration = getattr(agent, "enable_async", None)
    return resolve_effective_async_policy(
        agent_enable_async=declaration if isinstance(declaration, bool) else None,
        async_config=get_agent_async_config(agent),
    )


def get_agent_async_config(agent) -> AsyncExecutionConfig | None:
    conf = getattr(agent, "conf", None)
    config = conf.get("async_config") if isinstance(conf, Mapping) else getattr(conf, "async_config", None)
    if isinstance(config, Mapping):
        return AsyncExecutionConfig.model_validate(config)
    if isinstance(config, AsyncExecutionConfig):
        return config
    return None


def get_swarm_async_agent(swarm):
    if swarm is None:
        return None
    root = swarm.communicate_agent
    if root is None:
        agents = swarm.agents
        root = swarm.communicate_agent or next(iter(agents.values()), None)
    if isinstance(root, list):
        root = next(iter(root), None)
    return root


def check_async_action_execution_allowed(
    tool_name: str, action_name: str, *, context=None, agent=None
) -> bool:
    if tool_name not in ASYNC_SUBAGENT_TOOL_NAMES or action_name not in ASYNC_SUBAGENT_ACTIONS:
        return True
    if context is None:
        # Standalone tool instances retain their legacy behavior.
        return getattr(agent, "enable_async", None) is not False
    return get_agent_async_policy(context, agent).enabled


def get_async_action_agent(context, agent_name: str | None = None):
    # Optional metadata is only present on framework-created tool tasks.
    task = getattr(context, "_task", None)
    tool_caller = vars(task).get("_async_action_agent") if hasattr(task, "__dict__") else None
    if tool_caller is not None:
        return tool_caller
    swarm = getattr(context, "swarm", None)
    if swarm is not None and agent_name:
        agent = swarm.agents.get(agent_name)
        if agent is not None:
            return agent
        for candidate in swarm.agents.values():
            if candidate.name() == agent_name:
                return candidate
    agent = getattr(context, "agent", None)
    if agent is None and not agent_name:
        return get_swarm_async_agent(swarm)
    return agent


def async_action_disabled_observation(action: ActionModel) -> Observation:
    message = f"{action.action_name} requires async mode."
    return Observation(
        content=message,
        info={"error": "async_mode_disabled", "action": action.action_name},
        action_result=[
            ActionResult(
                is_done=True,
                success=False,
                content=message,
                error="async_mode_disabled",
                tool_name=action.tool_name,
                action_name=action.action_name,
                tool_call_id=action.tool_call_id,
            )
        ],
    )
