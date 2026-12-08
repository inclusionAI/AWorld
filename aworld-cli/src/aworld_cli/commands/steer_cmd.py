from __future__ import annotations

from aworld.core.async_subtask import SubTaskRegistry
from aworld.core.tool.builtin.spawn_subagent_tool import interrupt_registered_subtask
from aworld_cli.core.command_system import Command, CommandContext, register_command

from .tasks import command_task_manager


def parse_steering_directive(arguments: str) -> tuple[str, str]:
    words = arguments.split(maxsplit=1)
    if words and words[0] in {"--interrupt", "-i"}:
        return "interrupt", words[1] if len(words) == 2 else ""
    return "enqueue", arguments.strip()


@register_command
class SteerCommand(Command):
    name = "steer"
    description = "Steer the active session turn or a background subtask"
    command_type = "tool"

    async def execute(self, context: CommandContext) -> str:
        arguments = context.user_args.split(maxsplit=2)
        if arguments and arguments[0] == "task":
            if len(arguments) != 3:
                return "Usage: /steer task <task-id> [--interrupt] <directive>"
            strategy, directive = parse_steering_directive(arguments[2])
            if not directive:
                return "Usage: /steer task <task-id> [--interrupt] <directive>"
            manager = command_task_manager(context)
            if manager is None:
                return "No active session."
            try:
                await manager.steer_task(arguments[1], directive, strategy=strategy)
            except ValueError as exc:
                return str(exc)
            return f"Steered background subagent task {arguments[1]}."

        strategy, directive = parse_steering_directive(context.user_args)
        if not directive:
            return "Usage: /steer [--interrupt] <directive>"
        enqueue = getattr(context.runtime, "enqueue_session_steering", None)
        if not context.session_id or not callable(enqueue) or not enqueue(
            context.session_id, directive, strategy=strategy,
        ):
            return "无正在运行的会话轮次。"
        return f"Steering queued ({strategy})."


@register_command
class InterruptCommand(Command):
    name = "interrupt"
    description = "Interrupt the active session turn or pause a background subtask"
    command_type = "tool"

    async def execute(self, context: CommandContext) -> str:
        directive = context.user_args.strip()
        arguments = directive.split()
        if arguments and arguments[0] == "task":
            if len(arguments) != 2:
                return "Usage: /interrupt task <task-id>"
            task_id = arguments[1]
            workspace = getattr(context.runtime, "workspace_path", None) or context.cwd
            registry = SubTaskRegistry.for_workspace(workspace)
            record = registry.get_record(context.session_id, task_id)
            if record is None or record.origin_source != "agent_spawn":
                return f"Background subagent task '{task_id}' not found."
            try:
                interrupt_registered_subtask(registry, record)
            except ValueError as exc:
                return str(exc)
            return f"Pause requested for background subagent task {task_id}."

        interrupt = getattr(context.runtime, "interrupt_session", None)
        if not context.session_id or not callable(interrupt) or not interrupt(
            context.session_id, text=directive or None,
        ):
            return "无正在运行的会话轮次。"
        return "已请求中断当前会话轮次。"
