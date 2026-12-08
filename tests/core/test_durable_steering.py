from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from aworld.agents.llm_agent import Agent
from aworld.config import AgentConfig
from aworld.core.agent.swarm import Swarm
from aworld.core.common import TaskStatusValue
from aworld.core.context import amni
from aworld.core.context.session_resume import (
    build_memory_watermark,
    finalize_interrupted_run,
    memory_history_covers_watermark,
    read_session_memory,
    resolve_checkpoint_scope,
)
from aworld.core.event.base import Message
from aworld.core.memory import MemoryConfig
from aworld.core.task import TaskResponse
from aworld.memory.db.filesystem import FileSystemMemoryStore
from aworld.memory.db.sqlite import SQLiteMemoryStore
from aworld.memory.main import MEMORY_HOLDER, AworldMemory, MemoryFactory
from aworld.memory.models import MemoryAIMessage, MemoryHumanMessage, MemoryToolMessage, MessageMetadata
from aworld.models.model_response import Function, ModelResponse, ToolCall
from aworld.output.base import ChunkOutput, MessageOutput, ToolResultOutput
from aworld.output.outputs import StreamingOutputs
from aworld.runner import Runners
from aworld_cli.acp.server import AcpExecutorOutputBridge, AcpStdioServer
from aworld_cli.core.session_store import CliSessionStore
from aworld_cli.executors.local import LocalAgentExecutor
from aworld_cli.executors.steering_before_llm_hook import SteeringBeforeLlmHook
from aworld_cli.steering import STEERING_CAPTURED_ACK, DurableSteeringStore, SteeringCoordinator
from aworld_gateway.router import LocalCliAgentBackend


SESSION = "durable-steering"
STEER_TEXT = "Switch output format to JSON"


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AWORLD_MEMORY_ROOT", str(tmp_path / "memory"))
    monkeypatch.setenv("AWORLD_CLI_SESSION_STORE_ROOT", str(tmp_path))
    monkeypatch.delenv("AWORLD_CONTROL_ROOT", raising=False)
    monkeypatch.delenv("AWORLD_ACP_AGENT", raising=False)
    monkeypatch.setattr(amni, "CONTEXT_MANAGER", None)
    monkeypatch.delitem(MEMORY_HOLDER, "instance", raising=False)
    yield tmp_path
    MEMORY_HOLDER.pop("instance", None)


def _agent():
    return Agent(
        name="root",
        conf=AgentConfig(llm_provider="openai", llm_model_name="gpt-4o", llm_api_key="test"),
    )


def _metadata(task=None):
    return MessageMetadata(
        agent_id=task.context.task_input_object.agent_id if task else "agent",
        agent_name="root",
        session_id=task.session_id if task else SESSION,
        user_id="user",
        task_id=task.id if task else "task",
    )


def _call(call_id):
    return ToolCall(id=call_id, function=Function(name="inspect", arguments="{}"))


def _read_history(metadata):
    return read_session_memory(
        MemoryFactory.instance(), session_id=metadata.session_id,
        user_id=metadata.user_id, agent_ids=[metadata.agent_id],
    )


def _seed_turn(store, metadata, calls):
    store.add(MemoryHumanMessage(content="Initial task", metadata=metadata))
    store.add(MemoryAIMessage(content="Checking", tool_calls=calls, metadata=metadata))
    store.add(MemoryToolMessage(tool_call_id=calls[0].id, content="ok", metadata=metadata))


def _hook_message(messages):
    return Message(
        category="agent_hook", sender="llm_model",
        payload={"messages": messages}, headers={},
    )


@pytest.mark.parametrize("backend", [FileSystemMemoryStore, SQLiteMemoryStore])
def test_human_steering_round_trips_in_message_order(tmp_path, backend):
    store_path = str(tmp_path / ("memory.db" if backend is SQLiteMemoryStore else "memory"))
    store = backend(store_path)
    metadata = _metadata()
    _seed_turn(store, metadata, [_call("call_1")])
    steer = MemoryHumanMessage(content=STEER_TEXT, metadata=metadata, memory_type="message")
    pending = MemoryHumanMessage(content="Later", metadata=metadata, memory_type="pending")
    store.add(steer)
    store.add(pending)
    if isinstance(store, SQLiteMemoryStore):
        store.close()
    reopened = backend(store_path)
    try:
        assert reopened.get(steer.id).memory_type == "message"
        assert reopened.get(pending.id).memory_type == "pending"
        memory = AworldMemory(reopened, MemoryConfig())
        history = memory.get_last_n(
            10, filters={"session_id": SESSION, "task_id": "task", "agent_id": "agent"},
        )
        assert [msg.content for msg in history] == ["Initial task", "Checking", "ok", STEER_TEXT]
    finally:
        if isinstance(reopened, SQLiteMemoryStore):
            reopened.close()


def test_replays_queued_and_committed_records_in_scope_after_restart(tmp_path):
    scope = resolve_checkpoint_scope(SESSION, "child")
    session_id = scope.scope_id
    first = SteeringCoordinator(workspace_path=tmp_path)
    items = [first.enqueue_text(session_id, text) for text in ("First", "Second")]
    path = tmp_path / scope.relative_path / "steering.jsonl"
    with path.open("ab") as stream:
        stream.write(b'{"steer_id": "\xff')

    second = SteeringCoordinator(workspace_path=tmp_path)
    assert second.snapshot(session_id)["pending_count"] == 2
    assert second.snapshot(SESSION)["pending_count"] == 0
    drained = second.drain_for_checkpoint(session_id)
    assert [item.steer_id for item in drained] == [item.steer_id for item in items]
    assert [item.state for item in drained] == ["committed", "committed"]

    third = SteeringCoordinator(workspace_path=tmp_path)
    assert [(item.sequence, item.text) for item in third.drain_for_checkpoint(
        session_id, mark_applied=True,
    )] == [(1, "First"), (2, "Second")]
    fourth = SteeringCoordinator(workspace_path=tmp_path)
    assert fourth.drain_for_checkpoint(session_id) == []
    assert fourth.enqueue_text(session_id, "Third").sequence == 3
    fourth.end_task(session_id, clear_pending=True)
    store = DurableSteeringStore(tmp_path)
    assert [record.state for record in store.load_records(session_id)] == ["applied", "applied", "cancelled"]
    assert store.load_unapplied(session_id) == []


async def test_soft_steer_survives_application_retry_and_cold_resume(workspace, monkeypatch):
    coordinator = SteeringCoordinator(workspace_path=workspace)
    executor = LocalAgentExecutor(Swarm(_agent()), session_id=SESSION)
    executor._base_runtime = SimpleNamespace(_steering=coordinator)
    task = await executor._build_task("Initial task", task_id="first")
    task.context.set_task(task)
    metadata = _metadata(task)
    memory = MemoryFactory.instance()
    _seed_turn(memory.memory_store, metadata, [_call("call_1")])
    coordinator.begin_task(SESSION, task.id)
    item = coordinator.enqueue_text(SESSION, STEER_TEXT)

    # Leave the journal committed to reproduce a crash after the memory write.
    monkeypatch.setattr(coordinator, "mark_applied", lambda *_: None)
    hook = SteeringBeforeLlmHook()
    original = [msg.to_openai_message() for msg in _read_history(metadata)]
    result = await hook.exec(_hook_message(original), task.context)
    assert result.headers["updated_input"]["messages"] == [
        *original, {"role": "user", "content": STEER_TEXT},
    ]
    assert DurableSteeringStore(workspace).load_unapplied(SESSION)[0].state == "committed"

    monkeypatch.delitem(MEMORY_HOLDER, "instance")
    memory = MemoryFactory.instance()
    history = memory.get_last_n(
        10, filters={"session_id": SESSION, "task_id": task.id, "agent_id": metadata.agent_id},
    )
    assert [msg.content for msg in history] == ["Initial task", "Checking", "ok", STEER_TEXT]
    restarted = SteeringCoordinator(workspace_path=workspace)
    task.context._aworld_cli_steering = restarted
    replayed = [msg.to_openai_message() for msg in history]
    retried = await hook.exec(_hook_message(replayed), task.context)
    assert retried.headers["updated_input"]["messages"] == replayed
    assert restarted.consume_terminal_fallback(SESSION) == (None, [], False)
    assert DurableSteeringStore(workspace).load_unapplied(SESSION) == []

    await executor._persist_session_turn(task, prompt="Initial task", answer="Done")
    monkeypatch.setattr(amni, "CONTEXT_MANAGER", None)
    monkeypatch.delitem(MEMORY_HOLDER, "instance")
    cold_executor = LocalAgentExecutor(Swarm(_agent()), session_id=SESSION)
    resumed = await cold_executor._build_task("Follow up", task_id="next")
    assert resumed.context.resume_outcome.history_source == "memory_store"
    history = resumed.context.task_state.working_state.history_messages
    assert [msg.content for msg in history] == ["Initial task", "Checking", "ok", STEER_TEXT, "Done"]
    assert [
        msg for msg in history
        if (msg.metadata.get("ext_info") or {}).get("steer_id") == item.steer_id
    ] == [history[-2]]
    assert history[-2].memory_type == "message"


async def test_session_checkpoint_pauses_only_for_hard_steer_and_honors_plugins():
    executor = object.__new__(LocalAgentExecutor)
    executor.session_id = SESSION
    executor._allow_session_steering_checkpoints = True
    executor._run_plugin_task_hook = AsyncMock(return_value=[])
    steering = SteeringCoordinator()
    executor._base_runtime = SimpleNamespace(_steering=steering)
    steering.begin_task(SESSION, "active")
    steering.enqueue_text(SESSION, STEER_TEXT)
    checkpoint = {"task_id": "active", "checkpoint": "after_tool_result"}
    assert not await executor._should_pause_for_queued_steering_checkpoint(**checkpoint)
    executor._run_plugin_task_hook.assert_awaited_once()
    executor._run_plugin_task_hook.return_value = [(None, SimpleNamespace(action="block_and_continue"))]
    assert await executor._should_pause_for_queued_steering_checkpoint(**checkpoint)

    executor._run_plugin_task_hook.return_value = []
    executor._active_steering_event_sink = lambda _: None
    assert await executor._should_pause_for_queued_steering_checkpoint(**checkpoint)
    executor._active_steering_event_sink = None
    steering.enqueue_text(SESSION, "Stop and continue", strategy="interrupt")
    assert await executor._should_pause_for_queued_steering_checkpoint(**checkpoint)
    executor._run_plugin_task_hook.return_value = [(None, SimpleNamespace(action="deny"))]
    assert not await executor._should_pause_for_queued_steering_checkpoint(**checkpoint)


async def test_epoch_guarded_hard_steer_joins_repairs_and_recovers_checkpoint(workspace):
    executor = LocalAgentExecutor(Swarm(_agent()), session_id=SESSION)
    task = await executor._build_task("Initial task", task_id="active")
    metadata = _metadata(task)
    memory = MemoryFactory.instance().memory_store
    _seed_turn(memory, metadata, [_call("call_1")])
    await executor._persist_session_turn(task, prompt="Initial task", answer="Checking")
    checkpoint_store = CliSessionStore(root=workspace)
    previous = checkpoint_store.get(SESSION).metadata["checkpoint_version"]

    memory.add(MemoryAIMessage(
        content="More work", tool_calls=[_call("gap_1"), _call("gap_2")], metadata=metadata,
    ))
    memory.add(MemoryHumanMessage(content="Follow up", metadata=metadata, memory_type="message"))
    memory.add(MemoryAIMessage(content="Checking again", tool_calls=[_call("last")], metadata=metadata))
    producer_started = asyncio.Event()
    producer_stopped = asyncio.Event()

    async def produce():
        producer_started.set()
        try:
            await asyncio.Future()
        finally:
            await asyncio.sleep(0)
            producer_stopped.set()

    producer = asyncio.create_task(produce())
    await producer_started.wait()
    outputs = SimpleNamespace(_run_impl_task=producer)
    steering = SteeringCoordinator(workspace_path=workspace)
    epoch = task.context.task_epoch
    steering.begin_task(SESSION, task.id, run_id="active-run", task_epoch=epoch, on_interrupt=task.request_pause)
    steering.begin_task(SESSION, task.id)
    assert not steering.request_interrupt(SESSION, target_task_id="previous")
    assert not steering.request_interrupt(SESSION, target_run_id="previous")
    assert not steering.request_interrupt(SESSION, target_task_epoch=epoch - 1)
    assert task.task_status != TaskStatusValue.INTERRUPTED
    steering.enqueue_text(SESSION, "Stop", strategy="interrupt")
    assert task.task_status == TaskStatusValue.INTERRUPTED

    assert await finalize_interrupted_run(task, outputs, join_timeout=0) == ["gap_1", "gap_2", "last"]
    assert producer.done() and producer_stopped.is_set()
    assert await finalize_interrupted_run(task, outputs) == []
    history = _read_history(metadata)
    synthetic = [
        msg for msg in history
        if isinstance(msg, MemoryToolMessage) and msg.metadata["ext_info"].get("synthetic_interrupt_closure")
    ]
    assert [msg.tool_call_id for msg in synthetic] == ["gap_1", "gap_2", "last"]
    assert all(msg.status == "error" and json.loads(msg.content)["status"] == "interrupted" for msg in synthetic)
    assert memory_history_covers_watermark(history, build_memory_watermark(history))

    await executor._persist_session_turn(
        task, prompt="Initial task", answer="", record_turn=False, record_transcript=False,
    )
    assert checkpoint_store.get(SESSION).metadata["checkpoint_version"] == previous + 1
    resumed = await executor._build_task("Continue", task_id="next")
    assert resumed.context.resume_outcome.history_source == "memory_store"
    assert resumed.context.resume_outcome.checkpoint_version == previous + 1
    assert [
        msg.tool_call_id for msg in resumed.context.task_state.working_state.history_messages
        if isinstance(msg, MemoryToolMessage)
    ] == ["call_1", "gap_1", "gap_2", "last"]


@pytest.mark.parametrize(
    ("transport", "strategy"),
    [
        ("gateway", "enqueue"), ("gateway", "interrupt"),
        ("acp", "enqueue"), ("acp", "interrupt"), ("acp", "cancel"),
    ],
)
async def test_streaming_steering_settles_before_starting_follow_up(workspace, monkeypatch, transport, strategy):
    class AgentDefinition:
        async def get_swarm(self, _context):
            return Swarm(_agent())

    class Registry:
        @staticmethod
        def get_agent(_agent_id):
            return AgentDefinition()

        @staticmethod
        def list_agents():
            return [AgentDefinition()]

    first_chunk_seen = asyncio.Event()
    release = asyncio.Event()
    tasks = []
    producers = []
    first_finished_naturally = False

    def run_task(*, task):
        if producers:
            assert producers[-1].done()
        tasks.append(task)
        first_run = len(tasks) == 1
        outputs = StreamingOutputs(input=task.input, usage={}, is_complete=False)
        metadata = _metadata(task)
        call_1, call_2 = _call("call_1"), _call("call_2")

        async def produce():
            nonlocal first_finished_naturally
            store = MemoryFactory.instance().memory_store
            if first_run and strategy != "enqueue":
                _seed_turn(store, metadata, [call_1, call_2])
            else:
                store.add(MemoryHumanMessage(content=task.input, metadata=metadata))
            if first_run:
                await outputs.add_output(ChunkOutput(
                    data=ModelResponse(id="first", model="test", content="first chunk"),
                ))
                while not release.is_set() and task.task_status != TaskStatusValue.INTERRUPTED:
                    await asyncio.sleep(0.001)
                if task.task_status == TaskStatusValue.INTERRUPTED:
                    if transport == "gateway":
                        await outputs.add_output(ToolResultOutput(
                            tool_name="inspect", data="ok", origin_tool_call=call_1,
                        ))
                    await outputs.mark_completed(TaskResponse(status=TaskStatusValue.INTERRUPTED))
                    return
                first_finished_naturally = True
                answer = "first complete"
            else:
                answer = "follow-up answer"
            store.add(MemoryAIMessage(content=answer, metadata=metadata))
            await outputs.add_output(MessageOutput(
                source=ModelResponse(id=answer, model="test", content=answer),
            ))
            await outputs.mark_completed(TaskResponse(success=True, answer=answer))

        outputs._run_impl_task = asyncio.create_task(produce())
        producers.append(outputs._run_impl_task)
        return outputs

    monkeypatch.setattr(Runners, "streamed_run_task", run_task)
    if transport == "gateway":
        backend = LocalCliAgentBackend(registry_cls=Registry)

        def observe(output):
            if isinstance(output, ChunkOutput):
                first_chunk_seen.set()

        session_id = SESSION
        active = asyncio.create_task(backend.run(
            agent_id="root", session_id=session_id, text="Initial task", on_output=observe,
        ))
    else:
        bridge = AcpExecutorOutputBridge(
            registry_cls=Registry, init_agents_func=lambda *_: None,
            bootstrap_func=lambda _: {}, bootstrap_base_dir=workspace,
        )
        server = AcpStdioServer(output_bridge=bridge)

        async def observe(message):
            update = message.get("params", {}).get("update", {})
            if update.get("content") == {"text": "first chunk"}:
                first_chunk_seen.set()

        monkeypatch.setattr(server, "_write_message", observe)
        session = server._handle_new_session({"cwd": str(workspace), "mcpServers": []})
        acp_id = session["sessionId"]
        session_id = server._session_store.get(acp_id).aworld_session_id
        active = asyncio.create_task(server._handle_prompt(1, {"sessionId": acp_id, "prompt": "Initial task"}))

    try:
        await asyncio.wait_for(first_chunk_seen.wait(), timeout=5)
        first = tasks[0]
        if transport == "gateway":
            if strategy == "interrupt":
                assert not backend.interrupt_session(session_id, text="stale", target_run_id="previous")
                assert not backend.interrupt_session(session_id, text="stale", target_task_epoch=first.context.task_epoch - 1)
                assert backend.interrupt_session(
                    session_id, text=STEER_TEXT, target_task_id=first.id,
                    target_run_id=first.id, target_task_epoch=first.context.task_epoch,
                )
            else:
                assert await backend.run(
                    agent_id="root", session_id=session_id, text=STEER_TEXT, on_output=observe,
                ) == STEERING_CAPTURED_ACK
        elif strategy == "cancel":
            assert (await server._handle_cancel(2, {"sessionId": acp_id}))["result"]["status"] == "cancelled"
        else:
            prompt = {"sessionId": acp_id, "prompt": STEER_TEXT}
            if strategy == "interrupt":
                prompt["steeringStrategy"] = "interrupt"
            assert (await server._handle_prompt(2, prompt))["result"]["status"] == "queued"

        if strategy == "enqueue":
            assert tasks[0].task_status != TaskStatusValue.INTERRUPTED
            assert not producers[0].done()
            release.set()
        else:
            assert tasks[0].task_status == TaskStatusValue.INTERRUPTED
        result = await asyncio.wait_for(active, timeout=5)
    finally:
        release.set()
        if not active.done():
            active.cancel()
            await asyncio.gather(active, return_exceptions=True)

    cancelled = strategy == "cancel"
    assert first_finished_naturally == (strategy == "enqueue")
    if transport == "gateway":
        assert result == "follow-up answer"
    else:
        assert result["result"]["status"] == ("cancelled" if cancelled else "completed")
    assert len(tasks) == (1 if cancelled else 2)
    assert all(producer.done() for producer in producers)
    history = _read_history(_metadata(tasks[0]))
    if strategy != "enqueue":
        synthetic = next(
            msg for msg in history
            if isinstance(msg, MemoryToolMessage) and msg.tool_call_id == "call_2"
        )
        assert synthetic.status == "error"
        assert synthetic.metadata["ext_info"]["synthetic_interrupt_closure"] is True
        assert memory_history_covers_watermark(history, build_memory_watermark(history))
    if not cancelled:
        assert STEER_TEXT in tasks[1].input
        assert tasks[1].context.resume_outcome.checkpoint_version == 1
        assert tasks[1].context.resume_outcome.history_source == "memory_store"
        assert DurableSteeringStore(workspace).load_unapplied(session_id) == []
    record = CliSessionStore(root=workspace).get(session_id)
    assert record.metadata["checkpoint_version"] == (1 if cancelled else 2)
