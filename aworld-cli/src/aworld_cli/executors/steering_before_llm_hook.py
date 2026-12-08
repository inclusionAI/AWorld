from collections import Counter

from aworld.core.async_subtask import SessionMailbox, reconcile_mailbox_to_memory
from aworld.core.context.compiler import ContextObservationSidecar
from aworld.core.event.base import Message
from aworld.memory.main import MemoryFactory
from aworld.memory.models import MemoryHumanMessage, MessageMetadata
from aworld.runners.hook.hook_factory import HookFactory
from aworld.runners.hook.hooks import PreLLMCallHook

from ..steering.context_adapter import adapt_applied_steering
from ..steering.observability import log_applied_steering_event


@HookFactory.register(name="SteeringBeforeLlmHook")
class SteeringBeforeLlmHook(PreLLMCallHook):
    async def exec(self, message: Message, context=None) -> Message:
        steering = getattr(context, "_aworld_cli_steering", None) if context is not None else None
        session_id = getattr(context, "session_id", None) if context is not None else None
        if not session_id:
            return message

        payload = message.payload if isinstance(message.payload, dict) else {}
        if "messages" not in payload:
            return message

        snapshot = getattr(steering, "snapshot", None)
        if callable(snapshot) and snapshot(session_id).get("interrupt_requested"):
            return message

        existing_update = message.headers.get("updated_input")
        if isinstance(existing_update, dict) and "messages" in existing_update:
            payload = existing_update
        updated_messages = list(payload.get("messages") or [])
        await self._project_mailbox(message, context, session_id, updated_messages)
        drained = steering.drain_for_checkpoint(session_id) if steering is not None else []
        if not drained:
            return message

        projected_ids = set(message.headers.get("_aworld_steering_projected_ids") or ())
        try:
            projected_ids.update(
                await self._persist_steering(context, session_id, drained, updated_messages)
            )
            for item in drained:
                if item.steer_id not in projected_ids:
                    updated_messages.append({"role": "user", "content": item.text})
                    projected_ids.add(item.steer_id)
            mark_applied = getattr(steering, "mark_applied", None)
            if callable(mark_applied):
                mark_applied(session_id, drained)
        except BaseException:
            retry_committed = getattr(steering, "retry_committed", None)
            if callable(retry_committed):
                retry_committed(session_id, drained)
            raise

        message.headers["updated_input"] = {**payload, "messages": updated_messages}
        message.headers["_aworld_steering_projected_ids"] = list(projected_ids)
        log_applied_steering_event(
            workspace_path=getattr(context, "workspace_path", None),
            session_id=session_id,
            task_id=getattr(context, "task_id", None),
            steering_items=drained,
            checkpoint="before_llm_call",
        )

        publisher = getattr(context, "publish_context_observation", None)
        if callable(publisher):
            source_identity = (
                f"aworld-cli://steering/{session_id}/"
                f"task-{getattr(context, 'task_id', 'unknown')}"
            )
            publisher(
                ContextObservationSidecar.from_adapter_result(
                    owner="cli.applied_steering",
                    namespace=session_id,
                    source_identity=source_identity,
                    result=adapt_applied_steering(
                        drained,
                        source_identity=source_identity,
                        task_epoch=context.task_epoch,
                        session_id=session_id,
                        task_id=context.task_id,
                    ),
                )
            )

        return message

    @staticmethod
    def _memory_identity(context):
        get_task = getattr(context, "get_task", None)
        task = get_task() if callable(get_task) else None
        task_id = getattr(task, "id", None) or getattr(context, "task_id", None)
        user_id = getattr(task, "user_id", None) or getattr(context, "user_id", None) or "user"
        agent_info = getattr(context, "agent_info", None)
        if isinstance(agent_info, dict):
            agent_id = agent_info.get("current_agent_id")
            agent_name = agent_info.get("current_agent_name")
        else:
            agent_id = getattr(agent_info, "current_agent_id", None)
            agent_name = getattr(agent_info, "current_agent_name", None)
        root_agent = getattr(getattr(task, "swarm", None), "communicate_agent", None)
        if isinstance(root_agent, (list, tuple)):
            root_agent = next(iter(root_agent), None)
        root_id = getattr(root_agent, "id", None)
        root_id = root_id() if callable(root_id) else root_id
        task_input = getattr(context, "task_input_object", None)
        agent_id = agent_id or getattr(task_input, "agent_id", None) or root_id
        if not agent_name and agent_id == root_id:
            agent_name = getattr(root_agent, "name", None)
            agent_name = agent_name() if callable(agent_name) else agent_name
        return task_id, user_id, agent_id, agent_name or agent_id

    async def _project_mailbox(self, message, context, session_id, messages):
        if "__sub__" in session_id:
            return
        workspace_path = getattr(context, "workspace_path", None)
        if not SessionMailbox(workspace_path).path_for(session_id).is_file():
            return
        task_id, user_id, agent_id, agent_name = self._memory_identity(context)
        if not agent_id or not task_id:
            return
        delivered = await reconcile_mailbox_to_memory(
            workspace_path, session_id, user_id, agent_id, agent_name, task_id,
            session_generation=getattr(context, "session_generation", None),
        )
        if not delivered:
            return
        projected = set(message.headers.get("_aworld_mailbox_projected_ids") or ())
        for envelope, notification in delivered:
            if envelope.envelope_id not in projected and not any(
                item.get("role") == "user" and item.get("content") == notification
                for item in messages
            ):
                messages.append({"role": "user", "content": notification})
            projected.add(envelope.envelope_id)
        update = message.headers.get("updated_input")
        if not isinstance(update, dict):
            update = message.payload
        message.headers["updated_input"] = {**update, "messages": messages}
        message.headers["_aworld_mailbox_projected_ids"] = sorted(projected)

    @staticmethod
    async def _persist_steering(context, session_id, items, messages) -> set[str]:
        task_id, user_id, agent_id, agent_name = SteeringBeforeLlmHook._memory_identity(context)
        if not agent_id or not task_id:
            return set()

        memory = MemoryFactory.instance()
        aliases = getattr(context, "session_memory_agent_ids", None) or {}
        agent_ids = {agent_id}
        for ids in aliases.values():
            if agent_id in ids:
                agent_ids.update(ids)
        history = sorted(
            (msg for identity in agent_ids for msg in memory.get_all(
                filters={"session_id": session_id, "agent_id": identity},
            ) or [] if isinstance(msg, MemoryHumanMessage)),
            key=lambda msg: msg.created_at,
        )
        # Provider messages omit memory metadata. Count identical user messages
        # so a retry cannot mistake an earlier prompt for the saved steering.
        projected_counts = Counter(
            msg["content"] for msg in messages
            if msg.get("role") == "user" and isinstance(msg.get("content"), str)
        )
        history_counts = Counter()
        persisted_ids = set()
        projected_ids = set()
        for msg in history:
            if not isinstance(msg.content, str):
                continue
            history_counts[msg.content] += 1
            steer_id = (msg.metadata.get("ext_info") or {}).get("steer_id")
            if steer_id:
                persisted_ids.add(steer_id)
                if projected_counts[msg.content] >= history_counts[msg.content]:
                    projected_ids.add(steer_id)

        get_memory_config = getattr(context, "get_agent_memory_config", None)
        memory_config = get_memory_config(agent_id) if callable(get_memory_config) else None
        for item in items:
            if item.steer_id in persisted_ids:
                continue
            human_msg = MemoryHumanMessage(
                content=item.text,
                metadata=MessageMetadata(
                    session_id=session_id,
                    user_id=user_id,
                    task_id=task_id,
                    agent_id=agent_id,
                    agent_name=agent_name or agent_id,
                    ext_info={
                        "steer_id": item.steer_id,
                        "steer_sequence": item.sequence,
                        "steer_strategy": item.strategy,
                        "source": "soft_steer",
                    },
                ),
                memory_type="message",
            )
            await memory.add(human_msg, agent_memory_config=memory_config)
            persisted_ids.add(item.steer_id)
        return projected_ids
