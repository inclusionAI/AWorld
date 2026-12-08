"""Verify distributed task delivery, fencing and sandbox ownership."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from aworld.checkpoint import CheckpointMetadata, create_checkpoint
from aworld.core.async_policy import EffectiveAsyncPolicy, bind_effective_async_policy
from aworld.core.async_subtask import SubTaskCompletionEnvelope, SubTaskRegistry
from aworld.core.common import ActionModel
from aworld.core.context.session_resume import CheckpointVersionConflictError
from aworld.core.distributed_async import (
    DistributedAsyncRuntime,
    DistributedCheckpointRepository,
    DistributedSessionMailbox,
    DistributedSubTaskSpec,
    DistributedSubTaskWorker,
    InMemoryRedisStreamEmulator,
    RedisSteeringStore,
    RedisStreamOutputBus,
    StaleFencingTokenError,
    configure_distributed_async_runtime,
)
from aworld.core.event.base import Message
from aworld.core.task import Task, TaskResponse
from aworld.core.tool.builtin.spawn_subagent_tool import SpawnSubagentTool
from aworld.runners.event_runner import AgentFactory, TaskEventRunner
from aworld.sandbox import DockerSandbox, Sandbox, SandboxLeaseBusyError, SandboxLeaseManager, attach_sandbox
from aworld.sandbox.runtime import SandboxManager
from aworld_cli.steering import SteeringCoordinator


@dataclass
class Clock:
    epoch: float = 10

    def __call__(self) -> float:
        return self.epoch


class AckRecordingBackend(InMemoryRedisStreamEmulator):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.acks = []

    async def xack(self, stream, group, *entry_ids):
        self.acks.append((stream, group, entry_ids))
        return await super().xack(stream, group, *entry_ids)


def _spec(task_id="child", **kwargs):
    return DistributedSubTaskSpec(task_id, "root", f"root__sub__{task_id}", "worker", "run", **kwargs)


def _envelope(spec, summary="complete"):
    return SubTaskCompletionEnvelope(
        envelope_id=f"env_{spec.sub_task_id}_e{spec.run_epoch}", root_session_id=spec.root_session_id,
        sub_task_id=spec.sub_task_id, sub_session_id=spec.sub_session_id, subagent_name=spec.subagent_name,
        status="completed", summary=summary, session_generation=spec.session_generation,
    )


@pytest.mark.asyncio
async def test_worker_takeover_fences_zombie_and_acks_after_checkpoint_and_mailbox(monkeypatch):
    clock = Clock()
    backend = AckRecordingBackend(clock=clock)
    repo = DistributedCheckpointRepository(backend)
    leases = SandboxLeaseManager(backend, clock=clock, default_ttl_seconds=5)
    mailbox = DistributedSessionMailbox(backend)
    pod1, pod2 = (DistributedSubTaskWorker(backend, mailbox) for _ in range(2))
    spec = _spec(sandbox_id="sbx-1")
    entry_id = await pod1.enqueue_spec(spec)
    entered, revive = asyncio.Event(), asyncio.Event()

    async def first(spec, token):
        assert token == 1
        entered.set()
        await revive.wait()
        with pytest.raises(StaleFencingTokenError):
            await leases.renew("sbx-1", owner_id="pod-1", fencing_token=token)
        with pytest.raises(StaleFencingTokenError):
            await repo.aput(
                create_checkpoint({"worker": 1}, CheckpointMetadata(session_id=spec.sub_session_id)),
                auto_version=True, fencing_token=token,
            )
        return _envelope(spec, "stale completion")

    async def second(spec, token):
        assert token == 2
        await repo.aput(
            create_checkpoint({"worker": 2}, CheckpointMetadata(session_id=spec.sub_session_id)),
            expected_version=0, fencing_token=token,
        )
        assert backend.acks == []
        return _envelope(spec)

    original_ack = backend.xack

    async def verify_before_ack(stream, group, *ids):
        if stream == pod2.queue:
            assert (await repo.aget_by_session(spec.sub_session_id)).values == {"worker": 2}
            assert len(await backend.xread("mailbox:root")) == 1
            assert await backend.get("sandbox:lease:sbx-1") is None
        return await original_ack(stream, group, *ids)

    monkeypatch.setattr(backend, "xack", verify_before_ack)
    stalled = asyncio.create_task(pod1.process_next(worker_id="pod-1", executor_fn=first, lease_manager=leases))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert backend.acks == []
        with pytest.raises(SandboxLeaseBusyError):
            await leases.acquire("sbx-1", owner_id="pod-2")

        clock.epoch += 6
        result = await pod2.process_next(
            worker_id="pod-2", executor_fn=second, lease_manager=leases, min_idle_ms=1000,
        )
        assert result["status"] == "completed"
        assert backend.acks == [(pod2.queue, pod2.group, (entry_id,))]
        revive.set()
        assert (await stalled)["status"] == "stale"
    finally:
        if not stalled.done():
            stalled.cancel()
            await asyncio.gather(stalled, return_exceptions=True)

    assert (await repo.aget_by_session(spec.sub_session_id)).version == 1
    await mailbox.publish_envelope(_envelope(spec, "duplicate"))
    claimed = await mailbox.claim_envelopes("root", consumer_id="parent")
    assert [item.summary for _, item in claimed] == ["complete"]
    assert len(backend.acks) == 1
    await mailbox.ack_envelopes("root", [claimed[0][0]])
    assert await mailbox.claim_envelopes("root", consumer_id="parent", min_idle_ms=0) == []


@pytest.mark.asyncio
async def test_poison_subtask_moves_to_dlq_and_healthy_task_runs_next():
    clock = Clock()
    backend = AckRecordingBackend(clock=clock)
    worker = DistributedSubTaskWorker(backend)
    poison = await worker.enqueue_spec(_spec("poison"))
    healthy = await worker.enqueue_spec(_spec("healthy"))
    attempts = []

    async def execute(spec, token):
        assert token is None
        attempts.append(spec.sub_task_id)
        if spec.sub_task_id == "poison":
            raise RuntimeError("poison message")
        return _envelope(spec)

    statuses = []
    for _ in range(4):
        result = await worker.process_next(worker_id="worker", executor_fn=execute, min_idle_ms=10)
        statuses.append(result["status"])
        clock.epoch += 1

    assert attempts == ["poison", "poison", "poison", "healthy"]
    assert statuses == ["failed", "failed", "dead_lettered", "completed"]
    [(_, dlq)] = await backend.xread(worker.dlq)
    assert (dlq["entry_id"], dlq["delivery_count"], dlq["error"]) == (poison, "3", "poison message")
    assert [ids for _, _, ids in backend.acks] == [(poison,), (healthy,)]
    assert await worker.process_next(worker_id="worker", executor_fn=execute, min_idle_ms=0) is None

    corrupt = await backend.xadd(worker.queue, {"spec": '{"schema_version":"bad"}'})
    result = await worker.process_next(worker_id="worker", executor_fn=execute, min_idle_ms=0)
    assert (result["status"], result["entry_id"]) == ("dead_lettered", corrupt)


@pytest.mark.asyncio
async def test_mailbox_reclaims_uncommitted_delivery_and_routes_corrupt_envelope():
    backend = InMemoryRedisStreamEmulator()
    mailbox = DistributedSessionMailbox(backend)
    bad = await backend.xadd("mailbox:root", {"envelope": "not json"})
    await mailbox.publish_envelope(_envelope(_spec()))
    first = await mailbox.claim_envelopes("root", consumer_id="pod-1")
    second = await mailbox.claim_envelopes("root", consumer_id="pod-2", min_idle_ms=0)
    assert second == first and len(second) == 1
    await mailbox.ack_envelopes("root", [second[0][0]])
    assert await mailbox.claim_envelopes("root", consumer_id="pod-3", min_idle_ms=0) == []
    [(_, fields)] = await backend.xread("mailbox:root:dlq")
    assert fields["entry_id"] == bad


@pytest.mark.asyncio
async def test_non_destructive_output_supports_independent_reconnect_cursors():
    bus = RedisStreamOutputBus(InMemoryRedisStreamEmulator())
    for seq in range(1, 6):
        await bus.publish_output("root", "run", event_type="chunk", payload=f"chunk-{seq}", seq=seq)

    first, cursor = await bus.read_from_cursor("root", "run", count=2)
    replay, end = await bus.read_from_cursor("root", "run", cursor=cursor)
    other, other_end = await bus.read_from_cursor("root", "run")
    assert [event["seq"] for event in first] == [1, 2]
    assert [event["seq"] for event in replay] == [3, 4, 5]
    assert other == first + replay
    assert end == other_end
    assert await bus.read_from_cursor("root", "run", cursor=end) == ([], end)


@pytest.mark.asyncio
async def test_soft_steer_cross_pod_uses_sync_coordinator_and_async_storage():
    backend = InMemoryRedisStreamEmulator()
    first = SteeringCoordinator(store=RedisSteeringStore(backend))
    first.enqueue_text("root", "review part one")
    first.enqueue_text("root", "review part two")
    second = SteeringCoordinator(store=RedisSteeringStore(backend))
    applied = second.drain_for_checkpoint("root", mark_applied=True)
    assert [item.text for item in applied] == ["review part one", "review part two"]
    third = RedisSteeringStore(backend)
    assert await third.aload_unapplied("root") == []
    assert [record.state for record in third.load_records("root")] == ["applied", "applied"]


@pytest.mark.asyncio
async def test_checkpoint_cross_thread_cas_and_retention_keep_fencing_on_delete():
    backend = InMemoryRedisStreamEmulator()
    repo = DistributedCheckpointRepository(backend)
    first = create_checkpoint({"run": 1}, CheckpointMetadata(session_id="session"))
    await repo.aput(first, expected_version=0, fencing_token=2)

    def commit(run):
        checkpoint = create_checkpoint({"run": run}, CheckpointMetadata(session_id="session"))
        repo.put(checkpoint, auto_version=True, expected_version=1, retention=1, fencing_token=2)
        return checkpoint

    attempts = await asyncio.gather(*(asyncio.to_thread(commit, run) for run in [2, 3]), return_exceptions=True)
    [error] = [result for result in attempts if isinstance(result, Exception)]
    [committed] = [result for result in attempts if not isinstance(result, Exception)]
    assert isinstance(error, CheckpointVersionConflictError)
    assert repo.get(first.id) is None
    assert repo.get(committed.id) == repo.get_by_session("session")
    assert repo.list({"session_id": "session"}) == [committed]
    await repo.adelete_by_session("session")
    assert repo.get_by_session("session") is None
    with pytest.raises(StaleFencingTokenError):
        await repo.aput(first, fencing_token=1)


@pytest.mark.asyncio
async def test_docker_reattaches_to_same_container_and_destroys_preserved_checkpoints(tmp_path, monkeypatch):
    container_fs = tmp_path / "container_fs"
    (container_fs / "workspace").mkdir(parents=True)
    calls = []

    def docker(command, **kwargs):
        calls.append(command[1:])
        if command[1] == "inspect":
            stdout = 'true\t"/workspace"\n'
        elif command[1] == "exec":
            action, destination = command[-2:]
            path = container_fs / destination.lstrip("/")
            if action == "tee":
                with path.open("a", encoding="utf-8") as stream:
                    stream.write(kwargs["input"])
                stdout = ""
            else:
                stdout = path.read_text(encoding="utf-8")
        elif command[1:4] == ["image", "rm", "-f"]:
            stdout = ""
        else:
            raise AssertionError(command)
        return CompletedProcess(command, 0, stdout, "")

    monkeypatch.setattr("aworld.sandbox.implementations.docker.shutil.which", lambda _: "/usr/local/bin/docker")
    monkeypatch.setattr("aworld.sandbox.implementations.docker.subprocess.run", docker)
    leases = SandboxLeaseManager(InMemoryRedisStreamEmulator())
    directory = tmp_path / "checkpoints"
    first = DockerSandbox(container="bench-pod-shared", workdir="/workspace", checkpoint_directory=str(directory))
    lease = await leases.acquire(first.sandbox_id, owner_id="pod-1")
    assert lease.fencing_token == 1
    first.bind_lease(lease, lease_manager=leases)
    first._docker_run([first.docker_binary, "exec", first.container, "tee", "/workspace/progress.txt"], input="step 1\n")
    archive = directory / ("a" * 32 + ".tar")
    archive.write_bytes(b"checkpoint")
    image = "sha256:" + "a" * 64
    first._checkpoint_files.add(archive)
    first._checkpoint_images.add(image)
    descriptor = json.loads(json.dumps(first.get_attach_descriptor(), allow_nan=False))

    await first.cleanup()
    assert first not in SandboxManager.get_instance().get_sandbox_instances()
    assert archive.is_file()
    assert ["image", "rm", "-f", image] not in calls
    assert await leases.backend.get(f"sandbox:lease:{first.sandbox_id}") is None

    second = attach_sandbox(descriptor)
    assert second.sandbox_id == first.sandbox_id and second is not first
    replacement = await leases.acquire(second.sandbox_id, owner_id="pod-2")
    assert replacement.fencing_token == 2
    cat = [second.docker_binary, "exec", second.container, "cat", "/workspace/progress.txt"]
    assert second._docker_run(cat).stdout == "step 1\n"
    second._docker_run([second.docker_binary, "exec", second.container, "tee", "/workspace/progress.txt"], input="step 2\n")
    assert second._docker_run(cat).stdout == "step 1\nstep 2\n"
    assert await second.destroy()
    assert not archive.exists()
    assert ["image", "rm", "-f", image] in calls
    assert await leases.release(second.sandbox_id, owner_id="pod-2", fencing_token=2)


class BackgroundManager:
    def __init__(self, sandbox):
        self.agent = SimpleNamespace(sandbox=sandbox)
        self.started = asyncio.Event()
        self.finish = asyncio.Event()

    def background_sandbox(self, name):
        return self.agent.sandbox

    async def spawn(self, **kwargs):
        self.started.set()
        await self.finish.wait()
        return "finished"


@pytest.mark.asyncio
async def test_runner_defers_shared_sandbox_cleanup_until_background_task_finishes(tmp_path, monkeypatch):
    sandbox = Sandbox()
    monkeypatch.setattr(sandbox, "cleanup", AsyncMock(wraps=sandbox.cleanup))
    release = Mock(wraps=sandbox.release_task_ref)
    monkeypatch.setattr(sandbox, "release_task_ref", release)
    unrelated = SimpleNamespace(cleanup=AsyncMock())
    monkeypatch.setattr(AgentFactory, "_agent_instance", {"global": SimpleNamespace(sandbox=unrelated)})
    manager = BackgroundManager(sandbox)
    tool = SpawnSubagentTool(subagent_manager=manager)

    context = SimpleNamespace(
        session_id="root", task_id="parent", workspace_path=tmp_path, context_info={},
        trace_id="trace", trajectory_dataset=object(),
    )
    bind_effective_async_policy(context, EffectiveAsyncPolicy(enabled=True))
    sandbox.acquire_task_ref("parent")
    action = ActionModel(params={"name": "worker", "directive": "run", "task_id": "background"})
    _, reward, _, _, _ = await tool._spawn_background(action, context=context)
    assert reward == 1
    assert set(sandbox.metadata["task_list"]) == {"parent", "background"}
    registry = SubTaskRegistry.for_workspace(tmp_path)
    child = registry.get_handle("root", "background").asyncio_task

    task = Task(id="parent", context=context)
    runner = TaskEventRunner(task, agent_oriented=False)
    runner.context = context
    runner.swarm = SimpleNamespace(initialized=True, agents={"first": manager.agent, "second": manager.agent})
    runner.init_messages = [Message(session_id="root", payload="start")]
    runner.event_mng = SimpleNamespace(emit_message=AsyncMock())
    task.outputs = SimpleNamespace(mark_completed=AsyncMock())
    runner._do_run = AsyncMock()
    runner._finalize_for_delivery = AsyncMock()
    runner._publish_task_response_once = AsyncMock()
    runner._response = lambda: TaskResponse(id=task.id, context=None, success=True)
    runner._enqueue_self_evolve_after_response = Mock()
    runner._current_token_usage = lambda: {}

    @asynccontextmanager
    async def no_trace(*args, **kwargs):
        yield

    monkeypatch.setattr("aworld.runners.event_runner.trace.task_span", no_trace)
    try:
        await asyncio.wait_for(manager.started.wait(), timeout=2)
        await runner.do_run()
        release.assert_called_once_with("parent")
        sandbox.cleanup.assert_not_awaited()
        assert sandbox.metadata["task_list"] == ["background"]
        manager.finish.set()
        await child
        assert sandbox.metadata["task_list"] == []
        sandbox.cleanup.assert_awaited_once()
        unrelated.cleanup.assert_not_awaited()
        assert registry.get_record("root", "background").result_summary == "finished"
    finally:
        if not child.done():
            child.cancel()
            await asyncio.gather(child, return_exceptions=True)


@pytest.mark.asyncio
async def test_spawn_queues_configured_distributed_spec_with_attach_descriptor(tmp_path, monkeypatch):
    sandbox = Sandbox()
    monkeypatch.setattr(sandbox, "supports_remote_attach", lambda: True)
    descriptor = {"provider": "test", "sandbox_id": sandbox.sandbox_id}
    monkeypatch.setattr(sandbox, "get_attach_descriptor", lambda: descriptor)
    runtime = DistributedAsyncRuntime(InMemoryRedisStreamEmulator(), dispatch_to_worker=True)
    manager = BackgroundManager(sandbox)
    tool = SpawnSubagentTool(subagent_manager=manager)
    context = SimpleNamespace(
        session_id="root", task_id="parent", workspace_path=tmp_path,
        context_info={"session_generation": 2},
    )
    bind_effective_async_policy(context, EffectiveAsyncPolicy(enabled=True, backend="distributed"))
    action = ActionModel(params={"name": "worker", "directive": "run", "task_id": "background"})
    configure_distributed_async_runtime(runtime)
    try:
        result, reward, _, _, _ = await tool._spawn_background(action, context=context)
        assert reward == 1 and "queued" in result.content
        assert not manager.started.is_set()
        [(_, fields)] = await runtime.backend.xread("subtask:queue")
        spec = DistributedSubTaskSpec.from_json(fields["spec"])
        assert (spec.sandbox_id, spec.sandbox_attach_descriptor, spec.session_generation) == (
            sandbox.sandbox_id, descriptor, 2,
        )
        restarted = SubTaskRegistry(Path(tmp_path))
        record = restarted.get_record("root", "background")
        assert record.status == "pending" and record.dispatched_to_worker
        assert record.sandbox_attach_descriptor == descriptor
        with pytest.raises(ValueError, match="Unsupported"):
            DistributedSubTaskSpec.from_json(replace(spec, schema_version="unsupported").to_json())
    finally:
        configure_distributed_async_runtime(None)
        await sandbox.cleanup()
