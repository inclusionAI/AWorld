import asyncio
import copy
import datetime
import time
import traceback
from typing import Optional

from pydantic import BaseModel, ConfigDict

from aworld.checkpoint import (
    BaseCheckpointRepository,
    create_checkpoint,
    CheckpointMetadata,
    Checkpoint,
    VersionUtils,
)
from aworld.core.async_policy import get_effective_async_policy
from aworld.core.context.session_resume import (
    CheckpointScope,
    CheckpointVersionConflictError,
    ResumeManifest,
    ResumeOutcome,
    SessionResumeService,
    encode_checkpoint_json,
)
from aworld.core.memory import AgentMemoryConfig
from aworld.logs.util import logger
from aworld.memory.main import MemoryFactory
from aworld.memory.models import (
    UserProfile,
    MemoryMessage,
    MemoryHumanMessage,
    MemoryAIMessage,
    MessageMetadata,
    ConversationSummary,
)
from aworld.models.llm import acall_llm_model
from aworld.output import WorkSpace
from .checkpoint.workspace import WorkspaceCheckpointRepository, CheckpointArtifact
from .config import AmniConfigFactory, AmniContextConfig
from .prompt.formatter.task_formatter import TaskFormatter
from .prompt.prompts import AMNI_CONTEXT_PROMPT
from .state import TaskInput, TaskOutput, Summary
from .utils import jsonplus
from .worksapces import workspace_repo
from ...task import TaskStatusValue


class ContextManager(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    checkpoint_repo: BaseCheckpointRepository | None = None

    def __init__(self, checkpoint_repo: BaseCheckpointRepository | None = None):
        super().__init__()
        self._memory = MemoryFactory.instance()
        self.checkpoint_repo = checkpoint_repo or WorkspaceCheckpointRepository(
            workspaces=workspace_repo
        )

    ###########################  Memory Backend ###########################

    async def get_user_similar_task(
        self, task_input: TaskInput
    ) -> Optional[list[MemoryMessage]]:
        """
        get user similar history from memory
        if user has similar history, return the history
        if not, return None

        Args:
            task_input: current task input

        Returns:
            list[MemoryMessage]: user similar history

        """

        # 1. get most similar session_id
        similar_conversation = self._memory.search(
            task_input.task_content,
            memory_type="conversation_summary",
            filters={"user_id": task_input.user_id, "agent_id": task_input.agent_id},
        )
        if (
            not similar_conversation
            or not len(similar_conversation) > 0
            and not isinstance(similar_conversation[0], ConversationSummary)
        ):
            return []
        session_id = similar_conversation[0].session_id

        # 2. Get historical conversation by session_id
        session_messages = self._memory.get_all(
            filters={
                "user_id": task_input.user_id,
                "agent_id": task_input.agent_id,
                "session_id": session_id,
                "memory_type": ["init", "message"],
            }
        )
        logger.info(
            f"retrival similar task {task_input.task_content} -> {session_messages}"
        )
        return session_messages

    async def get_user_profiles(
        self, task_input: TaskInput
    ) -> Optional[list[UserProfile]]:
        # get cur user profile
        # rela_user_profiles = await self._memory.retrival_user_profile(task_input.user_id, task_input.origin_user_input)
        # ALL IN
        rela_user_profiles = self._memory.get_all(
            filters={"memory_type": "user_profile", "user_id": task_input.user_id}
        )
        profile_items = []
        if rela_user_profiles:
            profile_items = [item for item in rela_user_profiles if item is not None]
        return profile_items

    async def get_task_histories(
        self, task_input: TaskInput, last_rounds: int = 3
    ) -> Optional[list[MemoryMessage]]:
        if not task_input.agent_id:
            return []
        # get cur session history
        return self._memory.get_last_n(
            last_rounds,
            filters={
                "user_id": task_input.user_id,
                "session_id": task_input.session_id,
                "agent_id": task_input.agent_id,
            },
        )

    async def _get_memory_config(self, agent_id):
        return AgentMemoryConfig()

    async def save_context(
        self, context: "ApplicationContext", **kwargs
    ) -> Optional[Checkpoint]:
        """Commit conversation memory before measuring the checkpoint watermark."""
        # Refresh can run independently, but the checkpoint must see committed memory.
        async def save_checkpoint():
            await self._save_conversations_to_memory(context, **kwargs)
            return await self._save_context_checkpoint_async(context, **kwargs)

        checkpoint, _ = await asyncio.gather(save_checkpoint(), self._refresh_workspace(context))

        logger.info(
            f"[ContextManager] save context finished, session {context.session_id}, task {context.task_id}"
        )
        return checkpoint

    async def _refresh_workspace(self, context: "ApplicationContext") -> None:
        """Refresh workspace."""
        await context.refresh_working_dir()

    async def _save_conversations_to_memory(
        self, context: "ApplicationContext", **kwargs
    ) -> None:
        """Save user input and task result to memory."""
        task_input = getattr(context, "task_input_object", None)
        agent_id = getattr(task_input, "agent_id", None)
        if not agent_id:
            logger.info(
                "[ContextManager] skip task memory persistence without agent id, "
                f"session {context.session_id}, task {context.task_id}"
            )
            return

        metadata = self._build_memory_message_metadata(task_input)
        memory = self._memory
        existing = []
        root_agent_name = task_input.metadata.get("session_root_agent_name")
        if root_agent_name:
            memory = MemoryFactory.instance()
            aliases = context.session_memory_agent_ids.get(root_agent_name, [agent_id])
            try:
                existing = [
                    item for item in memory.get_all(filters={
                        "user_id": task_input.user_id,
                        "session_id": task_input.session_id,
                        "task_id": task_input.task_id,
                        "memory_type": ["init", "message"],
                    })
                    if item.agent_id in aliases
                ]
            except Exception as exc:
                logger.warning(f"Could not read committed turn memory for {task_input.task_id}: {exc}")
                return

        if not any(isinstance(item, MemoryHumanMessage) for item in existing):
            await memory.add(
                MemoryHumanMessage(content=task_input.task_content, metadata=metadata)
            )
        if not any(isinstance(item, MemoryAIMessage) and not item.tool_calls for item in existing):
            content = context.task_output or await TaskFormatter.format_task_history(context)
            await memory.add(MemoryAIMessage(content=content, metadata=metadata))
        logger.info(
            f"[ContextManager] add task result to memory, session {context.session_id}, task {context.task_id}"
        )

        # Create async task for conversation summary with logging and callback
        # task_id = f"summary_{context.session_id}_{context.task_id}_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}"

        # Start the async task
        # asyncio.create_task(summary_task_with_callback())
        # logger.info(
        #     f"[ContextManager] Created async summary task: {task_id}, session {context.session_id}, task {context.task_id}")

    async def summary_task_with_callback(self, task_id, context, metadata):
        start_time = datetime.datetime.now()
        try:
            logger.info(
                f"[ContextManager] [{task_id}] Starting conversation summary task, session {context.session_id}, task {context.task_id}"
            )
            await self._add_conversations_summary(context, copy.deepcopy(metadata))

            end_time = datetime.datetime.now()
            duration = (end_time - start_time).total_seconds()
            logger.info(
                f"[ContextManager] [{task_id}] Conversation summary task completed successfully, session {context.session_id}, task {context.task_id}, duration: {duration:.2f}s"
            )

            # Callback after successful completion
            await self._on_summary_completed(context, metadata, task_id, duration)

        except Exception as err:
            end_time = datetime.datetime.now()
            duration = (end_time - start_time).total_seconds()
            logger.error(
                f"[ContextManager] [{task_id}] Conversation summary task failed, session {context.session_id}, task {context.task_id}, duration: {duration:.2f}s, error: {err}"
            )
            # Callback after failure
            await self._on_summary_failed(context, metadata, err, task_id, duration)

    async def _add_conversations_summary(
        self, context: "ApplicationContext", summary_metadata: MessageMetadata
    ) -> None:
        """Add conversations summary to memory."""
        summary_metadata.task_id = None
        messages = self._memory.get_all(
            filters={
                "agent_id": summary_metadata.agent_id,
                "user_id": summary_metadata.user_id,
                "session_id": summary_metadata.session_id,
                "memory_type": ["message", "init"],
            }
        )

        conversation_content = ""
        for message in messages:
            conversation_content += f"{message.to_openai_message()}\n"

        prompt = AMNI_CONTEXT_PROMPT["SUMMARY_CONVERSATION"].format(
            conversation_content=conversation_content
        )
        try:
            response = await acall_llm_model(
                self._memory._llm_instance, [{"role": "user", "content": prompt}]
            )
            summary = jsonplus.parse_json_to_model(response.content, Summary)
            conversation_summary = ConversationSummary(
                context.user_id,
                context.session_id,
                summary.summary_content,
                metadata=summary_metadata,
            )
            await self._memory.add(conversation_summary)
            logger.info(
                f"[ContextManager] add conversations summary to memory, session {context.session_id}, task {context.task_id}, summary {summary.summary_content[:100]}"
            )
        except Exception as err:
            logger.warning(
                f"[ContextManager] add conversations summary to memory failed, session {context.session_id}, task {context.task_id}, error {err}, traceback {traceback.format_exc()}"
            )

    async def _on_summary_completed(
        self,
        context: "ApplicationContext",
        metadata: MessageMetadata,
        task_id: str,
        duration: float,
    ) -> None:
        """Callback method called after conversation summary is completed successfully."""
        try:
            logger.info(
                f"[ContextManager] [{task_id}] Summary completion callback triggered, session {context.session_id}, task {context.task_id}"
            )

            # Add any post-completion logic here
            # For example: update status, trigger notifications, etc.

            # Log completion metrics with performance data
            logger.info(
                f"[ContextManager] [{task_id}] Summary completion metrics - session: {context.session_id}, task: {context.task_id}, duration: {duration:.2f}s, timestamp: {datetime.datetime.now()}"
            )

            # You can add more post-completion logic here:
            # - Update task status in database
            # - Send completion notification
            # - Update performance metrics
            # - Trigger next workflow step

        except Exception as callback_err:
            logger.error(
                f"[ContextManager] [{task_id}] Summary completion callback failed, session {context.session_id}, task {context.task_id}, error: {callback_err}"
            )

    async def _on_summary_failed(
        self,
        context: "ApplicationContext",
        metadata: MessageMetadata,
        error: Exception,
        task_id: str,
        duration: float,
    ) -> None:
        """Callback method called after conversation summary fails."""
        try:
            logger.error(
                f"[ContextManager] [{task_id}] Summary failure callback triggered, session {context.session_id}, task {context.task_id}, error: {error}"
            )

            # Add any failure handling logic here
            # For example: retry logic, error reporting, etc.

            # Log failure metrics with performance data
            logger.error(
                f"[ContextManager] [{task_id}] Summary failure metrics - session: {context.session_id}, task: {context.task_id}, duration: {duration:.2f}s, error: {error}, timestamp: {datetime.datetime.now()}"
            )

            # You can add more failure handling logic here:
            # - Retry the summary task
            # - Send error notification
            # - Update error metrics
            # - Fallback to alternative processing

        except Exception as callback_err:
            logger.error(
                f"[ContextManager] [{task_id}] Summary failure callback failed, session {context.session_id}, task {context.task_id}, callback error: {callback_err}"
            )

    async def _save_context_checkpoint_async(
        self, context: "ApplicationContext", **kwargs
    ) -> Checkpoint:
        """Save a context checkpoint before reporting snapshot completion."""

        checkpoint = await self.save_context_checkpoint(context, **kwargs)
        logger.info(
            f"[ContextManager] save checkpoint finished, session {context.session_id}, task {context.task_id}"
        )
        return checkpoint

    def _build_memory_message_metadata(self, input: TaskInput) -> MessageMetadata:
        return MessageMetadata(
            user_id=input.user_id,
            session_id=input.session_id,
            task_id=input.task_id,
            agent_id=input.agent_id,
            agent_name=input.metadata.get("session_root_agent_name") or input.model,
            origin_user_input=input.origin_user_input,
        )

    ###########################  Checkpoint Backend ###########################

    async def save_context_checkpoint(
        self,
        context: "ApplicationContext",
        *,
        cache_boundary: bool = True,
        expected_version: int | None = None,
        resume_manifest: ResumeManifest | None = None,
        **kwargs,
    ) -> Checkpoint:
        start = time.time()
        logger.info(
            f"[ContextManager] Saving checkpoint for session {context.session_id}, task {context.task_id}"
        )
        session_id = context.session_id
        task_id = context.task_id

        from aworld.core.context.compiler import LifecycleAction

        if cache_boundary:
            context.advance_context_lifecycle(LifecycleAction.CHECKPOINT)
        # Use new Context functionality to create complete session state snapshot
        values = context.to_dict(strict=True)

        # Add additional parameters
        values.update(kwargs)

        scope = context.task_input_object.checkpoint_scope
        if resume_manifest is None and context.resume_manifest.agent_ids_by_name:
            resume_manifest = SessionResumeService.checkpoint_manifest(context, MemoryFactory.instance())
        metadata = CheckpointMetadata(
            session_id=session_id, task_id=task_id, checkpoint_scope_id=scope.scope_id,
            resume_manifest=resume_manifest.model_dump() if resume_manifest else None,
        )
        if isinstance(self.checkpoint_repo, WorkspaceCheckpointRepository):
            checkpoint = create_checkpoint(values=values, metadata=metadata)
            policy = get_effective_async_policy(context)
            await self.checkpoint_repo.aput(
                checkpoint,
                workspace=context.workspace,
                scope=scope,
                auto_version=True,
                expected_version=expected_version,
                retention=policy.checkpoint_retention if policy else 3,
            )
        else:
            metadata.session_id = scope.scope_id
            last_checkpoint = await self.checkpoint_repo.aget_by_session(scope.scope_id)
            head_version = last_checkpoint.version if last_checkpoint else 0
            if expected_version is not None and expected_version != head_version:
                raise CheckpointVersionConflictError(
                    f"Expected checkpoint head {expected_version}, found {head_version}"
                )
            checkpoint = create_checkpoint(
                values=values,
                metadata=metadata,
                version=VersionUtils.get_next_version(head_version),
            )
            encode_checkpoint_json(checkpoint)
            await self.checkpoint_repo.aput(checkpoint)

        logger.info(
            f"[ContextManager] Complete checkpoint saved for session {metadata.session_id}, task {metadata.task_id}, use {int(time.time() - start)}s"
        )

        return checkpoint

    async def get_session_workspace(
        self, scope_id: str, *, scope: CheckpointScope | None = None
    ) -> WorkSpace:
        if isinstance(self.checkpoint_repo, WorkspaceCheckpointRepository):
            return await self.checkpoint_repo.get_session_workspace(scope_id, scope=scope)
        return await workspace_repo.get_session_workspace(scope_id, scope=scope)

    async def restore_context_checkpoint(
        self, scope_id: str, *, context_config: AmniContextConfig | None = None,
        workspace: WorkSpace | None = None, task_input: TaskInput | None = None,
        scope: CheckpointScope | None = None,
    ) -> tuple[Optional["ApplicationContext"], ResumeOutcome]:
        from . import ApplicationContext
        from aworld.core.context.compiler import LifecycleAction

        checkpoint = None
        try:
            checkpoint = await self.aget_checkpoint(scope_id, workspace=workspace, scope=scope)
            if checkpoint is None:
                return None, ResumeOutcome("missing", scope_id)
            if workspace is None:
                workspace = await self.get_session_workspace(scope_id, scope=scope)
            context = ApplicationContext.from_dict(
                checkpoint.values, context_config=context_config or AmniConfigFactory.create(),
                workspace=workspace, strict=True,
            )
            if context.task_input_object.checkpoint_scope.scope_id != scope_id:
                raise ValueError("Checkpoint task input belongs to a different scope")
            manifest = ResumeManifest.model_validate(
                getattr(checkpoint.metadata, "resume_manifest", None) or {}
            )
        except (OSError, TypeError, ValueError, KeyError) as exc:
            warning = f"Invalid checkpoint for {scope_id}: {exc}"
            logger.warning(warning)
            return None, ResumeOutcome(
                "invalid", scope_id, checkpoint_version=checkpoint.version if checkpoint else None,
                warning=warning,
            )

        outcome = ResumeOutcome(
            "restored", scope_id, checkpoint_version=checkpoint.version,
            source_task_id=manifest.last_task_id or checkpoint.metadata.task_id or context.task_id,
            source_task_epoch=(
                manifest.last_task_epoch if manifest.last_task_epoch is not None else context.task_epoch
            ),
            agent_ids_by_name=manifest.agent_ids_by_name,
            memory_watermark=manifest.memory_watermark,
        )
        context.resume_outcome = outcome
        context.resume_manifest = manifest
        if task_input is not None:
            context.put("origin_task_input", context.task_input)
            context.put("origin_task_output", context.task_output)
            if task_input.task_id != context.task_id:
                context.advance_context_lifecycle(LifecycleAction.NEW_TASK)
            context.task_id = task_input.task_id
            context.task_state.set_task_input(task_input)
            context.task_state.set_task_output(TaskOutput())
        context.advance_context_lifecycle(LifecycleAction.RESUME)
        await context.init_working_dir()
        return context, outcome

    async def build_context_from_checkpoint(
        self, scope_id: str, *, context_config: AmniContextConfig | None = None,
        workspace: WorkSpace | None = None,
    ) -> Optional["ApplicationContext"]:
        context, _ = await self.restore_context_checkpoint(
            scope_id, context_config=context_config, workspace=workspace,
        )
        return context

    async def aget_checkpoint(
        self, session_id: str, *, workspace: WorkSpace | None = None,
        scope: CheckpointScope | None = None,
    ) -> Optional[Checkpoint]:
        if isinstance(self.checkpoint_repo, WorkspaceCheckpointRepository):
            return await self.checkpoint_repo.aget_by_session(
                session_id, workspace=workspace, scope=scope
            )
        return await self.checkpoint_repo.aget_by_session(session_id)

    def delete_checkpoint(self, session_id: str) -> None:
        self.checkpoint_repo.delete_by_session(session_id)
        logger.info(f"[ContextManager] Deleted checkpoint for session {session_id}")

    def list_checkpoints(self, **params) -> list:
        return self.checkpoint_repo.list(params)

    async def aget_checkpoint_artifact(
        self, context: "ApplicationContext", session_id: str
    ) -> Optional[CheckpointArtifact]:
        scope = context.task_input_object.checkpoint_scope
        checkpoint = await self.aget_checkpoint(session_id, workspace=context.workspace, scope=scope)
        if checkpoint and checkpoint.metadata and checkpoint.metadata.artifact_id:
            return CheckpointArtifact(
                content=checkpoint.model_dump(), artifact_id=checkpoint.metadata.artifact_id
            )
        return None
