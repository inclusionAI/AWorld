import asyncio
from dataclasses import FrozenInstanceError
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from aworld.agents.llm_agent import Agent
from aworld.config.conf import AgentConfig, AsyncExecutionConfig
from aworld.core.agent.subagent_manager import SubagentManager
from aworld.core.agent.swarm import Swarm, TeamSwarm
from aworld.core.async_policy import (
    ASYNC_SUBAGENT_ACTIONS,
    EffectiveAsyncPolicy,
    bind_effective_async_policy,
    get_effective_async_policy,
    parse_strict_tri_state_bool,
    resolve_effective_async_policy,
)
from aworld.core.common import ActionModel
from aworld.core.context.base import Context
from aworld.core.event.base import Constants, Message
from aworld.core.task import Task, TaskResponse
from aworld.core.tool.builtin.spawn_subagent_tool import SpawnSubagentTool, drain_background_subagents
from aworld.runner import Runners
from aworld.runners.handler.tool import DefaultToolHandler
from aworld.utils import run_util
from aworld_cli.commands.async_cmd import AsyncCommand
from aworld_cli.core.agent_registry import LocalAgent, LocalAgentRegistry, agent
from aworld_cli.core.command_bridge import CommandBridge
from aworld_cli.core.command_system import CommandContext
from aworld_cli.core.markdown_agent_loader import parse_markdown_agent
from aworld_cli.core.session_store import CliSessionStore
from aworld_cli.core.tool_filter import temporary_tool_filter
from aworld_cli.executors.local import LocalAgentExecutor
from aworld_gateway.agent_resolver import AgentResolver
from aworld_gateway.config.models import ChannelConfigMap, WechatChannelConfig
from aworld_gateway.router import GatewayRouter, LocalCliAgentBackend
from aworld_gateway.session_binding import SessionBinding
from aworld_gateway.types import InboundEnvelope


def make_agent(name="root", **kwargs):
    conf = kwargs.pop("conf", None)
    return Agent(
        name=name, conf=conf or AgentConfig(
            llm_provider="openai", llm_model_name="gpt-4o", llm_api_key="test",
        ), **kwargs,
    )


def local_actions(agent_instance):
    return {
        schema["function"]["name"].split("__", 1)[1]
        for schema in agent_instance.tools
        if schema["function"]["name"].startswith("async_spawn_subagent__")
    }


def context_with_policy(swarm, enabled):
    context = Context()
    task = Task(context=context, swarm=swarm)
    context.set_task(task)
    bind_effective_async_policy(context, EffectiveAsyncPolicy(enabled=enabled))
    return context


def background_action(tool_name="async_spawn_subagent", action_name="spawn_background"):
    return ActionModel(
        tool_name=tool_name, action_name=action_name, tool_call_id="call-1",
        params={"name": "helper", "directive": "Summarize the available notes"},
    )


@pytest.mark.parametrize(
    ("env", "kwargs", "enabled", "source", "backend", "drain"),
    [
        ("", {}, False, "default_sync", "local_file", False),
        ("distributed", {}, True, "env", "distributed", False),
        (" true ", {}, True, "env", "local_file", False),
        ("0", {}, False, "env", "local_file", False),
        ("local", {"agent_enable_async": False}, False, "agent_declaration", "local_file", False),
        ("off", {"agent_enable_async": True}, True, "agent_declaration", "local_file", False),
        ("off", {"agent_enable_async": False, "channel_enable_async": True}, True, "channel_config", "local_file", False),
        ("on", {"agent_enable_async": True, "channel_enable_async": False}, False, "channel_config", "local_file", False),
        ("local", {"channel_enable_async": True, "session_mode": "off"}, False, "session_off", "local_file", False),
        ("off", {"channel_enable_async": False, "session_mode": "distributed"}, True, "session_on", "distributed", False),
        ("local", {"session_mode": "on", "cli_mode": "off"}, False, "cli_off", "local_file", False),
        ("off", {"session_mode": "off", "cli_mode": "on"}, True, "cli_on", "local_file", False),
        ("local", {"agent_enable_async": True, "one_shot_host": True}, False, "one_shot_sync_guard", "local_file", False),
        ("local", {"session_mode": "on", "one_shot_host": True}, False, "one_shot_sync_guard", "local_file", False),
        ("off", {"cli_mode": "distributed", "one_shot_host": True}, True, "cli_on_one_shot", "distributed", True),
        ("off", {"enable_async": True, "one_shot_host": True}, True, "sync_run_on_one_shot", "local_file", True),
    ],
)
def test_policy_precedence(monkeypatch, env, kwargs, enabled, source, backend, drain):
    monkeypatch.setenv("AWORLD_ASYNC_MODE", env)
    policy = resolve_effective_async_policy(**kwargs)
    assert (policy.enabled, policy.source, policy.backend, policy.drain_before_exit) == (
        enabled, source, backend, drain,
    )


def test_policy_config_and_context_copy(monkeypatch):
    monkeypatch.setenv("AWORLD_ASYNC_MODE", "sometimes")
    with pytest.raises(ValueError, match="AWORLD_ASYNC_MODE"):
        resolve_effective_async_policy()
    config = AsyncExecutionConfig(
        enabled=True, backend="distributed", enable_live_steering=False,
        sandbox_sharing="isolated", max_concurrent_subtasks=2,
    )
    policy = resolve_effective_async_policy(async_config=config)
    assert policy.enabled and policy.backend == "distributed"
    assert not policy.enable_live_steering
    assert (policy.sandbox_sharing, policy.max_concurrent_subtasks) == ("isolated", 2)
    with pytest.raises(FrozenInstanceError):
        policy.enabled = False
    context = Context()
    bind_effective_async_policy(context, policy)
    assert get_effective_async_policy(context.deep_copy()) == policy


@pytest.mark.parametrize(
    ("raw", "expected"), [(None, None), (False, False), (" YES ", True), ("0", False)]
)
def test_strict_boolean_values(raw, expected):
    assert parse_strict_tri_state_bool(raw, "enable_async") is expected


@pytest.mark.parametrize("value", ["sometimes", 1, [], {}])
def test_strict_boolean_rejects_unsupported_values(value):
    with pytest.raises(ValueError, match="enable_subagent"):
        parse_strict_tri_state_bool(value, "enable_subagent")


def test_declarations_copy_tool_names_and_preserve_tri_state():
    tools = ["terminal"]
    root = make_agent(enable_async=True, tool_names=tools)
    assert root.enable_subagent and root.enable_async is True
    assert root.tool_names == ["terminal", "async_spawn_subagent"]
    assert tools == ["terminal"]
    inherited = AgentConfig(async_config=AsyncExecutionConfig(enabled=True))
    assert make_agent(conf=inherited).enable_async is True
    assert make_agent(conf=inherited, enable_async=False).enable_async is False
    assert make_agent().enable_async is None


def test_decorator_retains_async_declaration(monkeypatch):
    registered = []
    monkeypatch.setattr(LocalAgentRegistry, "register", registered.append)

    @agent(name="decorated", enable_async=True)
    def build():
        return make_agent()

    assert registered[0].enable_async is True
    assert isinstance(build(), Swarm)


@pytest.mark.asyncio
async def test_both_markdown_loaders_validate_tri_state(tmp_path):
    valid = tmp_path / "valid.md"
    valid.write_text("---\nname: helper\nenable_async: ' YES '\nenable_subagent: 'off'\n---\nHelp.")
    invalid = tmp_path / "invalid.md"
    invalid.write_text("---\nname: invalid\nenable_async: sometimes\n---\nInvalid.")
    invalid_delegation = tmp_path / "invalid_delegation.md"
    invalid_delegation.write_text(
        "---\nname: invalid_delegation\nenable_subagent: [true]\n---\nInvalid."
    )
    local = parse_markdown_agent(valid)
    assert local.enable_async is True
    swarm = await local.get_swarm()
    loaded = next(iter(swarm.agents.values()))
    assert loaded.enable_async is True and loaded.enable_subagent
    assert parse_markdown_agent(invalid) is None
    assert parse_markdown_agent(invalid_delegation) is None

    root = make_agent()
    manager = SubagentManager(root, agent_md_search_paths=[str(tmp_path)])
    await asyncio.gather(manager.ensure_candidates_discovered(), manager.ensure_candidates_discovered())
    assert manager.has_available_subagents()
    assert set(manager._available_subagents) == {"helper"}
    candidate = manager._available_subagents["helper"]
    assert candidate.config["enable_async"] is True
    assert candidate.config["enable_subagent"] is False
    assert manager._create_temp_agent("helper", candidate).enable_subagent


@pytest.mark.asyncio
async def test_runtime_schema_opens_for_team_and_drops_background_for_empty_roster(tmp_path):
    root = make_agent(subagent_search_paths=[str(tmp_path)])
    team = TeamSwarm(root, make_agent("helper"))
    context = context_with_policy(team, True)
    await root.async_desc_transform(context)
    assert {"spawn", "spawn_parallel", "spawn_background", "wait_task"} <= local_actions(root)
    assert root.enable_async is None and root.tool_names == []
    assert root.subagent_manager is None

    empty = make_agent("empty", enable_async=True, subagent_search_paths=[str(tmp_path)])
    empty_context = context_with_policy(Swarm(empty), True)
    await empty.async_desc_transform(empty_context)
    assert local_actions(empty) == {"spawn", "spawn_parallel"}
    tool = SpawnSubagentTool(subagent_manager=empty.subagent_manager)
    obs, reward, _, _, info = await tool.do_step([background_action()], context=empty_context)
    assert reward == 0 and info["error"] == "no_available_subagents"
    assert "No subagents available" in obs.content
    assert not tool._background_tasks


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["async_spawn_subagent", "spawn_subagent"])
async def test_sync_denies_background_actions_at_all_dispatch_entries(monkeypatch, tool_name):
    context = Context()
    bind_effective_async_policy(context, EffectiveAsyncPolicy())
    manager = MagicMock()
    manager.spawn = AsyncMock()
    tool = SpawnSubagentTool(subagent_manager=manager)
    monkeypatch.setattr(run_util, "choose_runners", AsyncMock(side_effect=AssertionError("must not dispatch")))
    for action_name in ASYNC_SUBAGENT_ACTIONS:
        action = background_action(tool_name, action_name)
        obs, reward, _, _, info = await tool.do_step([action], context=context)
        assert reward == 0.0 and obs.info == info == {
            "error": "async_mode_disabled", "action": action_name,
        }
        result = await run_util.exec_tool(tool_name, action_name, action.params, "", context)
        assert not result.success and result.answer.info == info

        handler = object.__new__(DefaultToolHandler)
        message = Message(category=Constants.TOOL, payload=[action], headers={"context": context})
        observed = [output async for output in handler._do_handle(message)]
        assert len(observed) == 1
        assert observed[0].payload.action_result[0].tool_call_id == "call-1"
        assert observed[0].payload.info == info
    manager.spawn.assert_not_awaited()


@pytest.mark.asyncio
async def test_exec_tool_passes_bound_async_policy(monkeypatch):
    context = Context()
    policy = EffectiveAsyncPolicy(enabled=True)
    bind_effective_async_policy(context, policy)
    choose = AsyncMock(return_value=["runner"])

    async def execute(*_, **kwargs):
        task = choose.await_args.args[0][0]
        assert get_effective_async_policy(task.context) is policy
        return {task.id: TaskResponse(success=True)}

    monkeypatch.setattr(run_util, "choose_runners", choose)
    monkeypatch.setattr(run_util, "execute_runner", execute)
    assert (await run_util.exec_tool("spawn_subagent", "check_task", {}, "", context)).success


@pytest.mark.asyncio
async def test_exec_tool_checks_team_roster_from_parent_turn(monkeypatch, tmp_path):
    root = make_agent(subagent_search_paths=[str(tmp_path)])
    swarm = TeamSwarm(root, make_agent("helper"))
    context = context_with_policy(swarm, True)
    choose = AsyncMock(return_value=["runner"])
    spawn = AsyncMock(return_value="done")
    monkeypatch.setattr(SubagentManager, "spawn", spawn)

    async def execute(*_, **kwargs):
        task = choose.await_args.args[0][0]
        child = task.context.deep_copy()
        child.set_task(task)
        tool = SpawnSubagentTool()
        call = background_action()
        obs, reward, _, _, info = await tool.do_step([call], context=child)
        assert reward == 1.0, obs.content
        await tool._background_tasks[info["task_id"]]["task"]
        return {task.id: TaskResponse(success=True)}

    monkeypatch.setattr(run_util, "choose_runners", choose)
    monkeypatch.setattr(run_util, "execute_runner", execute)
    action = background_action()
    response = await run_util.exec_tool(
        action.tool_name, action.action_name, action.params, root.id(), context
    )
    assert response.success
    spawn.assert_awaited_once()


@pytest.mark.parametrize("enabled", [None, True])
def test_sync_run_binds_one_shot_policy(monkeypatch, enabled):
    root = make_agent(enable_async=True)
    monkeypatch.setenv("AWORLD_ASYNC_MODE", "local")

    async def run_task(task, **kwargs):
        policy = get_effective_async_policy(task.context)
        assert policy.one_shot_host
        assert policy.enabled is (enabled is True)
        assert policy.drain_before_exit is (enabled is True)
        return {task.id: TaskResponse(success=True)}

    monkeypatch.setattr(Runners, "run_task", run_task)
    assert Runners.sync_run("Hello", agent=root, enable_async=enabled).success


@pytest.mark.asyncio
async def test_one_shot_drain_waits_for_background_work():
    task = Task(context=Context(), timeout=5)
    task.context.set_task(task)
    bind_effective_async_policy(
        task.context, resolve_effective_async_policy(cli_mode="local", one_shot_host=True)
    )
    release = asyncio.Event()
    manager = MagicMock()

    async def complete(**kwargs):
        await release.wait()
        return "finished"

    manager.spawn = AsyncMock(side_effect=complete)
    tool = SpawnSubagentTool(subagent_manager=manager)
    _, reward, _, _, info = await tool.do_step([background_action()], context=task.context)
    assert reward == 1.0
    drain = asyncio.create_task(drain_background_subagents(task))
    await asyncio.sleep(0)
    assert not drain.done()
    release.set()
    await drain
    assert tool._background_tasks[info["task_id"]]["status"] == "completed"


@pytest.mark.asyncio
async def test_async_command_persists_and_overrides_only_current_session(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    store = CliSessionStore(tmp_path)
    store.set_async_mode("active", "off", cwd=str(tmp_path))
    executor = LocalAgentExecutor(
        Swarm(make_agent()), session_id="active", cli_async_mode="on", async_session_store=store
    )
    assert (await executor.resolve_session_async_policy("active")).source == "cli_on"

    command = AsyncCommand()
    context = CommandContext(
        cwd=str(tmp_path), user_args="off", executor=executor, session_id="active",
    )
    assert "effective=off" in await command.execute(context)
    assert CliSessionStore(tmp_path).get_async_mode("active") == "off"
    assert (await executor.resolve_session_async_policy("another")).enabled
    context.user_args = "distributed"
    assert "backend=distributed" in await command.execute(context)

    result = await CommandBridge(plugin_roots=[]).execute(
        text="/async status", cwd=str(tmp_path), session_id="active",
    )
    assert result.handled and result.status == "completed"
    assert "async_mode=distributed" in result.text and "source=session_on" in result.text


@pytest.mark.parametrize("non_interactive", [False, True])
def test_bare_task_routes_to_direct_cli_with_sync_guard(tmp_path, monkeypatch, non_interactive):
    from aworld_cli import main as cli
    from aworld_cli import async_runtime
    from aworld_cli.top_level_commands import run_cmd

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AWORLD_ASYNC_MODE", "local")
    monkeypatch.setattr(run_cmd, "bootstrap_runtime", lambda **kwargs: None)
    monkeypatch.setattr(async_runtime, "hard_exit_direct_run_if_configured", lambda *args, **kwargs: None)
    policies = []

    class Runtime:
        def __init__(self, *, cli_async_mode, one_shot_host, **kwargs):
            self.executor = LocalAgentExecutor(
                Swarm(make_agent(enable_async=True)), cli_async_mode=cli_async_mode,
                one_shot_host=one_shot_host,
            )

        async def _load_agents(self):
            return [SimpleNamespace(name="fixture")]

        def _bind_scheduler_default_agent(self, name):
            pass

        async def _create_executor(self, selected_agent):
            return self.executor

        def _restore_executor_session(self, executor, **kwargs):
            pass

    class Continuous:
        def __init__(self, executor, **kwargs):
            self.executor = executor

        async def run_continuous(self, **kwargs):
            policies.append(await self.executor.resolve_session_async_policy(self.executor.session_id))
            return {"results": [{"success": True}]}

    monkeypatch.setattr(cli, "CliRuntime", Runtime)
    monkeypatch.setattr(cli, "ContinuousExecutor", Continuous)
    argv = ["aworld-cli", "--task", "Hello", "--agent", "fixture"]
    if non_interactive:
        argv.append("--non-interactive")
    for options in ([], ["--async", "distributed"]):
        monkeypatch.setattr("sys.argv", [*argv, *options])
        cli.main()
    guard, enabled = policies
    assert guard.source == "one_shot_sync_guard" and not guard.enabled
    assert enabled.source == "cli_on_one_shot" and enabled.backend == "distributed"
    assert enabled.drain_before_exit
    with pytest.raises(SystemExit) as error:
        cli.build_parser().parse_args([*argv[1:], "--async", "--no-async"])
    assert error.value.code == 2


@pytest.mark.asyncio
async def test_gateway_channel_and_session_isolation_share_local_agent(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = make_agent(
        conf=AgentConfig(
            llm_provider="openai", llm_model_name="gpt-4o", llm_api_key="test",
            ext={"skill_resolver_inputs": {"skills_disabled": True}},
        ),
        tool_names=["async_spawn_subagent"],
        subagent_search_paths=[str(tmp_path / "agents")],
    )
    swarm = TeamSwarm(root, make_agent("helper"))
    shared = LocalAgent(name="shared", swarm=swarm)
    both_rendered = asyncio.Event()
    rendered = {}

    class Executor(LocalAgentExecutor):
        def _resolve_swarm_skills(self, task_input):
            return ()

        async def chat(self, text, **kwargs):
            task = await self._build_task(text)
            task.context.set_task(task)
            await root.async_desc_transform(task.context)
            rendered[text] = get_effective_async_policy(task.context)
            if len(rendered) == 2:
                both_rendered.set()
            await both_rendered.wait()
            return ",".join(sorted(local_actions(root)))

    backend = LocalCliAgentBackend(
        registry_cls=SimpleNamespace(get_agent=lambda _: shared), executor_cls=Executor,
    )
    router = GatewayRouter(
        session_binding=SessionBinding(), agent_resolver=AgentResolver("shared"),
        agent_backend=backend, channels_config=ChannelConfigMap(wechat=WechatChannelConfig(enable_async=True)),
    )

    def inbound(text, conversation_id=None):
        return InboundEnvelope(
            channel="wechat", account_id="a", conversation_id=conversation_id or text, conversation_type="dm",
            sender_id="user", message_id=text, text=text,
        )

    first, second = await asyncio.wait_for(
        asyncio.gather(
            router.handle_inbound(inbound("async"), channel_default_agent_id=None),
            router.handle_inbound(
                inbound("sync"), channel_default_agent_id=None, channel_enable_async=False,
            ),
        ), timeout=30,
    )
    assert "spawn_background" in first.text.split(",")
    assert set(second.text.split(",")) == {"spawn", "spawn_parallel"}
    assert rendered["async"].enabled and not rendered["sync"].enabled
    assert rendered["async"].source == rendered["sync"].source == "channel_config"
    assert root.tool_names == ["async_spawn_subagent"]
    assert root.black_tool_actions == {} and root.enable_async is None

    command = await router.handle_inbound(inbound("/async off", "async"), channel_default_agent_id=None)
    assert "effective=off" in command.text
    follow_up = await router.handle_inbound(inbound("follow up", "async"), channel_default_agent_id=None)
    assert set(follow_up.text.split(",")) == {"spawn", "spawn_parallel"}
    assert rendered["follow up"].source == "session_off"

    context = context_with_policy(swarm, True)
    with temporary_tool_filter(swarm, ["async_spawn_subagent__spawn"]):
        await root.async_desc_transform(context)
        assert local_actions(root) == {"spawn"}
        assert root.tool_names == ["async_spawn_subagent"]
