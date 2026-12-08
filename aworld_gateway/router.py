from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing
from datetime import datetime
from functools import partial
from inspect import Parameter, isawaitable, signature
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Protocol

from aworld.core.common import TaskStatusValue
from aworld.core.async_subtask import SubTaskRegistry
from aworld.core.context.session_resume import finalize_interrupted_run
from aworld.runner import Runners

from aworld_gateway.agent_resolver import AgentResolver
from aworld_gateway.async_push import AsyncPushBridge, ChannelReplyTarget, build_wakeup_delivery_id
from aworld_gateway.config.models import ChannelConfigMap
from aworld_gateway.logging import get_gateway_logger
from aworld_gateway.session_binding import SessionBinding
from aworld_gateway.session_scheduler import SessionRunScheduler
from aworld_gateway.types import InboundEnvelope, OutboundEnvelope
from aworld_cli.core.command_bridge import CommandBridge
from aworld_cli.commands.async_cmd import is_session_control_command
from aworld_cli.core.session_store import CliSessionStore
from aworld_cli.core.tool_filter import temporary_tool_filter
from aworld_cli.steering import STEERING_CAPTURED_ACK, SessionSteeringRuntime, SteeringStrategy
from aworld_cli.steering.observability import (
    log_applied_steering_event,
    log_queued_steering_event,
)

try:
    from aworld.core.context.amni import ApplicationContext, TaskInput
except ImportError:  # pragma: no cover
    ApplicationContext = None
    TaskInput = None


logger = get_gateway_logger("router")
SESSION_BINDING_CONVERSATION_ID_METADATA_KEY = "session_binding_conversation_id"


class AgentBackend(Protocol):
    async def run(
        self,
        *,
        agent_id: str,
        session_id: str,
        text: str,
        on_output: Callable[[Any], Any] | None = None,
        allowed_tools: list[str] | None = None,
        channel_enable_async: bool | None = None,
    ) -> str: ...


class LocalCliAgentBackend:
    def __init__(
        self, registry_cls: Any = None, executor_cls: Any = None, *, cli_mode: str | None = None,
        workspace_path: str | Path | None = None, async_push_bridge: AsyncPushBridge | None = None,
    ) -> None:
        if registry_cls is None:
            from aworld_cli.core.agent_registry import LocalAgentRegistry

            registry_cls = LocalAgentRegistry
        if executor_cls is None:
            from aworld_cli.executors.local import LocalAgentExecutor

            executor_cls = LocalAgentExecutor

        self._registry_cls = registry_cls
        self._executor_cls = executor_cls
        self._cli_async_mode = cli_mode
        self._session_async_modes: dict[str, str] = {}
        self._async_push = async_push_bridge or AsyncPushBridge.for_workspace(workspace_path)
        self._workspace_path = Path(workspace_path or self._async_push.workspace_path).resolve()
        self._async_session_store = CliSessionStore(
            root=self._workspace_path if workspace_path is not None or async_push_bridge is not None else None,
        )
        self._session_runtime_by_id: dict[str, SessionSteeringRuntime] = {}
        self._scheduler = SessionRunScheduler()
        self._session_wakeup_callbacks: dict[str, Callable[[str], Any]] = {}

    @property
    def async_push_bridge(self) -> AsyncPushBridge:
        return self._async_push

    def register_session_wakeup_callback(
        self, session_id: str, callback: Callable[[str], Any] | None,
    ) -> None:
        """Receive the committed synthesis answer for an idle session."""
        if callback is None:
            self._session_wakeup_callbacks.pop(session_id, None)
        else:
            self._session_wakeup_callbacks[session_id] = callback

    async def run(
        self,
        *,
        agent_id: str,
        session_id: str,
        text: str,
        on_output: Callable[[Any], Any] | None = None,
        allowed_tools: list[str] | None = None,
        channel_enable_async: bool | None = None,
        reply_target: ChannelReplyTarget | None = None,
        session_generation: int = 0,
    ) -> str:
        runtime = self._runtime_for_session(session_id)
        registry = SubTaskRegistry.for_workspace(runtime.workspace_path)

        async def run_turn() -> str:
            runtime._steering.begin_task(session_id, f"gateway-{session_id}")
            try:
                async with registry.parent_turn(session_id, session_generation=session_generation):
                    if reply_target is not None:
                        self._async_push.binding_store.bind_session(session_id, reply_target)
                        registry.register_pre_launch_binding(session_id, self._bind_subtask_reply_target)
                    executor, swarm = await self._build_executor(
                        agent_id, session_id, runtime, channel_enable_async, reply_target, session_generation,
                    )
                    try:
                        await self._register_session_wakeup(
                            executor, registry, agent_id=agent_id, session_id=session_id,
                            runtime=runtime, allowed_tools=allowed_tools,
                            channel_enable_async=channel_enable_async, session_generation=session_generation,
                        )
                        with temporary_tool_filter(swarm, allowed_tools):
                            return await self._run_with_session_steering(
                                executor=executor, text=text, session_id=session_id, on_output=on_output,
                            )
                    finally:
                        await self._cleanup_executor(executor)
            finally:
                runtime._steering.end_task(session_id)

        def steer() -> str:
            command, _, directive = text.strip().partition(" ")
            if command.lower() == "/interrupt":
                self.interrupt_session(session_id, text=directive.strip() or None)
            elif text.strip() in {"停止", "暂停"} or text.strip().startswith("暂停并"):
                return self._queue_session_steering(
                    runtime=runtime, session_id=session_id, text=text, strategy="interrupt",
                )
            else:
                return self._queue_session_steering(runtime=runtime, session_id=session_id, text=text)
            return STEERING_CAPTURED_ACK

        return await self._scheduler.submit_user_message(
            session_id, run_turn=run_turn, on_steer_running_user=steer,
        )

    def _bind_subtask_reply_target(self, record) -> None:
        if record.reply_target is not None:
            self._async_push.binding_store.bind_subtask(
                record.sub_task_id, ChannelReplyTarget.from_dict(record.reply_target),
            )

    async def _register_session_wakeup(
        self, executor, registry, *, agent_id, session_id, runtime, allowed_tools,
        channel_enable_async, session_generation,
    ) -> None:
        resolve_policy = getattr(executor, "resolve_session_async_policy", None)
        if not callable(resolve_policy) or not callable(getattr(executor, "run_subtask_wakeup", None)):
            return
        policy = await resolve_policy(session_id)

        async def wakeup(root_id, envelopes):
            await self._run_wakeup_turn(
                registry, root_id, envelopes, agent_id=agent_id,
                runtime=runtime, allowed_tools=allowed_tools,
                channel_enable_async=channel_enable_async,
                session_generation=session_generation,
            )

        async def schedule(run_wakeup):
            return await self._scheduler.submit_subtask_wakeup(session_id, run_wakeup=run_wakeup)

        registry.register_wakeup_handler(
            session_id, wakeup, session_generation=session_generation, schedule=schedule,
            enabled=policy.enabled and policy.enable_wakeup_merge and not policy.one_shot_host,
        )

    async def _build_executor(
        self, agent_id, session_id, runtime, channel_enable_async, reply_target, session_generation,
    ):
        agent = self._registry_cls.get_agent(agent_id)
        if agent is None:
            raise ValueError(f"Agent not found: {agent_id}")
        swarm = await self._get_swarm(agent)
        executor = self._executor_cls(
            swarm=swarm, context_config=getattr(agent, "context_config", None),
            session_id=session_id, hooks=getattr(agent, "hooks", None),
        )
        executor._base_runtime = runtime
        executor._allow_session_steering_checkpoints = True
        executor._cli_async_mode = self._cli_async_mode
        executor._agent_enable_async = getattr(agent, "enable_async", None)
        executor._channel_enable_async = channel_enable_async
        executor._session_async_modes = self._session_async_modes
        executor._async_session_store = self._async_session_store
        executor._parent_turn_managed = True
        executor._working_directory = str(self._workspace_path)
        executor._channel_reply_target = reply_target
        executor._session_generation = session_generation
        build_task = getattr(executor, "_build_task", None)
        if build_task is not None and (reply_target is not None or session_generation):
            async def build_bound_task(*args, **kwargs):
                task = await build_task(*args, **kwargs)
                context = task.context
                if getattr(context, "context_info", None) is None:
                    context.context_info = {}
                context.session_generation = session_generation
                context.context_info["session_generation"] = session_generation
                if reply_target is not None:
                    context.context_info["channel_reply_target"] = reply_target.to_dict()
                return task

            executor._build_task = build_bound_task
        return executor, swarm

    async def _run_wakeup_turn(
        self, registry, root_id, envelopes, *, agent_id, runtime, allowed_tools,
        channel_enable_async, session_generation,
    ) -> None:
        delivery_id = build_wakeup_delivery_id(root_id, [env.envelope_id for env in envelopes])
        target = self._async_push.binding_store.resolve_target(
            session_id=root_id, sub_task_id=envelopes[0].sub_task_id,
        )
        if self._async_push.outbox.get_record(delivery_id) is not None:
            return
        executor, swarm = await self._build_executor(
            agent_id, root_id, runtime, channel_enable_async, target, session_generation,
        )
        try:
            with temporary_tool_filter(swarm, allowed_tools):
                answer = await executor.run_subtask_wakeup(root_id, envelopes, on_answer=lambda _: None)
            if registry.is_generation_retired(root_id, session_generation):
                return
            if target is not None:
                await self._async_push.enqueue_and_deliver(
                    delivery_id=delivery_id, target=target, text=answer,
                    media_requests=self._wakeup_media_requests(target, envelopes),
                )
        finally:
            await self._cleanup_executor(executor)
        callback = self._session_wakeup_callbacks.get(root_id)
        if callback is not None:
            try:
                result = callback(answer)
                if isawaitable(result):
                    await result
            except Exception:
                logger.exception(f"Subtask wake-up callback failed for session={root_id}")

    @staticmethod
    def _wakeup_media_requests(target, envelopes) -> list:
        if target.channel != "wechat":
            return []
        from aworld_gateway.channels.wechat.media import OutboundMediaRequest, extract_local_file_path

        return [
            OutboundMediaRequest(path)
            for envelope in envelopes
            for ref in envelope.artifact_refs
            if (path := extract_local_file_path(ref)) is not None
        ]

    @staticmethod
    async def _cleanup_executor(executor) -> None:
        cleanup = getattr(executor, "cleanup_resources", None)
        if callable(cleanup):
            result = cleanup()
            if isawaitable(result):
                await result

    @staticmethod
    async def _get_swarm(agent: Any):
        try:
            return await agent.get_swarm(None)
        except (TypeError, AttributeError):
            if TaskInput is None or ApplicationContext is None:
                raise
            timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
            temp_task_input = TaskInput(
                user_id="gateway_user",
                session_id=f"temp_session_{timestamp}",
                task_id=f"temp_task_{timestamp}",
                task_content="",
                origin_user_input="",
            )
            temp_context = await ApplicationContext.from_input(
                temp_task_input, context_config=getattr(agent, "context_config", None)
            )
            return await agent.get_swarm(temp_context)

    def async_command_runtime(self, *, agent_id: str, channel_enable_async: bool | None):
        return SimpleNamespace(
            _async_agent_name=agent_id,
            _async_session_store=self._async_session_store,
            set_session_async_mode=self._session_async_modes.__setitem__,
            resolve_session_async_policy=partial(
                self._resolve_session_async_policy,
                agent_id=agent_id, channel_enable_async=channel_enable_async,
            ),
        )

    def session_control_runtime(
        self, *, agent_id: str, channel_enable_async: bool | None, session_id: str,
        reply_target: ChannelReplyTarget | None = None, session_generation: int = 0,
    ):
        from aworld_cli.core.background_task_manager import BackgroundTaskManager

        runtime = self.async_command_runtime(agent_id=agent_id, channel_enable_async=channel_enable_async)
        manager = BackgroundTaskManager(session_id, workspace_path=self._workspace_path)
        runtime.background_task_manager = manager
        runtime.enqueue_session_steering = self.enqueue_session_steering
        runtime.interrupt_session = self.interrupt_session
        runtime.resume_background_subtask = partial(
            self._resume_background_subtask, manager=manager, agent_id=agent_id,
            session_id=session_id, channel_enable_async=channel_enable_async,
            reply_target=reply_target, session_generation=session_generation,
        )
        return runtime

    async def _resume_background_subtask(
        self, task_id, directive, *, manager, agent_id, session_id,
        channel_enable_async, reply_target, session_generation,
    ) -> None:
        from aworld_cli.core.background_task_manager import BackgroundTaskManager

        registry = SubTaskRegistry.for_workspace(self._workspace_path)
        record = registry.get_record(session_id, task_id)
        if record is None or registry.get_handle(session_id, task_id) is not None:
            await manager.resume_task(task_id, directive)
            return
        runtime = self._runtime_for_session(session_id)
        executor, _ = await self._build_executor(
            agent_id, session_id, runtime, channel_enable_async, reply_target, session_generation,
        )
        try:
            if reply_target is not None:
                self._async_push.binding_store.bind_session(session_id, reply_target)
                registry.register_pre_launch_binding(session_id, self._bind_subtask_reply_target)
            await self._register_session_wakeup(
                executor, registry, agent_id=agent_id, session_id=session_id, runtime=runtime,
                allowed_tools=None, channel_enable_async=channel_enable_async, session_generation=session_generation,
            )
            resume_manager = BackgroundTaskManager(session_id, workspace_path=self._workspace_path, executor=executor)
            await resume_manager.resume_task(task_id, directive)
        finally:
            await self._cleanup_executor(executor)

    async def _resolve_session_async_policy(
        self, session_id: str, *, agent_id: str, channel_enable_async: bool | None
    ):
        from aworld_cli.executors.local import resolve_local_async_policy

        agent = self._registry_cls.get_agent(agent_id)
        swarm = await self._get_swarm(agent) if agent is not None else None
        override = self._session_async_modes.get(session_id)
        return resolve_local_async_policy(
            swarm,
            cli_mode=None if override is not None else self._cli_async_mode,
            session_mode=override or self._async_session_store.get_async_mode(session_id),
            channel_enable_async=channel_enable_async,
            agent_enable_async=getattr(agent, "enable_async", None),
        )

    def _runtime_for_session(self, session_id: str) -> SessionSteeringRuntime:
        runtime = self._session_runtime_by_id.get(session_id)
        if runtime is None:
            runtime = SessionSteeringRuntime(workspace_path=str(self._workspace_path))
            self._session_runtime_by_id[session_id] = runtime
        return runtime

    def _queue_session_steering(
        self,
        *,
        runtime: SessionSteeringRuntime,
        session_id: str,
        text: str,
        strategy: SteeringStrategy = "enqueue",
    ) -> str:
        item = runtime.enqueue_session_steering(session_id, text, strategy=strategy)
        snapshot = runtime.steering_snapshot(session_id)
        log_queued_steering_event(
            workspace_path=runtime.workspace_path,
            session_id=session_id,
            task_id=snapshot.get("task_id") if isinstance(snapshot.get("task_id"), str) else None,
            steering_item=item,
        )
        return STEERING_CAPTURED_ACK

    def enqueue_session_steering(self, session_id: str, text: str, *, strategy: SteeringStrategy = "enqueue") -> bool:
        runtime = self._session_runtime_by_id.get(session_id)
        if (
            self._scheduler.get_slot_state(session_id) != "RUNNING_USER"
            or runtime is None or not runtime.steering_snapshot(session_id).get("active")
        ):
            return False
        self._queue_session_steering(runtime=runtime, session_id=session_id, text=text, strategy=strategy)
        return True

    def interrupt_session(
        self,
        session_id: str,
        *,
        text: str | None = None,
        target_task_id: str | None = None,
        target_run_id: str | None = None,
        target_task_epoch: int | None = None,
    ) -> bool:
        runtime = self._session_runtime_by_id.get(session_id)
        if runtime is None or self._scheduler.get_slot_state(session_id) != "RUNNING_USER":
            return False
        return runtime._steering.request_interrupt(
            session_id,
            target_task_id=target_task_id,
            target_run_id=target_run_id,
            target_task_epoch=target_task_epoch,
            text=text,
        )

    async def _run_with_session_steering(
        self,
        *,
        executor: Any,
        text: str,
        session_id: str,
        on_output: Callable[[Any], Any] | None = None,
    ) -> str:
        current_text = text
        result = ""
        runtime = getattr(executor, "_base_runtime", None)
        while True:
            if on_output is None:
                result = await executor.chat(current_text)
            else:
                result = await self._run_with_output_observer(
                    executor=executor,
                    text=current_text,
                    session_id=session_id,
                    on_output=on_output,
                )
            if runtime is None or not hasattr(runtime, "_steering"):
                return result

            follow_up_prompt, drained_items, _interrupt_requested = runtime._steering.consume_terminal_fallback(session_id)
            if not follow_up_prompt:
                return result

            context = getattr(executor, "context", None)
            log_applied_steering_event(
                workspace_path=getattr(context, "workspace_path", None) or getattr(runtime, "workspace_path", None),
                session_id=session_id,
                task_id=getattr(context, "task_id", None),
                steering_items=drained_items,
                checkpoint="gateway_follow_up",
            )
            current_text = follow_up_prompt

    async def _run_with_output_observer(
        self,
        *,
        executor: Any,
        text: str,
        session_id: str,
        on_output: Callable[[Any], Any],
    ) -> str:
        chunks: list[str] = []
        saw_chunk_output = False
        task = await executor._build_task(text, session_id=session_id)
        task_id = self._task_id(task, fallback=f"gateway-{session_id}")
        executor.context = getattr(task, "context", None)
        runtime = getattr(executor, "_base_runtime", None)
        steering = getattr(runtime, "_steering", None) if runtime is not None else None
        if steering is not None and session_id:
            steering.bind_active_task(session_id, task_id, task)
        outputs = Runners.streamed_run_task(task=task)
        if hasattr(outputs, "cancel_run_impl_task_on_cleanup"):
            outputs.cancel_run_impl_task_on_cleanup = False

        paused = False
        try:
            async with aclosing(outputs.stream_events()) as events:
                async for output in events:
                    callback_result = on_output(output)
                    if isawaitable(callback_result):
                        await callback_result

                    output_type = self._output_type(output)
                    if output_type == "chunk":
                        raw_chunk = getattr(output, "data", None)
                        tool_calls = getattr(raw_chunk, "tool_calls", None) or []
                        if tool_calls and await self._should_pause_for_queued_steering_checkpoint(
                            executor=executor,
                            task_id=task_id,
                            checkpoint="before_tool_call",
                            current_tool=self._tool_name_from_call(tool_calls[0]),
                            partial_answer="".join(chunks).strip(),
                        ):
                            paused = True
                            break

                    chunk = self._extract_visible_text(output)
                    if output_type == "message" and saw_chunk_output:
                        chunk = ""
                    if output_type == "chunk":
                        saw_chunk_output = True
                    if chunk:
                        chunks.append(chunk)

                    if output_type == "message" and await self._should_pause_for_queued_steering_checkpoint(
                        executor=executor,
                        task_id=task_id,
                        checkpoint="after_message_output",
                        current_tool=self._tool_name_from_output(output),
                        partial_answer="".join(chunks).strip(),
                    ):
                        paused = True
                        break

                    if output_type == "tool_call_result" and await self._should_pause_for_queued_steering_checkpoint(
                        executor=executor,
                        task_id=task_id,
                        checkpoint="after_tool_result",
                        current_tool=getattr(output, "tool_name", None),
                        partial_answer="".join(chunks).strip(),
                    ):
                        paused = True
                        break

            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError
            producer = getattr(outputs, "_run_impl_task", None)
            if (
                not paused and isinstance(producer, asyncio.Task)
                and getattr(task, "task_status", None) != TaskStatusValue.INTERRUPTED
            ):
                await asyncio.shield(producer)
            paused = paused or (
                steering is not None
                and getattr(task, "task_status", None) == TaskStatusValue.INTERRUPTED
                and steering.snapshot(session_id).get("interrupt_requested")
            )
            if not paused and isinstance(producer, asyncio.Task) and not producer.done():
                await asyncio.shield(producer)
        except asyncio.CancelledError:
            await self._persist_interrupted_stream(
                executor, task, outputs, text, "".join(chunks).strip(), reason="gateway_cancelled",
            )
            raise
        except Exception:
            producer = getattr(outputs, "_run_impl_task", None)
            if isinstance(producer, asyncio.Task) and not producer.done():
                producer.cancel()
                await asyncio.gather(producer, return_exceptions=True)
            raise

        if paused:
            answer = "".join(chunks).strip()
            await self._persist_interrupted_stream(
                executor, task, outputs, text, answer, reason="gateway_hard_steer",
            )
            return answer

        answer = self._extract_final_task_answer(outputs) or "".join(chunks).strip()
        persist_turn = getattr(executor, "_persist_session_turn", None)
        if callable(persist_turn) and getattr(outputs, "is_complete", True):
            await persist_turn(task, prompt=text, answer=answer)
        return answer

    @staticmethod
    async def _persist_interrupted_stream(executor, task, outputs, prompt, answer, *, reason: str) -> None:
        await finalize_interrupted_run(task, outputs, reason=reason)
        persist_turn = getattr(executor, "_persist_session_turn", None)
        if callable(persist_turn):
            await persist_turn(task, prompt=prompt, answer=answer, record_transcript=False)

    async def _stream_outputs(
        self,
        *,
        executor: Any,
        text: str,
        session_id: str,
    ) -> AsyncIterator[Any]:
        task = await executor._build_task(text, session_id=session_id)
        outputs = Runners.streamed_run_task(task=task)

        async for output in outputs.stream_events():
            yield output

    @staticmethod
    def _output_type(output: Any) -> str:
        output_type_getter = getattr(output, "output_type", None)
        return output_type_getter() if callable(output_type_getter) else ""

    @staticmethod
    def _extract_visible_text(output: Any) -> str:
        output_type = LocalCliAgentBackend._output_type(output)

        if output_type in {"tool_call", "tool_call_result", "finished_signal", "step"}:
            return ""

        if output_type == "message":
            response = getattr(output, "response", None)
            if isinstance(response, str):
                return response
            return LocalCliAgentBackend._extract_text_fields(output)

        if output_type in {"chunk", "default", ""}:
            return LocalCliAgentBackend._extract_text_fields(output)

        return ""

    @staticmethod
    def _extract_text_fields(output: Any) -> str:
        content = getattr(output, "content", None)
        if isinstance(content, str):
            return content

        payload = getattr(output, "payload", None)
        if isinstance(payload, str):
            return payload

        data = getattr(output, "data", None)
        if isinstance(data, str):
            return data
        if data is not None:
            data_content = getattr(data, "content", None)
            if isinstance(data_content, str):
                return data_content

        source = getattr(output, "source", None)
        if source is not None:
            source_content = getattr(source, "content", None)
            if isinstance(source_content, str):
                return source_content

        return ""

    @staticmethod
    def _extract_final_task_answer(outputs: Any) -> str:
        response_getter = getattr(outputs, "response", None)
        if not callable(response_getter):
            return ""
        task_response = response_getter()
        if task_response is None:
            return ""
        return LocalCliAgentBackend._coerce_final_answer(
            getattr(task_response, "answer", None)
        )

    @staticmethod
    def _coerce_final_answer(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, str):
            return value.strip()

        content = getattr(value, "content", None)
        if isinstance(content, str):
            return content.strip()

        return str(value).strip()

    @staticmethod
    def _tool_name_from_call(tool_call: Any) -> str | None:
        tool_data = getattr(tool_call, "data", tool_call)
        function = getattr(tool_data, "function", None)
        name = getattr(function, "name", None)
        return str(name).strip() if isinstance(name, str) and name.strip() else None

    @classmethod
    def _tool_name_from_output(cls, output: Any) -> str | None:
        tool_calls = getattr(output, "tool_calls", None)
        if tool_calls:
            return cls._tool_name_from_call(tool_calls[0])
        source = getattr(output, "source", None)
        source_tool_calls = getattr(source, "tool_calls", None)
        if source_tool_calls:
            return cls._tool_name_from_call(source_tool_calls[0])
        return None

    @staticmethod
    def _task_id(task: Any, *, fallback: str) -> str:
        task_id = getattr(task, "id", None)
        return str(task_id).strip() if isinstance(task_id, str) and task_id.strip() else fallback

    @staticmethod
    async def _should_pause_for_queued_steering_checkpoint(
        *,
        executor: Any,
        task_id: str,
        checkpoint: str,
        current_tool: str | None,
        partial_answer: str,
    ) -> bool:
        checker = getattr(executor, "_should_pause_for_queued_steering_checkpoint", None)
        if not callable(checker):
            return False
        return await checker(
            task_id=task_id,
            checkpoint=checkpoint,
            current_tool=current_tool,
            partial_answer=partial_answer,
        )


class GatewayRouter:
    def __init__(
        self,
        *,
        session_binding: SessionBinding,
        agent_resolver: AgentResolver,
        agent_backend: AgentBackend,
        command_bridge: CommandBridge | None = None,
        channels_config: ChannelConfigMap | None = None,
    ) -> None:
        self._session_binding = session_binding
        self._agent_resolver = agent_resolver
        self._agent_backend = agent_backend
        self._command_bridge = command_bridge or CommandBridge()
        self._channels_config = channels_config
        self.async_push_bridge = getattr(agent_backend, "async_push_bridge", None)
        try:
            parameters = signature(agent_backend.run).parameters.values()
        except (TypeError, ValueError):
            parameters = ()
        self._backend_accepts_extra_kwargs = any(p.kind == Parameter.VAR_KEYWORD for p in parameters)
        self._backend_keywords = {
            p.name for p in parameters if p.kind in (Parameter.KEYWORD_ONLY, Parameter.POSITIONAL_OR_KEYWORD)
        }

    def _backend_options(self, **kwargs) -> dict:
        return {
            key: value for key, value in kwargs.items()
            if self._backend_accepts_extra_kwargs or key in self._backend_keywords
        }

    async def handle_inbound(
        self,
        inbound: InboundEnvelope,
        *,
        channel_default_agent_id: str | None,
        explicit_agent_id: str | None = None,
        session_agent_id: str | None = None,
        matched_route_agent_id: str | None = None,
        on_output: Callable[[Any], Any] | None = None,
        channel_enable_async: bool | None = None,
        on_session_resolved: Callable[[str], None] | None = None,
    ) -> OutboundEnvelope:
        logger.info(
            "Gateway router inbound "
            f"channel={inbound.channel} conversation={inbound.conversation_id} "
            f"message_id={inbound.message_id} sender={inbound.sender_id}"
        )
        resolved_agent_id = self._agent_resolver.resolve(
            explicit_agent_id=explicit_agent_id,
            session_agent_id=session_agent_id,
            channel_default_agent_id=channel_default_agent_id,
            matched_route_agent_id=matched_route_agent_id,
        )
        session_binding_conversation_id = inbound.conversation_id
        metadata_override = inbound.metadata.get(SESSION_BINDING_CONVERSATION_ID_METADATA_KEY)
        if isinstance(metadata_override, str) and metadata_override.strip():
            session_binding_conversation_id = metadata_override.strip()
        session_id = self._session_binding.build(
            agent_id=resolved_agent_id,
            channel=inbound.channel,
            account_id=inbound.account_id,
            conversation_type=inbound.conversation_type,
            conversation_id=session_binding_conversation_id,
        )
        if on_session_resolved is not None:
            on_session_resolved(session_id)
        logger.info(
            "Gateway router resolved "
            f"agent={resolved_agent_id} session={session_id} "
            f"channel={inbound.channel} conversation={inbound.conversation_id}"
        )
        router_on_output = on_output
        if channel_enable_async is None:
            channel = getattr(self._channels_config, inbound.channel, None)
            channel_enable_async = getattr(channel, "enable_async", None)
        channel_kwargs = {}
        generation = 0
        target = None
        if channel_enable_async is not None:
            channel_kwargs.update(self._backend_options(channel_enable_async=channel_enable_async))
        if inbound.channel == "wechat":
            generation = int(inbound.metadata.get("session_generation") or 0)
            target = ChannelReplyTarget(
                channel=inbound.channel, account_id=inbound.account_id,
                conversation_type=inbound.conversation_type, chat_id=inbound.conversation_id,
                sender_id=inbound.sender_id, session_id=session_id, session_generation=generation,
                agent_id=resolved_agent_id,
            )
            channel_kwargs.update(self._backend_options(reply_target=target, session_generation=generation))

        command_runtime = None
        if is_session_control_command(inbound.text):
            build_runtime = getattr(self._agent_backend, "session_control_runtime", None)
            if callable(build_runtime):
                command_runtime = build_runtime(
                    agent_id=resolved_agent_id, channel_enable_async=channel_enable_async,
                    session_id=session_id, reply_target=target, session_generation=generation,
                )
            else:
                build_runtime = getattr(self._agent_backend, "async_command_runtime", None)
                if callable(build_runtime):
                    command_runtime = build_runtime(
                        agent_id=resolved_agent_id, channel_enable_async=channel_enable_async,
                    )

        async def _execute_prompt_command(
            *,
            prompt: str,
            allowed_tools: list[str] | None,
            on_output: Callable[[Any], Any] | None = None,
        ) -> str:
            backend_run_kwargs = {
                "agent_id": resolved_agent_id,
                "session_id": session_id,
                "text": prompt,
                **self._backend_options(allowed_tools=allowed_tools),
                **channel_kwargs,
            }
            output_callback = on_output if on_output is not None else router_on_output
            if output_callback is not None:
                backend_run_kwargs.update(self._backend_options(on_output=output_callback))
            return await self._agent_backend.run(**backend_run_kwargs)

        command_result = await self._command_bridge.execute(
            text=inbound.text,
            cwd=str(self.async_push_bridge.workspace_path if command_runtime and self.async_push_bridge else Path.cwd()),
            session_id=session_id,
            prompt_executor=_execute_prompt_command,
            on_output=on_output,
            **({"runtime": command_runtime} if command_runtime is not None else {}),
        )
        if command_result.handled:
            outbound = OutboundEnvelope(
                channel=inbound.channel,
                account_id=inbound.account_id,
                conversation_id=inbound.conversation_id,
                reply_to_message_id=inbound.message_id,
                text=command_result.text,
            )
            logger.info(
                "Gateway router command handled "
                f"channel={inbound.channel} conversation={inbound.conversation_id} "
                f"command={command_result.command_name or 'unknown'}"
            )
            return outbound

        backend_run_kwargs = {
            "agent_id": resolved_agent_id,
            "session_id": session_id,
            "text": inbound.text,
            **channel_kwargs,
        }
        if on_output is not None:
            backend_run_kwargs.update(self._backend_options(on_output=on_output))
        try:
            response_text = await self._agent_backend.run(**backend_run_kwargs)
        except Exception as exc:
            logger.exception(
                "Gateway router backend failed "
                f"agent={resolved_agent_id} session={session_id} error={exc}"
            )
            raise

        outbound_metadata = dict(inbound.metadata)
        outbound_metadata.pop(SESSION_BINDING_CONVERSATION_ID_METADATA_KEY, None)
        outbound = OutboundEnvelope(
            channel=inbound.channel,
            account_id=inbound.account_id,
            conversation_id=inbound.conversation_id,
            reply_to_message_id=inbound.message_id,
            text=response_text,
            metadata=outbound_metadata,
        )
        logger.info(
            "Gateway router outbound "
            f"channel={outbound.channel} conversation={outbound.conversation_id} "
            f"reply_to={outbound.reply_to_message_id} chars={len(outbound.text)}"
        )
        return outbound
