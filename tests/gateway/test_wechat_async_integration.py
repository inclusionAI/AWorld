from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
from rich.prompt import Confirm

from aworld.agents.llm_agent import Agent
from aworld.config import AgentConfig
from aworld.core.agent.swarm import TeamSwarm
from aworld.core.async_subtask import SubTaskCompletionEnvelope, SubTaskRecord, SubTaskRegistry
from aworld.core.common import ActionModel, TaskStatusValue
from aworld.core.context import amni
from aworld.core.task import TaskResponse
from aworld.core.tool.builtin.spawn_subagent_tool import SpawnSubagentTool
from aworld.memory.main import MEMORY_HOLDER
from aworld.output.base import ToolResultOutput
from aworld.output.outputs import StreamingOutputs
from aworld.runner import Runners
from aworld_cli.core.command_bridge import CommandBridge
from aworld_cli.executors.local import LocalAgentExecutor
from aworld_cli.steering.store import DurableSteeringStore
from aworld_gateway.agent_resolver import AgentResolver
from aworld_gateway.async_push import AsyncPushBridge, ChannelReplyTarget, build_wakeup_delivery_id
from aworld_gateway.channels.wechat.connector import NEW_SESSION_CONFIRMATION_TEXT, WechatConnector
from aworld_gateway.channels.wechat.media import aes128_ecb_decrypt
from aworld_gateway.config import WechatChannelConfig
from aworld_gateway.router import GatewayRouter, LocalCliAgentBackend
from aworld_gateway.session_binding import SessionBinding
from aworld_gateway.session_scheduler import SessionRunScheduler


ACCOUNT = "wx-account"
DM_SESSION = "gw:aworld:wechat:wx-account:dm:user-1"


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AWORLD_WECHAT_ACCOUNT_ID", ACCOUNT)
    monkeypatch.setenv("AWORLD_WECHAT_TOKEN", "wx-token")
    monkeypatch.setenv("AWORLD_MEMORY_ROOT", str(tmp_path / "memory"))
    monkeypatch.setenv("AWORLD_CLI_SESSION_STORE_ROOT", str(tmp_path))
    monkeypatch.delenv("AWORLD_CONTROL_ROOT", raising=False)
    monkeypatch.setattr(amni, "CONTEXT_MANAGER", None)
    monkeypatch.delitem(MEMORY_HOLDER, "instance", raising=False)
    monkeypatch.setattr(WechatConnector, "_prepare_cron_runtime", _no_cron)
    SubTaskRegistry.reset_for_testing()
    AsyncPushBridge.reset_for_testing()
    yield tmp_path
    MEMORY_HOLDER.pop("instance", None)
    SubTaskRegistry.reset_for_testing()
    AsyncPushBridge.reset_for_testing()


async def _no_cron(self):
    pass


async def _wait(event):
    await asyncio.wait_for(event.wait(), 5)


async def _settle(task):
    return await asyncio.wait_for(asyncio.shield(task), 5)


def _message(message_id, text, *, sender="user-1", token="ctx", **room):
    return {
        "message_id": message_id, "from_user_id": sender, "context_token": token,
        "item_list": [{"type": 1, "text_item": {"text": text}}], **room,
    }


@asynccontextmanager
async def _connector(workspace, *, config=None, router=None, sent=None, **transports):
    async def poll(**kwargs):
        await asyncio.Future()

    async def send(**kwargs):
        if sent is not None:
            sent.append(kwargs)
        return {}

    connector = WechatConnector(
        config=config or WechatChannelConfig(default_agent_id="aworld"), router=router,
        storage_root=workspace / "wechat", get_updates_func=poll,
        **{"send_message_func": send, **transports},
    )
    await connector.start()
    try:
        yield connector
    finally:
        await connector.stop()


def _router(backend):
    return GatewayRouter(
        session_binding=SessionBinding(), agent_resolver=AgentResolver(default_agent_id="aworld"),
        agent_backend=backend, command_bridge=CommandBridge(plugin_roots=[]),
    )


def _local_backend(workspace, executor_cls=LocalAgentExecutor):
    def agent(name):
        return Agent(
            name=name, conf=AgentConfig(llm_provider="openai", llm_model_name="gpt-4o", llm_api_key="test"),
        )

    swarm = TeamSwarm(agent("root"), agent("worker"))

    async def get_swarm(_):
        return swarm

    bundle = SimpleNamespace(get_swarm=get_swarm, name="aworld")
    return LocalCliAgentBackend(
        registry_cls=SimpleNamespace(get_agent=lambda _: bundle), executor_cls=executor_cls,
        cli_mode="local", workspace_path=workspace,
    )


class _EchoBackend:
    def __init__(self, workspace):
        self.async_push_bridge = AsyncPushBridge.for_workspace(workspace)
        self.turns = []

    async def run(self, *, agent_id, session_id, text, reply_target, session_generation):
        self.turns.append((session_id, reply_target, session_generation))
        return f"echo:{text}"


async def _result(task, answer):
    response = TaskResponse(success=True, answer=answer)
    if isinstance(task.outputs, StreamingOutputs):
        await task.outputs.mark_completed(response)
    return {task.id: response}


def _envelope(root_id, task_id):
    return SubTaskCompletionEnvelope(
        envelope_id=f"env_{task_id}_e1", root_session_id=root_id, sub_task_id=task_id,
        sub_session_id=f"{root_id}__sub__{task_id}", subagent_name="worker", status="completed", summary="",
    )


@pytest.mark.asyncio
async def test_cancelled_user_turn_holds_slot_until_cleanup():
    scheduler = SessionRunScheduler()
    started = asyncio.Event()
    cleanup = asyncio.Event()
    release_cleanup = asyncio.Event()
    wakeup_started = asyncio.Event()

    async def run_user():
        started.set()
        try:
            await asyncio.Future()
        finally:
            cleanup.set()
            await release_cleanup.wait()

    async def run_wakeup():
        wakeup_started.set()

    turn = asyncio.create_task(scheduler.submit_user_message(
        DM_SESSION, run_turn=run_user, on_steer_running_user=lambda: pytest.fail("Unexpected steering"),
    ))
    await _wait(started)
    assert not await scheduler.submit_subtask_wakeup(DM_SESSION, run_wakeup=run_wakeup)
    turn.cancel()
    await _wait(cleanup)
    assert scheduler.get_slot_state(DM_SESSION) == "RUNNING_USER"
    assert not wakeup_started.is_set()
    release_cleanup.set()
    with pytest.raises(asyncio.CancelledError):
        await _settle(turn)
    await _wait(wakeup_started)
    assert scheduler.get_slot_state(DM_SESSION) == "IDLE"


@pytest.mark.asyncio
async def test_instant_prelaunch_binding_and_both_scheduler_collisions(workspace, monkeypatch):
    user_cleanup = asyncio.Event()
    release_user_cleanup = asyncio.Event()
    wakeup_started = asyncio.Event()
    release_wakeup = asyncio.Event()
    wakeup_cleanup = asyncio.Event()
    release_wakeup_cleanup = asyncio.Event()
    second_submitted = asyncio.Event()
    second_started = asyncio.Event()
    result_observed = asyncio.Event()
    registry = SubTaskRegistry.for_workspace(workspace)
    sent = []
    followup = "现在帮我查一下新问题"

    class Executor(LocalAgentExecutor):
        async def _build_task(self, message, *args, **kwargs):
            self.prompt = message
            return await super()._build_task(message, *args, **kwargs)

        async def cleanup_resources(self):
            if self.prompt == "initial":
                user_cleanup.set()
                await release_user_cleanup.wait()
            elif self.prompt.startswith("Synthesize the completed"):
                wakeup_cleanup.set()
                await release_wakeup_cleanup.wait()
            await super().cleanup_resources()

    backend = _local_backend(workspace, Executor)
    bridge = backend.async_push_bridge
    submit_user = backend._scheduler.submit_user_message
    bind_output = None

    async def observe_submit(session_id, **kwargs):
        if backend._scheduler.get_slot_state(session_id) == "RUNNING_WAKEUP":
            second_submitted.set()
        return await submit_user(session_id, **kwargs)

    def observe_output(output, target):
        if isinstance(output, ToolResultOutput):
            assert registry.get_record(DM_SESSION, "instant").status == "completed"
            result_observed.set()
        return bind_output(output, target)

    async def run(task, run_conf=None):
        task.context.set_task(task)
        if task.id == "instant":
            bindings = json.loads(bridge.binding_store.storage_path.read_text())
            assert bindings["sessions"][DM_SESSION]["chat_id"] == "user-1"
            assert bindings["subtasks"]["instant"] == bindings["sessions"][DM_SESSION]
            record = registry.get_record(DM_SESSION, "instant")
            assert record.reply_target == bindings["subtasks"]["instant"]
            assert not result_observed.is_set()
            return await _result(task, "Instant child result")
        if hasattr(task.context, "_subtask_wakeup_notifications"):
            assert task.context.resume_outcome.checkpoint_version == 1
            assert [item.sub_task_id for item, _ in task.context._subtask_wakeup_notifications] == ["instant"]
            wakeup_started.set()
            await release_wakeup.wait()
            return await _result(task, "Background summary")
        if task.input == followup:
            assert task.context.resume_outcome.checkpoint_version == 2
            second_started.set()
            return await _result(task, "Actual new answer")
        assert task.input == "initial"
        action = ActionModel(tool_name="spawn_subagent", action_name="spawn_background", params={
            "name": "worker", "directive": "Investigate", "task_id": "instant",
        })
        observation, reward, *_ = await SpawnSubagentTool().do_step([action], context=task.context)
        assert reward == 1.0, observation.content
        await _settle(registry.get_handle(DM_SESSION, "instant").asyncio_task)
        await task.outputs.add_output(ToolResultOutput(tool_name="spawn_subagent"))
        return await _result(task, "Parent answer")

    monkeypatch.setattr(backend._scheduler, "submit_user_message", observe_submit)
    monkeypatch.setattr(Runners, "run_task", run)
    async with _connector(workspace, router=_router(backend), sent=sent) as connector:
        bind_output = connector._cron_push_bridge.bind_output
        monkeypatch.setattr(connector._cron_push_bridge, "bind_output", observe_output)
        first = asyncio.create_task(connector._process_message(_message("first", "initial")))
        await _wait(user_cleanup)
        assert result_observed.is_set()
        assert backend._scheduler.get_slot_state(DM_SESSION) == "RUNNING_USER"
        assert not wakeup_started.is_set()
        steering = DurableSteeringStore(workspace)
        assert steering.load_records(DM_SESSION) == []
        mail = _envelope(DM_SESSION, "instant")
        assert registry.mailbox.enqueue(mail).delivery_state == "pending"
        release_user_cleanup.set()
        await _settle(first)
        await _wait(wakeup_started)

        second = asyncio.create_task(connector._process_message(_message("second", followup)))
        await _wait(second_submitted)
        assert backend._scheduler.get_slot_state(DM_SESSION) == "RUNNING_WAKEUP"
        assert not second_started.is_set() and not second.done()
        assert steering.load_records(DM_SESSION) == []
        release_wakeup.set()
        await _wait(wakeup_cleanup)
        delivery_id = build_wakeup_delivery_id(DM_SESSION, [mail.envelope_id])
        assert bridge.outbox.get_record(delivery_id).status == "delivered"
        assert registry.mailbox.enqueue(mail).delivery_state == "leased"
        assert not second_started.is_set()
        release_wakeup_cleanup.set()
        await _settle(second)

    assert registry.mailbox.enqueue(mail).delivery_state == "acked"
    assert steering.load_records(DM_SESSION) == []
    assert [item["text"] for item in sent] == ["Parent answer", "Background summary", "Actual new answer"]
    assert sent[1]["client_id"] == f"aworld-wechat-{delivery_id}-c0"


@pytest.mark.asyncio
async def test_restart_retries_exact_chunks_and_sends_encrypted_media(workspace):
    path = workspace / "chart.png"
    plaintext = b"local chart bytes"
    path.write_bytes(plaintext)
    attempts = []
    uploaded = []
    media = []
    config = WechatChannelConfig(split_multiline_messages=True)
    target = ChannelReplyTarget("wechat", ACCOUNT, "dm", "user-1", session_id=DM_SESSION)

    async def send(**kwargs):
        attempts.append((kwargs["text"], kwargs["client_id"], kwargs["context_token"]))
        if len(attempts) == 2:
            raise asyncio.TimeoutError
        return {}

    async def upload_url(**kwargs):
        uploaded.append(kwargs)
        return {"upload_full_url": "https://wx.example/upload"}

    async def upload(**kwargs):
        assert kwargs["upload_url"] == "https://wx.example/upload"
        assert kwargs["ciphertext"] != plaintext
        assert aes128_ecb_decrypt(kwargs["ciphertext"], bytes.fromhex(uploaded[0]["aeskey_hex"])) == plaintext
        return "encrypted-query"

    async def send_media(**kwargs):
        media.append(kwargs)
        return {}

    transports = dict(
        send_message_func=send, get_upload_url_func=upload_url,
        upload_ciphertext_func=upload, send_media_message_func=send_media,
    )
    async with _connector(workspace, config=config, **transports) as connector:
        await connector._process_message(_message("token", "cache", token="persisted-ctx"))
        first_bridge = connector._async_push
        record = await first_bridge.enqueue_and_deliver(
            delivery_id="restart", target=target, text=f"one\ntwo\nthree\n![chart]({path.as_uri()})",
        )
        assert record.status == "partial"
        assert [chunk.delivered for chunk in record.chunks] == [True, False, False]
        assert not uploaded

    async with _connector(workspace, config=config, **transports) as connector:
        assert connector._async_push is not first_bridge
        record = connector._async_push.outbox.get_record("restart")
        assert record.status == "delivered" and record.attempts == 2
        assert all(chunk.delivered for chunk in record.chunks)
        assert record.media_items[0].delivered

    assert attempts == [
        ("one", "aworld-wechat-restart-c0", "persisted-ctx"),
        ("two", "aworld-wechat-restart-c1", "persisted-ctx"),
        ("two", "aworld-wechat-restart-c1", "persisted-ctx"),
        ("three", "aworld-wechat-restart-c2", "persisted-ctx"),
    ]
    assert len(uploaded) == len(media) == 1
    assert media[0]["client_id"] == "aworld-wechat-restart-m0"
    assert media[0]["context_token"] == "persisted-ctx"
    assert media[0]["item"]["image_item"]["media"]["encrypt_query_param"] == "encrypted-query"


@pytest.mark.parametrize("room_field", ["room_id", "chat_room_id", "roomid"])
@pytest.mark.asyncio
async def test_room_aliases_and_token_admission(workspace, room_field):
    sent = []
    backend = _EchoBackend(workspace)
    config = WechatChannelConfig(
        dm_policy="allowlist", allow_from=["user-1"],
        group_policy="allowlist", group_allow_from=["room-1"],
    )
    async with _connector(workspace, config=config, router=_router(backend), sent=sent) as connector:
        await connector._process_message(_message("blocked-room", "ignored", **{room_field: "blocked-room"}))
        await connector._process_message(_message("blocked-dm", "ignored", sender="blocked-dm"))
        allowed = _message("allowed", "hello", token="ctx-group", **{room_field: "room-1"})
        assert connector._conversation_key_for_message(allowed) == "group:room-1"
        await connector._process_message(allowed)
        assert connector._token_store.get(ACCOUNT, "blocked-room") is None
        assert connector._token_store.get(ACCOUNT, "blocked-dm") is None
        assert connector._token_store.get(ACCOUNT, "user-1") is None
        assert connector._token_store.get(ACCOUNT, "room-1") == "ctx-group"
        _, target, _ = backend.turns[0]
        await backend.async_push_bridge.enqueue_and_deliver(delivery_id="room", target=target, text="group push")

    assert len(backend.turns) == 1
    assert [(item["to"], item["text"], item["context_token"]) for item in sent] == [
        ("room-1", "echo:hello", "ctx-group"), ("room-1", "group push", "ctx-group"),
    ]


@pytest.mark.parametrize("allow_cross_generation", [False, True])
@pytest.mark.asyncio
async def test_new_session_preserves_token_and_isolates_old_work(workspace, allow_cross_generation):
    sent = []
    release = asyncio.Event()
    child_started = asyncio.Event()
    stale_sent = asyncio.Event()
    registry = SubTaskRegistry.for_workspace(workspace)
    backend = _EchoBackend(workspace)
    router = _router(backend)
    config = WechatChannelConfig(allow_cross_generation_subtasks=allow_cross_generation)

    async def run_child(_):
        child_started.set()
        await release.wait()
        return "old result"

    async def send(**kwargs):
        sent.append(kwargs)
        if kwargs["text"].startswith("[旧会话任务 #"):
            stale_sent.set()
        return {}

    async def unexpected_wakeup(*args):
        pytest.fail("A retired generation scheduled wakeup synthesis")

    async with _connector(workspace, config=config, router=router, send_message_func=send) as connector:
        await connector._process_message(_message("old", "start", token="ctx-old"))
        root_id, target, generation = backend.turns[-1]
        assert generation == 0
        old_envelope = _envelope(root_id, "old-task")
        registry.register_wakeup_handler(root_id, unexpected_wakeup)
        child = registry.launch(
            SubTaskRecord(
                "old-task", root_id, old_envelope.sub_session_id, subagent_name="worker", reply_target=target.to_dict(),
            ),
            run_child, max_concurrent_subtasks=1,
        )
        await _wait(child_started)
        await connector._process_message(_message("reset", "/new", token="ctx-new"))
        binding = connector._session_binding_conversation_ids["dm:user-1"]
        assert sent[-1]["text"] == NEW_SESSION_CONFIRMATION_TEXT
        assert sent[-1]["context_token"] == "ctx-new"
        assert connector._token_store.get(ACCOUNT, "user-1") == "ctx-new"
        if not allow_cross_generation:
            with pytest.raises(asyncio.CancelledError):
                await _settle(child)
            assert registry.get_record(root_id, "old-task").status == "cancelled"
        else:
            assert not child.done()

    async with _connector(workspace, config=config, router=router, send_message_func=send) as connector:
        assert connector._session_binding_conversation_ids["dm:user-1"] == binding
        await connector._process_message(_message("new", "new question", token=""))
        new_session, _, generation = backend.turns[-1]
        assert generation == 1 and new_session != root_id
        assert sent[-1]["context_token"] == "ctx-new"
        if allow_cross_generation:
            release.set()
            await _settle(child)
            await _wait(stale_sent)
            assert sent[-1]["text"] == "[旧会话任务 #old-task]\nold result"
            assert sent[-1]["context_token"] == "ctx-new"
        else:
            assert not stale_sent.is_set()
        assert registry.mailbox.enqueue(old_envelope).delivery_state == "superseded"
        assert registry.mailbox.list_deliverable(new_session, session_generation=1) == []
        assert registry._parents[root_id].wakeup_task is None


@pytest.mark.parametrize("room", [{}, {"roomid": "room-1"}], ids=["dm", "group"])
@pytest.mark.asyncio
async def test_mobile_commands_bypass_in_flight_conversation_without_rich(workspace, monkeypatch, room):
    backend = _local_backend(workspace)
    registry = SubTaskRegistry.for_workspace(workspace)
    session_id = "gw:aworld:wechat:wx-account:group:room-1" if room else DM_SESSION
    sent = asyncio.Queue()
    user_started = asyncio.Event()
    release_user = asyncio.Event()
    child_started = asyncio.Event()
    child_paused = asyncio.Event()
    child_resumed = asyncio.Event()
    child_steering = []
    resume_directives = []

    async def run(task, run_conf=None):
        task.context.set_task(task)
        if task.input == "long request":
            user_started.set()
            await release_user.wait()
        return await _result(task, "Long turn answer")

    async def send(**kwargs):
        sent.put_nowait(kwargs["text"])
        return {}

    async def run_child(handle):
        def pause():
            handle.aworld_task.task_status = TaskStatusValue.INTERRUPTED
            child_paused.set()

        handle.aworld_task = SimpleNamespace(task_status=None, context=None, request_pause=pause)
        child_started.set()
        await child_paused.wait()

    async def run_resumed_child(_):
        child_resumed.set()
        await asyncio.Future()

    def resume_child(record, directive):
        resume_directives.append(directive)
        updated = replace(record, directive=directive, run_epoch=record.run_epoch + 1)
        return registry.launch(updated, run_resumed_child, trigger_wakeup=False, max_concurrent_subtasks=1)

    def no_confirm(*args, **kwargs):
        pytest.fail("Headless commands must not prompt for confirmation")

    monkeypatch.setattr(Runners, "run_task", run)
    monkeypatch.setattr(Confirm, "ask", no_confirm)
    config = WechatChannelConfig(auto_steer_while_running=False, group_policy="open")
    async with _connector(workspace, config=config, router=_router(backend), send_message_func=send) as connector:
        connector._schedule_message(_message("long", "long request", **room))
        await _wait(user_started)
        child = registry.launch(
            SubTaskRecord("child", session_id, f"{session_id}__sub__child", directive="[cyan]Work[/cyan]"),
            run_child, trigger_wakeup=False, max_concurrent_subtasks=1, resume_runner=resume_child,
            child_steering=SimpleNamespace(enqueue_text=lambda *args, **kwargs: child_steering.append((args, kwargs))),
        )
        await _wait(child_started)
        for index, (command, expected) in enumerate([
            ("/async on", "async_mode=on"),
            ("/tasks list", "child · running · Work"),
            ("/tasks status child", "Status:"),
            ("/steer task child recheck", "Steered background subagent task child."),
            ("/tasks steer child add details", "Steered background subagent task child."),
            ("/steer --interrupt 改用简短结论", "Steering queued (interrupt)."),
            ("/interrupt", "已请求中断当前会话轮次。"),
            ("/interrupt task child", "Pause requested for background subagent task child."),
            ("/tasks resume child finish work", "Resumed background subagent task child."),
            ("/tasks cancel child", "Task cancelled"),
        ]):
            connector._schedule_message(_message(f"cmd-{index}", command, **room))
            reply = await asyncio.wait_for(sent.get(), timeout=5)
            assert expected in reply
            assert all(tag not in reply for tag in ("[bold", "[cyan", "[green", "[dim", "[/"))
            assert not release_user.is_set()
            if command == "/interrupt task child":
                await _settle(child)
                assert registry.get_record(session_id, "child").status == "paused"
            if command.startswith("/tasks resume"):
                await _wait(child_resumed)
        assert registry.get_record(session_id, "child").status == "cancelled"
        assert [args[1] for args, _ in child_steering] == ["recheck", "add details"]
        assert resume_directives == ["finish work"]
        records = DurableSteeringStore(workspace).load_records(session_id)
        assert [(record.text, record.strategy) for record in records] == [("改用简短结论", "interrupt")]
        release_user.set()
        await asyncio.wait_for(sent.get(), timeout=5)
        wakeup = registry._parents[session_id].wakeup_task
        if wakeup is not None:
            await _settle(wakeup)
