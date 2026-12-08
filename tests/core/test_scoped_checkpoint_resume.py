from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from aworld.agents.llm_agent import Agent
from aworld.checkpoint import CheckpointMetadata, create_checkpoint
from aworld.config import AgentConfig
from aworld.core.agent.swarm import Swarm
from aworld.core.common import Observation
from aworld.core.context import session_resume
from aworld.core.context.amni import ApplicationContext, TaskInput
from aworld.core.context.amni.checkpoint.workspace import WorkspaceCheckpointRepository
from aworld.core.context.amni.config import AmniConfigFactory
from aworld.core.context.session_resume import (
    CheckpointSerializationError,
    CheckpointVersionConflictError,
)
from aworld.core.context.work_progress import retain_work_progress
from aworld.core.event.base import Message
from aworld.memory.main import MEMORY_HOLDER, MemoryFactory
from aworld.memory.models import (
    MemoryAIMessage,
    MemoryHumanMessage,
    MemoryToolMessage,
    MessageMetadata,
)
from aworld.models.model_response import Function, ToolCall
from aworld_cli.acp.session_store import AcpSessionStore
from aworld_cli.core.session_store import CliSessionStore
from aworld_cli.core.session_transcript import CliSessionTranscript
from aworld_cli.executors.local import LocalAgentExecutor
from aworld_gateway.router import LocalCliAgentBackend

SESSION = "scoped_session"


@pytest.fixture
def isolated_session(tmp_path, monkeypatch):
    from aworld.core.context import amni

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AWORLD_MEMORY_ROOT", str(tmp_path / "memory"))
    monkeypatch.setenv("AWORLD_CLI_SESSION_STORE_ROOT", str(tmp_path))
    monkeypatch.delenv("AWORLD_CONTROL_ROOT", raising=False)
    monkeypatch.setattr(amni, "CONTEXT_MANAGER", None)
    monkeypatch.delitem(MEMORY_HOLDER, "instance", raising=False)
    return tmp_path


def _agent():
    return Agent(
        name="root",
        conf=AgentConfig(
            llm_provider="openai", llm_model_name="gpt-4o", llm_api_key="test",
        ),
    )


def _executor(agent):
    return LocalAgentExecutor(swarm=Swarm(agent), session_id=SESSION)


def _task_input(task_id):
    return TaskInput(session_id=SESSION, task_id=task_id, task_content=task_id)


@pytest.mark.asyncio
async def test_checkpoint_restores_host_config_without_deleting_head(isolated_session):
    context = await ApplicationContext.from_input(_task_input("first"))
    context.put("persisted_value", {"answer": 42})
    checkpoint = await context.snapshot(checkpoint_only=True)
    head = isolated_session / ".aworld" / "workspaces" / SESSION / "checkpoint_latest.json"
    original = head.read_bytes()

    config = AmniConfigFactory.create()
    config.env_config.working_dir_base_path = str(isolated_session / "host-files")
    for task_id in ("second", "third"):
        resumed = await ApplicationContext.from_input(
            _task_input(task_id), workspace=context.workspace,
            context_config=config, use_checkpoint=True,
        )
        assert resumed.resume_outcome.status == "restored"
        assert resumed.resume_outcome.checkpoint_version == checkpoint.version
        assert resumed.resume_outcome.source_task_id == "first"
        assert resumed.task_id == task_id
        assert resumed.get_config() is config
        assert resumed.workspace is context.workspace
        assert Path(resumed.get_working_dir_path()) == isolated_session / "host-files" / SESSION / "files"
        assert resumed.task_state.working_state.kv_store["persisted_value"] == {"answer": 42}
        assert head.read_bytes() == original


@pytest.mark.asyncio
async def test_parent_and_subtask_heads_are_isolated_and_versions_are_exclusive(isolated_session):
    parent = await ApplicationContext.from_input(_task_input("parent"))
    first = await parent.build_sub_context("first child", "child-a", task_type="background")
    second = await parent.build_sub_task_context(
        _task_input("child-b"), task_type="background"
    )
    assert first.task_input_object.checkpoint_scope_id == f"{SESSION}__sub__child-a"
    assert second.task_input_object.checkpoint_scope_id == f"{SESSION}__sub__child-b"
    await asyncio.gather(*[
        context.snapshot(checkpoint_only=True) for context in (parent, first, second)
    ])

    base = isolated_session / ".aworld" / "workspaces"
    repo = WorkspaceCheckpointRepository(storage_root=base)
    assert repo.get_by_session(SESSION).metadata.task_id == "parent"
    for child in (first, second):
        path = base / SESSION / "subtasks" / child.task_id / "checkpoint_latest.json"
        assert json.loads(path.read_text())["metadata"]["checkpoint_scope_id"] == child.task_input_object.checkpoint_scope_id
        assert repo.get_by_session(child.task_input_object.checkpoint_scope_id).metadata.task_id == child.task_id

    same_version = [
        create_checkpoint({"writer": i}, CheckpointMetadata(session_id=SESSION), version=2)
        for i in range(2)
    ]
    results = await asyncio.gather(*(repo.aput(checkpoint) for checkpoint in same_version), return_exceptions=True)
    assert results.count(None) == 1
    assert sum(isinstance(result, CheckpointVersionConflictError) for result in results) == 1
    assert repo.get_by_session(SESSION).version == 2
    for _ in range(3):
        await parent.snapshot(checkpoint_only=True)
    assert sorted(checkpoint.version for checkpoint in repo.list({"checkpoint_scope_id": SESSION})) == [3, 4, 5]


@pytest.mark.asyncio
async def test_serialization_and_failed_head_replacement_leave_previous_commit(isolated_session, monkeypatch):
    context = await ApplicationContext.from_input(_task_input("task"))
    await context.snapshot(checkpoint_only=True)
    base = isolated_session / ".aworld" / "workspaces" / SESSION
    head = base / "checkpoint_latest.json"
    original = head.read_bytes()
    context.put("unserializable", object())
    with pytest.raises(CheckpointSerializationError):
        await context.snapshot(checkpoint_only=True)
    context.task_state.working_state.kv_store.pop("unserializable")
    assert head.read_bytes() == original
    assert not (base / "checkpoint_2.json").exists()

    replace_file = os.replace

    def fail_head_replace(source, target):
        if target == head:
            Path(source).write_text('{"partial":', encoding="utf-8")
            raise OSError("simulated failure replacing checkpoint head")
        replace_file(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(session_resume.os, "replace", fail_head_replace)
        with pytest.raises(OSError, match="simulated failure"):
            await context.snapshot(checkpoint_only=True)
    assert head.read_bytes() == original
    assert not list(base.glob(".*.tmp"))
    assert (await context.snapshot(checkpoint_only=True)).version == 2
    assert json.loads(head.read_text())["version"] == 2

    head.write_text('{"partial":', encoding="utf-8")
    resumed = await ApplicationContext.from_input(_task_input("after_corruption"), use_checkpoint=True)
    assert resumed.resume_outcome.status == "invalid"
    assert resumed.task_id == "after_corruption"
    assert (await resumed.snapshot(checkpoint_only=True)).version == 3


def _child(mode, root):
    env = {
        **os.environ,
        "AWORLD_MEMORY_ROOT": str(root / "memory"),
        "AWORLD_CLI_SESSION_STORE_ROOT": str(root),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    env.pop("AWORLD_CONTROL_ROOT", None)
    script = Path(__file__).resolve()
    checkout = script.parents[2]
    env["PYTHONPATH"] = os.pathsep.join([str(checkout), str(checkout / "aworld-cli" / "src")])
    result = subprocess.run(
        [sys.executable, str(script), mode],
        cwd=root, env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout.splitlines()[-1])


async def _cold_process(mode):
    agent = _agent()
    executor = _executor(agent)
    if mode == "write":
        task = await executor._build_task("请继续准备报告", task_id="before-restart")
        context = task.context
        context.put("durable_work", {"rows": [1, 2]})
        await context.build_sub_context("review the draft", "review", task_type="background")
        retain_work_progress(context, agent.id(), plan="Check and submit the report")
        metadata = MessageMetadata(
            session_id=SESSION, task_id=task.id, user_id="user", agent_id=agent.id(), agent_name=agent.name(),
        )
        call = ToolCall(id="call-report", function=Function(name="read_report", arguments="{}"))
        memory = MemoryFactory.instance()
        for item in (
            MemoryHumanMessage(content="请继续准备报告", metadata=metadata),
            MemoryAIMessage(content="", tool_calls=[call], metadata=metadata),
            MemoryToolMessage(tool_call_id=call.id, content="Two report rows", metadata=metadata),
            MemoryAIMessage(content="Report ready", metadata=metadata),
        ):
            await memory.add(item)
        await executor._persist_session_turn(task, prompt="请继续准备报告", answer="Report ready")
        print(json.dumps({"agent_id": agent.id(), "epoch": context.task_epoch}))
        return

    task = await executor._build_task("提交报告", task_id="after-restart")
    context = task.context
    # Exercise the real model-message projection without starting a provider or event bus.
    agent.custom_system_prompt = AsyncMock(return_value="")
    agent._add_message_to_memory = AsyncMock()
    messages = await agent.async_messages_transform(
        observation=Observation(content="提交报告"), message=Message(headers={"context": context}),
    )
    outcome = context.resume_outcome
    state = retain_work_progress(context, agent.id())
    print(json.dumps({
        "agent_id": agent.id(),
        "stable_agent_id": context.task_input_object.agent_id,
        "status": outcome.status,
        "history_source": outcome.history_source,
        "source_epoch": outcome.source_task_epoch,
        "messages": messages,
        "text_replay": [item.model_dump() for item in context.task_input_object.messages],
        "durable_work": context.task_state.working_state.kv_store["durable_work"],
        "children": [item.task_id for item in context.sub_task_list],
        "plan": state["current_plan"],
        "scope": state["scope"],
        "carried_from": state["carried_from"],
    }))


def test_cold_process_restores_work_and_structured_tool_history(isolated_session):
    before = _child("write", isolated_session)
    after = _child("read", isolated_session)

    assert after["agent_id"] != before["agent_id"]
    assert after["stable_agent_id"] == before["agent_id"]
    assert after["status"] == "restored"
    assert after["history_source"] == "memory_store"
    assert after["source_epoch"] == before["epoch"]
    assert after["text_replay"] == []
    assert after["durable_work"] == {"rows": [1, 2]}
    assert after["children"] == ["review"]
    assert "Check and submit the report" in json.dumps(after["plan"])
    assert after["scope"]["task_id"] == "after-restart"
    assert after["carried_from"]["task_id"] == "before-restart"
    messages = after["messages"]
    assert [message["role"] for message in messages] == ["user", "assistant", "tool", "assistant"]
    assert messages[1]["tool_calls"][0]["id"] == "call-report"
    assert messages[2]["tool_call_id"] == "call-report"
    assert messages[2]["content"][0]["text"] == "Two report rows"
    metadata = CliSessionStore(root=isolated_session).get(SESSION).metadata
    assert metadata["agent_ids_by_name"] == {"root": before["agent_id"]}
    assert metadata["memory_locator"]["path"] == str(isolated_session / "memory")
    assert metadata["memory_watermark"]["message_count"] == 4


@pytest.mark.asyncio
async def test_empty_memory_falls_back_with_both_occurrences_of_same_text(isolated_session):
    executor = _executor(_agent())
    for index in range(2):
        task = await executor._build_task("继续", task_id=f"turn-{index}")
        await executor._persist_session_turn(task, prompt="继续", answer=f"回答 {index}")
    transcript = CliSessionTranscript(root=isolated_session)
    events = transcript._read_transcript_events(SESSION)
    assert [item["seq"] for item in events] == [1, 2, 3, 4]
    (isolated_session / "memory" / "sessions" / f"{SESSION}.jsonl").unlink()

    next_executor = _executor(_agent())
    resumed = await next_executor._build_task("继续上次的任务", task_id="fallback")
    assert resumed.context.resume_outcome.status == "restored"
    assert resumed.context.resume_outcome.history_source == "transcript_fallback"
    assert "watermark" in resumed.context.resume_outcome.warning
    assert [item.content for item in resumed.context.task_input_object.messages if item.role == "user"] == ["继续", "继续"]
    assert resumed.context.task_state.working_state.history_messages == []
    await next_executor._persist_session_turn(resumed, prompt="继续上次的任务", answer="已继续")
    following = await next_executor._build_task("检查结果", task_id="after-fallback")
    assert following.context.resume_outcome.history_source == "transcript_fallback"
    assert [item.content for item in following.context.task_input_object.messages if item.role == "user"] == [
        "继续", "继续", "继续上次的任务",
    ]


def test_session_store_merges_concurrent_turns_and_metadata(isolated_session):
    one = CliSessionStore(root=isolated_session)
    two = CliSessionStore(root=isolated_session)
    one.ensure_session(session_id=SESSION, cwd=str(isolated_session), agent_name="root")
    stale = one.get(SESSION)
    stale.metadata.update(checkpoint_version=1, custom_field="preserved")

    def record(store, task_id):
        return store.record_turn(
            session_id=SESSION, cwd=str(isolated_session), agent_name="root", mode="interactive",
            prompt=task_id, task_id=task_id, source_type=None, source_location=None,
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = [
            pool.submit(record, one, "turn-one"),
            pool.submit(record, two, "turn-two"),
            pool.submit(one.set_async_mode, SESSION, "local", cwd=str(isolated_session)),
            pool.submit(two.patch_session_metadata, SESSION, checkpoint_version=3),
        ]
        for job in jobs:
            job.result()
    one.upsert_session(stale)
    record = CliSessionStore(root=isolated_session).get(SESSION)
    assert record.turn_count == 2
    assert record.metadata == {
        "async_mode": "local", "checkpoint_version": 3, "custom_field": "preserved",
    }


def test_acp_session_mapping_survives_server_recreation(isolated_session):
    storage = isolated_session / "acp-sessions"
    original = AcpSessionStore(storage).create_session(str(isolated_session), [])

    resumed = AcpSessionStore(storage).get(original.acp_session_id)

    assert resumed == original


@pytest.mark.asyncio
async def test_gateway_streaming_executor_resumes_context_across_turns(isolated_session, monkeypatch):
    from aworld_gateway import router

    class LocalAgent:
        async def get_swarm(self, _context):
            return Swarm(_agent())

    class Registry:
        @staticmethod
        def get_agent(_agent_id):
            return LocalAgent()

    seen = []
    executors = []

    class Executor(LocalAgentExecutor):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            executors.append(self)

    class Outputs:
        is_complete = True

        def __init__(self, task):
            self.task = task

        async def stream_events(self):
            context = self.task.context
            value = context.task_state.working_state.kv_store.get("gateway_counter", 0)
            seen.append((value, context.resume_outcome.status, context.resume_outcome.history_source))
            context.put("gateway_counter", value + 1)
            yield SimpleNamespace(output_type=lambda: "message", response=f"answer {value + 1}")

    monkeypatch.setattr(router.Runners, "streamed_run_task", lambda *, task: Outputs(task))
    backend = LocalCliAgentBackend(registry_cls=Registry, executor_cls=Executor)
    on_output = lambda output: None
    assert await backend.run(agent_id="root", session_id=SESSION, text="one", on_output=on_output) == "answer 1"
    assert await backend.run(agent_id="root", session_id=SESSION, text="two", on_output=on_output) == "answer 2"
    assert len(executors) == 2
    assert seen == [(0, "missing", None), (1, "restored", "memory_store")]
    assert executors[1]._context_checkpoint_restored_for_task
    record = CliSessionStore(root=isolated_session).get(SESSION)
    assert record.turn_count == 2
    assert record.metadata["checkpoint_version"] == 2


if __name__ == "__main__":
    asyncio.run(_cold_process(sys.argv[1]))
