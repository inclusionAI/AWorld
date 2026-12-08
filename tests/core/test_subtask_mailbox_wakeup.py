"""Verify detached child lifetimes and the three completion delivery paths."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from aworld.agents.llm_agent import Agent
from aworld.config import AgentConfig
from aworld.core.agent.swarm import TeamSwarm
from aworld.core.async_subtask import (
    SessionMailbox,
    SubTaskCompletionEnvelope,
    SubTaskRecord,
    SubTaskRegistry,
    format_subtask_notification,
    persist_subtask_notifications,
    reconcile_mailbox_to_memory,
)
from aworld.core.common import ActionModel, Observation, TaskStatusValue
from aworld.core.context import amni, session_resume
from aworld.core.context.amni.prompt.neurons.task_neuron import TaskHistoryNeuron
from aworld.core.context.session_resume import resolve_checkpoint_scope
from aworld.core.event.base import Message
from aworld.core.memory import MemoryConfig
from aworld.core.task import Task, TaskResponse
from aworld.core.tool.builtin.spawn_subagent_tool import SpawnSubagentTool
from aworld.memory.db.filesystem import FileSystemMemoryStore
from aworld.memory.db.sqlite import SQLiteMemoryStore
from aworld.memory.main import MEMORY_HOLDER, AworldMemory, MemoryFactory
from aworld.memory.models import MemoryAIMessage, MemoryHumanMessage, MemoryToolMessage, MessageMetadata
from aworld.models.model_response import Function, ToolCall
from aworld.output.base import ChunkOutput
from aworld.output.outputs import StreamingOutputs
from aworld.runner import Runners
from aworld_cli.acp.server import AcpExecutorOutputBridge
from aworld_cli.acp.session_store import AcpSessionRecord
from aworld_cli.commands.tasks import TasksCommand
from aworld_cli.core.command_bridge import CommandBridge
from aworld_cli.core.command_system import CommandContext
from aworld_cli.executors.local import LocalAgentExecutor
from aworld_cli.executors.steering_before_llm_hook import SteeringBeforeLlmHook
from aworld_gateway.router import LocalCliAgentBackend


SESSION = "mailbox-test"


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AWORLD_MEMORY_ROOT", str(tmp_path / "memory"))
    monkeypatch.setenv("AWORLD_CLI_SESSION_STORE_ROOT", str(tmp_path))
    monkeypatch.delenv("AWORLD_CONTROL_ROOT", raising=False)
    monkeypatch.setattr(amni, "CONTEXT_MANAGER", None)
    monkeypatch.delitem(MEMORY_HOLDER, "instance", raising=False)
    SubTaskRegistry.reset_for_testing()
    yield tmp_path
    MEMORY_HOLDER.pop("instance", None)
    SubTaskRegistry.reset_for_testing()


def _agent(name):
    return Agent(
        name=name,
        conf=AgentConfig(llm_provider="openai", llm_model_name="gpt-4o", llm_api_key="test"),
    )


def _executor(*, async_mode="local", one_shot_host=False):
    return LocalAgentExecutor(
        TeamSwarm(_agent("root"), _agent("worker")),
        session_id=SESSION, cli_async_mode=async_mode, one_shot_host=one_shot_host,
    )


async def _parent(executor):
    task = await executor._build_task("Parent request")
    task.context.set_task(task)
    return task


async def _tool(tool, context, action, **params):
    observation, reward, _, _, info = await tool.do_step(
        [ActionModel(tool_name="spawn_subagent", action_name=action, params=params)],
        context=context,
    )
    assert reward == 1.0, observation.content
    return info


def _envelope(task_id, *, epoch=1, generation=0):
    return SubTaskCompletionEnvelope(
        envelope_id=f"env_{task_id}_e{epoch}",
        root_session_id=SESSION,
        sub_task_id=task_id,
        sub_session_id=resolve_checkpoint_scope(SESSION, task_id).scope_id,
        subagent_name="worker", status="completed", summary=f"Result for {task_id}",
        session_generation=generation,
    )


def _record(task_id):
    scope = resolve_checkpoint_scope(SESSION, task_id)
    return SubTaskRecord(
        sub_task_id=task_id, root_session_id=SESSION, sub_session_id=scope.scope_id,
        subagent_name="worker", directive="Investigate the input", status="running",
        checkpoint_scope_id=scope.scope_id,
    )


def _metadata(task):
    task_input = task.context.task_input_object
    return MessageMetadata(
        agent_id=task_input.agent_id, agent_name=task_input.metadata["session_root_agent_name"],
        user_id=task.context.user_id, session_id=task.session_id, task_id=task.id,
    )


def _mailbox_entries(memory, session_id=SESSION):
    return [
        item for item in memory.get_all(filters={"session_id": session_id})
        if (item.metadata.get("ext_info") or {}).get("mailbox_envelope_id")
    ]


async def _runner_result(task, **fields):
    response = TaskResponse(**fields)
    if isinstance(task.outputs, StreamingOutputs):
        await task.outputs.mark_completed(response)
    return {task.id: response}


def _before_llm(messages=()):
    return Message(category="agent_hook", sender="llm_model", payload={"messages": list(messages)})


@pytest.mark.asyncio
async def test_detached_child_finishes_after_parent_and_commits_only_child_state(workspace, monkeypatch):
    executor = _executor()
    parent = await _parent(executor)
    parent.timeout = 0.05
    parent.bind_deadline()
    attached = Task(parent_task=parent, timeout=5)
    detached = Task(parent_task=parent, timeout=5, detached_lifetime=True)
    assert attached.deadline_epoch_seconds == parent.deadline_epoch_seconds
    assert detached.deadline_epoch_seconds > parent.deadline_epoch_seconds
    assert detached.to_dict()["detached_lifetime"] is True

    registry = SubTaskRegistry.for_workspace(workspace)
    started, complete = asyncio.Event(), asyncio.Event()
    scope = resolve_checkpoint_scope(SESSION, "isolated")
    parent.context.put("value", {"writer": "parent"})
    parent_head = await parent.context.snapshot(checkpoint_only=True)
    child_tasks = []

    async def run(child, run_conf=None):
        child_tasks.append(child)
        assert child.parent_task is None and child.detached_lifetime
        assert child.session_id == scope.scope_id
        assert child.context.task_input_object.checkpoint_scope == scope
        assert child.context._parent is None
        child.context.put("value", {"writer": "child"})
        started.set()
        await complete.wait()
        await child.outputs.add_output(ChunkOutput(data=SimpleNamespace(content="child chunk")))
        return await _runner_result(child, success=True, answer="Child complete")

    monkeypatch.setattr(Runners, "run_task", run)
    registry.begin_parent_turn(SESSION)
    tool = SpawnSubagentTool()
    await _tool(tool, parent.context, "spawn_background", task_id="isolated", name="worker", directive="Work")
    await asyncio.wait_for(started.wait(), 5)
    assert parent.context.task_state.working_state.kv_store["value"] == {"writer": "parent"}
    running_projection = "\n".join(await TaskHistoryNeuron().format_current_task_info(parent.context))
    assert '<async_subtasks>' in running_projection and 'status="running"' in running_projection

    parent.deadline_epoch_seconds = 0
    parent.request_cancel()
    await registry.end_parent_turn(SESSION)
    assert parent.remaining_seconds() == attached.remaining_seconds() == 0
    assert child_tasks[0].remaining_seconds() > 0
    complete.set()
    handle = registry.get_handle(SESSION, "isolated")
    await asyncio.wait_for(handle.asyncio_task, 5)

    records = json.loads(registry.metadata_file.read_text())
    assert [(item["status"], item["checkpoint_version"]) for item in records] == [("completed", 1)]
    assert not list(registry.tasks_dir.glob(".subtasks.json.*"))
    assert "child chunk" in registry.log_path("isolated").read_text()
    assert 'status="completed"' in registry.render_prompt_projection(SESSION)
    child_head = json.loads((workspace / scope.relative_path / "checkpoint_latest.json").read_text())
    assert child_head["version"] == 1
    assert (await amni.get_context_manager().aget_checkpoint(SESSION)).version == parent_head.version
    assert parent.context.task_state.working_state.kv_store["value"] == {"writer": "parent"}


@pytest.mark.asyncio
async def test_hot_merge_projects_and_persists_one_notification_after_child_exits(workspace, monkeypatch):
    executor = _executor()
    parent = await _parent(executor)
    registry = SubTaskRegistry.for_workspace(workspace)
    wakeup = AsyncMock()
    registry.register_wakeup_handler(SESSION, wakeup)
    release, started = asyncio.Event(), asyncio.Event()

    async def run(child, run_conf=None):
        started.set()
        await release.wait()
        return await _runner_result(child, success=True, answer="Background evidence")

    monkeypatch.setattr(Runners, "run_task", run)
    async with registry.parent_turn(SESSION):
        await _tool(
            SpawnSubagentTool(), parent.context, "spawn_background",
            task_id="hot", name="worker", directive="Find evidence",
        )
        await asyncio.wait_for(started.wait(), 5)
        prepared = _before_llm([{"role": "user", "content": "Parent request"}])
        release.set()
        await asyncio.wait_for(registry.get_handle(SESSION, "hot").asyncio_task, 5)
        hook = SteeringBeforeLlmHook()
        await hook.exec(prepared, parent.context)
        await hook.exec(prepared, parent.context)
        projected = prepared.headers["updated_input"]["messages"]
        assert len(projected) == 2
        assert '<subtask_notification task_id="hot"' in projected[1]["content"]
        assert "Background evidence" in projected[1]["content"]
        assert len(_mailbox_entries(MemoryFactory.instance())) == 1
    assert registry.mailbox.list_deliverable(SESSION, lease_ttl_seconds=0) == []
    assert registry.mailbox.enqueue(_envelope("hot")).delivery_state == "acked"
    wakeup.assert_not_awaited()


@pytest.mark.asyncio
async def test_wakeup_coalesces_at_idle_boundary_and_acks_only_after_parent_commit(workspace, monkeypatch):
    executor = _executor()
    parent = await _parent(executor)
    head = await parent.context.snapshot(checkpoint_only=True)
    registry = SubTaskRegistry.for_workspace(workspace)
    entered, commit = asyncio.Event(), asyncio.Event()
    delivered = []
    emitted = []

    async def run(task, run_conf=None):
        delivered.extend(env.envelope_id for env, _ in task.context._subtask_wakeup_notifications)
        assert task.context.resume_outcome.checkpoint_version == head.version
        assert len(_mailbox_entries(MemoryFactory.instance())) == 2
        entered.set()
        await commit.wait()
        return await _runner_result(task, success=True, answer="Synthesized answer")

    monkeypatch.setattr(Runners, "run_task", run)

    async def wakeup(session_id, envelopes):
        await executor.run_subtask_wakeup(session_id, envelopes, on_answer=emitted.append)

    registry.register_wakeup_handler(SESSION, wakeup)
    registry.put(_record("during-teardown"))
    registry.put(_record("idle"))
    idle = asyncio.Event()

    async def finish_at_idle():
        await idle.wait()
        registry.finish(SESSION, "idle", "completed", result_summary="Second")

    concurrent = asyncio.create_task(finish_at_idle())
    registry.begin_parent_turn(SESSION)
    registry.finish(SESSION, "during-teardown", "completed", result_summary="First")
    assert registry._parents[SESSION].wakeup_task is None
    await registry.end_parent_turn(SESSION)
    idle.set()
    await concurrent
    await asyncio.wait_for(entered.wait(), 5)
    assert delivered == ["env_during-teardown_e1", "env_idle_e1"]
    assert emitted == []
    assert (await amni.get_context_manager().aget_checkpoint(SESSION)).version == head.version
    assert registry.mailbox.enqueue(_envelope("during-teardown")).delivery_state == "leased"
    assert registry.mailbox.enqueue(_envelope("idle")).delivery_state == "leased"
    wakeup_task = registry._parents[SESSION].wakeup_task
    commit.set()
    await asyncio.wait_for(wakeup_task, 5)
    assert emitted == ["Synthesized answer"]
    assert (await amni.get_context_manager().aget_checkpoint(SESSION)).version == head.version + 1
    assert registry.mailbox.enqueue(_envelope("during-teardown")).delivery_state == "acked"
    assert registry.mailbox.enqueue(_envelope("idle")).delivery_state == "acked"


@pytest.mark.asyncio
async def test_failed_wakeup_rolls_back_lease_and_reconciles_without_reinserting(workspace):
    registry = SubTaskRegistry.for_workspace(workspace)
    parent = await _parent(_executor())
    registry.put(_record("retry"))
    metadata = _metadata(parent)
    identity = {
        "session_id": SESSION, "user_id": metadata.user_id, "agent_id": metadata.agent_id,
        "agent_name": metadata.agent_name, "task_id": metadata.task_id,
    }

    async def fail(_session_id, envelopes):
        await persist_subtask_notifications(envelopes, **identity)
        raise RuntimeError("Failure before checkpoint")

    registry.register_wakeup_handler(SESSION, fail)
    registry.finish(SESSION, "retry", "completed")
    await asyncio.wait_for(registry._parents[SESSION].wakeup_task, 5)
    envelope = _envelope("retry")
    assert registry.mailbox.enqueue(envelope).delivery_state == "pending"
    recovered = await reconcile_mailbox_to_memory(workspace, **identity)
    assert [item.envelope_id for item, _ in recovered] == [envelope.envelope_id]
    assert len(_mailbox_entries(MemoryFactory.instance())) == 1
    assert registry.mailbox.enqueue(envelope).delivery_state == "acked"


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["acp", "gateway"])
async def test_streaming_host_can_wake_and_emit_after_the_parent_request_finishes(workspace, monkeypatch, host):
    swarm = TeamSwarm(_agent("root"), _agent("worker"))
    bundle = SimpleNamespace(get_swarm=AsyncMock(return_value=swarm), name="Aworld")
    agent_registry = SimpleNamespace(get_agent=lambda _: bundle)
    release, received = asyncio.Event(), asyncio.Event()
    registry = SubTaskRegistry.for_workspace(workspace)
    delivered = []

    async def run(task, run_conf=None):
        task.context.set_task(task)
        if task.id == "stream-child":
            await release.wait()
            return await _runner_result(task, success=True, answer="Child answer")
        if hasattr(task.context, "_subtask_wakeup_notifications"):
            assert task.context.resume_outcome.checkpoint_version == 1
            assert len(task.context._subtask_wakeup_notifications) == 1
            return await _runner_result(task, success=True, answer="Wake-up answer")
        await _tool(
            SpawnSubagentTool(), task.context, "spawn_background",
            task_id="stream-child", name="worker", directive="Investigate",
        )
        return await _runner_result(task, success=True, answer="Parent answer")

    def emit(answer):
        delivered.append(answer)
        received.set()

    monkeypatch.setattr(Runners, "run_task", run)
    if host == "acp":
        bridge = AcpExecutorOutputBridge(
            registry_cls=agent_registry, cli_mode="local", bootstrap_func=lambda _: {},
        )
        record = AcpSessionRecord("acp-session", SESSION, str(workspace))
        bridge.set_wakeup_output(lambda session_id, answer: emit((session_id, answer)))
        async for _ in bridge.stream_outputs(record=record, prompt_text="Parent request"):
            pass
        expected = [("acp-session", "Wake-up answer")]
    else:
        backend = LocalCliAgentBackend(registry_cls=agent_registry, cli_mode="local")
        backend.register_session_wakeup_callback(SESSION, emit)
        await backend.run(agent_id="Aworld", session_id=SESSION, text="Parent request", on_output=lambda _: None)
        expected = ["Wake-up answer"]

    assert not received.is_set()
    release.set()
    await asyncio.wait_for(registry.get_handle(SESSION, "stream-child").asyncio_task, 5)
    await asyncio.wait_for(received.wait(), 5)
    wakeup = registry._parents[SESSION].wakeup_task
    if wakeup is not None:
        await asyncio.wait_for(wakeup, 5)
    assert delivered == expected
    assert (await amni.get_context_manager().aget_checkpoint(SESSION)).version == 2
    assert registry.mailbox.enqueue(_envelope("stream-child")).delivery_state == "acked"


@pytest.mark.asyncio
@pytest.mark.parametrize("store_class", [FileSystemMemoryStore, SQLiteMemoryStore])
async def test_cold_resume_materializes_mailbox_and_persists_pending_promotion(
    workspace, monkeypatch, store_class,
):
    path = str(workspace / ("cold.db" if store_class is SQLiteMemoryStore else "cold_memory"))
    store = store_class(path)
    MEMORY_HOLDER["instance"] = AworldMemory(store, MemoryConfig())
    executor = _executor(async_mode="off")
    parent = await _parent(executor)
    original_agent_id = executor.swarm.communicate_agent.id()
    store.add(MemoryHumanMessage(content="Parent request", metadata=_metadata(parent)))
    await executor._persist_session_turn(parent, prompt="Parent request", answer="")
    pending = MemoryHumanMessage(content="Queued input", metadata=_metadata(parent), memory_type="pending")
    store.add(pending)
    mailbox = SessionMailbox(workspace)
    envelope = _envelope("cold")
    mailbox.enqueue(envelope)
    mailbox.lease_pending(SESSION, lease_owner="dead_host")
    with mailbox.path_for(SESSION).open("ab") as stream:
        stream.write(b'{"incomplete":')
    # Persist an expired lease without relying on elapsed wall time.
    monkeypatch.setattr("aworld.core.async_subtask.time", SimpleNamespace(time=lambda: 10**12))
    SubTaskRegistry.reset_for_testing()
    amni.CONTEXT_MANAGER = None
    if isinstance(store, SQLiteMemoryStore):
        store.close()
    reopened = store_class(path)
    MEMORY_HOLDER["instance"] = AworldMemory(reopened, MemoryConfig())
    executor = _executor(async_mode="off")
    parent = await _parent(executor)
    root = executor.swarm.communicate_agent
    assert root.id() != original_agent_id
    assert parent.context.resume_outcome.history_source == "memory_store"
    monkeypatch.setattr(root, "custom_system_prompt", AsyncMock(return_value=""))
    monkeypatch.setattr(root, "_add_message_to_memory", AsyncMock())
    try:
        first = await root.async_messages_transform(
            observation=Observation(content="Resume"), message=_before_llm_context(parent),
        )
        second = await root.async_messages_transform(
            observation=Observation(content="Resume"), message=_before_llm_context(parent),
        )
        for messages in (first, second):
            contents = [message["content"] for message in messages]
            assert contents.count("Queued input") == 1
            assert contents.count(format_subtask_notification(envelope)) == 1
        disk = store_class(path)
        try:
            assert disk.get(pending.id).memory_type == "message"
        finally:
            if isinstance(disk, SQLiteMemoryStore):
                disk.close()
        assert len(_mailbox_entries(reopened)) == 1
        assert mailbox.enqueue(envelope).delivery_state == "acked"
    finally:
        if isinstance(reopened, SQLiteMemoryStore):
            reopened.close()


def _before_llm_context(task):
    return Message(category="agent", sender="test", headers={"context": task.context})


@pytest.mark.asyncio
async def test_live_steer_then_interrupt_resume_balances_child_tool_history(workspace, monkeypatch):
    executor = _executor()
    parent = await _parent(executor)
    registry = SubTaskRegistry.for_workspace(workspace)
    child_started, soft_enqueued, soft_applied, interrupt_requested = (
        asyncio.Event(), asyncio.Event(), asyncio.Event(), asyncio.Event()
    )
    hook = SteeringBeforeLlmHook()
    runs = []

    async def run(task, run_conf=None):
        runs.append(task)
        if len(runs) == 1:
            request_pause = task.request_pause

            def pause():
                request_pause()
                interrupt_requested.set()

            task.request_pause = pause
            child_started.set()
            await soft_enqueued.wait()
            message = await hook.exec(_before_llm(), task.context)
            assert message.headers["updated_input"]["messages"] == [
                {"role": "user", "content": "Use the abbreviated format"},
            ]
            call = ToolCall(id="child-call", function=Function(name="inspect", arguments="{}"))
            MemoryFactory.instance().memory_store.add(
                MemoryAIMessage(content="Checking", metadata=_metadata(task), tool_calls=[call]),
            )
            task.context.put("retained", {"found": True})
            soft_applied.set()
            await interrupt_requested.wait()
            return await _runner_result(task, status=TaskStatusValue.INTERRUPTED)
        assert task.input == "Finish using the saved result"
        assert task.context.resume_outcome.status == "restored"
        assert task.context.resume_outcome.checkpoint_version == 1
        assert task.context.task_state.working_state.kv_store["retained"] == {"found": True}
        history = MemoryFactory.instance().get_all(filters={"session_id": task.session_id})
        assert any(isinstance(item, MemoryToolMessage) and item.tool_call_id == "child-call" for item in history)
        return await _runner_result(task, success=True, answer="Resumed result")

    monkeypatch.setattr(Runners, "run_task", run)
    tool = SpawnSubagentTool()
    await _tool(tool, parent.context, "spawn_background", task_id="steer", name="worker", directive="Start")
    await asyncio.wait_for(child_started.wait(), 5)
    await _tool(tool, parent.context, "update_task", task_id="steer", directive="Use the abbreviated format")
    soft_enqueued.set()
    await asyncio.wait_for(soft_applied.wait(), 5)
    await _tool(
        tool, parent.context, "update_task", task_id="steer",
        strategy="interrupt", directive="Finish using the saved result",
    )
    await asyncio.wait_for(registry.get_handle(SESSION, "steer").asyncio_task, 5)
    record = registry.get_record(SESSION, "steer")
    assert (record.run_epoch, record.checkpoint_version, record.status) == (2, 2, "completed")
    assert [env.envelope_id for env in registry.mailbox.list_deliverable(SESSION)] == ["env_steer_e2"]


@pytest.mark.asyncio
async def test_cold_checkpoint_resume_through_tool_and_tasks_command(workspace, monkeypatch):
    executor = _executor()
    initial = await _parent(executor)
    tool = SpawnSubagentTool()

    async def interrupt(task, run_conf=None):
        task.context.put("checkpoint_marker", task.id)
        task.request_pause()
        return await _runner_result(task, status=TaskStatusValue.INTERRUPTED)

    monkeypatch.setattr(Runners, "run_task", interrupt)
    registry = SubTaskRegistry.for_workspace(workspace)
    for task_id in ("tool-resume", "cli-resume"):
        await _tool(tool, initial.context, "spawn_background", task_id=task_id, name="worker", directive="Start")
        await asyncio.wait_for(registry.get_handle(SESSION, task_id).asyncio_task, 5)
        assert registry.get_record(SESSION, task_id).status == "interrupted"

    SubTaskRegistry.reset_for_testing()
    amni.CONTEXT_MANAGER = None
    registry = SubTaskRegistry.for_workspace(workspace)
    executor = _executor()
    parent = await _parent(executor)

    async def run(task, run_conf=None):
        if task.id in {"tool-resume", "cli-resume"}:
            assert task.context.resume_outcome.status == "restored"
            assert task.context.task_state.working_state.kv_store["checkpoint_marker"] == task.id
            assert task.input == "Continue work"
        return await _runner_result(task, success=True, answer="Complete")

    monkeypatch.setattr(Runners, "run_task", run)
    await _tool(
        SpawnSubagentTool(), parent.context, "resume_task",
        task_id="tool-resume", directive="Continue work",
    )
    command = TasksCommand()

    async def tasks(args):
        return await command.execute(CommandContext(
            cwd=str(workspace), user_args=args, executor=executor, session_id=SESSION,
        ))

    assert "Resumed" in await tasks("resume cli-resume Continue work")
    dispatch_id = await executor.background_task_manager.submit_task(
        "root", "Dispatch work", executor.swarm,
    )
    await asyncio.gather(
        executor.background_task_manager.get_task(dispatch_id).asyncio_task,
        *(registry.get_handle(SESSION, task_id).asyncio_task for task_id in ("tool-resume", "cli-resume")),
    )
    listing = await tasks("list")
    assert dispatch_id in listing and "tool-resume" in listing and "cli-resume" in listing
    assert "completed" in await tasks("status cli-resume")
    assert registry.get_record(SESSION, dispatch_id).origin_source == "cli_dispatch"
    assert registry.get_record(SESSION, "cli-resume").checkpoint_version == 2


@pytest.mark.asyncio
async def test_headless_tasks_cancel_closes_child_tool_calls_while_running_or_idle(workspace, monkeypatch):
    parent = await _parent(_executor())
    registry = SubTaskRegistry.for_workspace(workspace)
    child_started = asyncio.Event()

    async def run(task, run_conf=None):
        cancelled = asyncio.Event()
        request_cancel = task.request_cancel

        def cancel():
            request_cancel()
            cancelled.set()

        task.request_cancel = cancel
        call = ToolCall(id=f"call-{task.id}", function=Function(name="inspect", arguments="{}"))
        MemoryFactory.instance().memory_store.add(
            MemoryAIMessage(content="Checking", metadata=_metadata(task), tool_calls=[call]),
        )
        child_started.set()
        await cancelled.wait()
        return await _runner_result(task, status=TaskStatusValue.CANCELLED)

    monkeypatch.setattr(Runners, "run_task", run)
    registry.begin_parent_turn(SESSION)
    for task_id in ("cancel-active", "cancel-idle"):
        child_started.clear()
        await _tool(
            SpawnSubagentTool(), parent.context, "spawn_background",
            task_id=task_id, name="worker", directive="Start",
        )
        await asyncio.wait_for(child_started.wait(), 5)
        result = await CommandBridge().execute(
            text=f"/tasks cancel {task_id} --yes", cwd=str(workspace), session_id=SESSION,
        )
        assert result.handled and "Cancelled" in result.text
        task = registry.get_handle(SESSION, task_id).asyncio_task
        await asyncio.gather(task, return_exceptions=True)
        record = registry.get_record(SESSION, task_id)
        assert (record.status, record.checkpoint_version) == ("cancelled", 1)
        history = MemoryFactory.instance().get_all(filters={"session_id": record.sub_session_id})
        assert any(isinstance(item, MemoryToolMessage) and item.tool_call_id == f"call-{task_id}" for item in history)
        await registry.end_parent_turn(SESSION)


@pytest.mark.asyncio
async def test_cancelling_during_checkpoint_write_keeps_the_committed_child_state(workspace, monkeypatch):
    parent = await _parent(_executor())
    registry = SubTaskRegistry.for_workspace(workspace)
    checkpoint_started, allow_commit = asyncio.Event(), asyncio.Event()
    context_manager = amni.get_context_manager()
    manager_type = type(context_manager)
    save_context = manager_type.save_context

    async def save(manager, context, **kwargs):
        if context.task_id == "committing":
            checkpoint_started.set()
            await allow_commit.wait()
        return await save_context(manager, context, **kwargs)

    async def run(task, run_conf=None):
        task.context.put("child_result", "ready")
        return await _runner_result(task, success=True, answer="Child answer")

    monkeypatch.setattr(manager_type, "save_context", save)
    monkeypatch.setattr(Runners, "run_task", run)
    await _tool(
        SpawnSubagentTool(), parent.context, "spawn_background",
        task_id="committing", name="worker", directive="Save the result",
    )
    await asyncio.wait_for(checkpoint_started.wait(), 5)
    assert registry.request_cancel(SESSION, "committing") is True
    allow_commit.set()
    await asyncio.gather(registry.get_handle(SESSION, "committing").asyncio_task, return_exceptions=True)
    record = registry.get_record(SESSION, "committing")
    assert (record.status, record.checkpoint_version) == ("cancelled", 1)
    scope = resolve_checkpoint_scope(SESSION, "committing")
    checkpoint = await context_manager.aget_checkpoint(scope.scope_id, scope=scope)
    assert checkpoint.version == 1


@pytest.mark.asyncio
async def test_generation_fences_mailbox_and_failed_atomic_update_preserves_record(workspace, monkeypatch):
    registry = SubTaskRegistry.for_workspace(workspace)
    old = _envelope("old", generation=1)
    fresh = _envelope("fresh", generation=2)
    registry.mailbox.enqueue(old)
    registry.mailbox.enqueue(fresh)
    leased = registry.mailbox.lease_pending(SESSION, lease_owner="current", session_generation=2)
    assert [item.envelope_id for item in leased] == [fresh.envelope_id]
    assert registry.mailbox.enqueue(old).delivery_state == "superseded"
    registry.mailbox.ack(SESSION, [fresh.envelope_id], lease_owner="stale")
    assert registry.mailbox.enqueue(fresh).delivery_state == "leased"

    record = _record("atomic")
    registry.put(record)
    original = registry.metadata_file.read_bytes()
    replace_file = session_resume.os.replace

    def fail_replace(source, target):
        if target == registry.metadata_file:
            raise OSError("Interrupted atomic replacement")
        replace_file(source, target)

    monkeypatch.setattr(session_resume.os, "replace", fail_replace)
    with pytest.raises(OSError, match="Interrupted atomic replacement"):
        registry.finish(SESSION, record.sub_task_id, "completed")
    assert registry.metadata_file.read_bytes() == original
    assert registry.get_record(SESSION, record.sub_task_id).status == "running"
