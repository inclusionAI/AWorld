"""Async subagent controls for CLI invocations and sessions."""

from aworld.core.async_policy import ASYNC_MODES, resolve_effective_async_policy

from ..core.command_system import Command, CommandContext, register_command
from ..core.session_store import CliSessionStore

SESSION_CONTROL_COMMANDS = frozenset({"/async", "/tasks", "/steer", "/interrupt"})


def register_async_options(parser) -> None:
    options = parser.add_mutually_exclusive_group()
    options.add_argument(
        "--async", dest="async_mode", nargs="?", const="on", choices=ASYNC_MODES,
        default=None, help="Enable async subagents and optionally select their backend.",
    )
    options.add_argument(
        "--no-async", action="store_true", default=False, help="Disable async subagents.",
    )


def cli_async_mode(args) -> str | None:
    return "off" if getattr(args, "no_async", False) else getattr(args, "async_mode", None)


def cancel_background_subagent_command(context: CommandContext) -> str | None:
    args = context.user_args.split()
    if not args or args[0] != "cancel" or not context.session_id or context.background_task_manager:
        return None
    if getattr(context.runtime, "background_task_manager", None) is not None:
        return None
    task_ids = [item for item in args[1:] if item not in {"--yes", "-y"}]
    if len(task_ids) != 1:
        return None
    from aworld.core.tool.builtin.spawn_subagent_tool import cancel_session_background_subagent

    task_id = task_ids[0]
    result = cancel_session_background_subagent(context.session_id, task_id, workspace_path=context.cwd)
    if result is None:
        return None
    if result:
        return f"Cancelled background subagent task {task_id}."
    return f"Background subagent task {task_id} has already finished."


def is_async_session_command(text: str) -> bool:
    parts = text.split()
    return bool(parts and parts[0] == "/async")


def is_session_control_command(text: str) -> bool:
    parts = text.split(maxsplit=1)
    return bool(parts and parts[0] in SESSION_CONTROL_COMMANDS)


@register_command
class AsyncCommand(Command):
    @property
    def name(self) -> str:
        return "async"

    @property
    def description(self) -> str:
        return "Show or set async subagent execution for this session"

    @property
    def command_type(self) -> str:
        return "tool"

    @property
    def completion_items(self) -> dict[str, str]:
        return {
            "/async status": "Show the async policy for this session",
            "/async on": "Enable async subagents",
            "/async off": "Disable async subagents",
            "/async local": "Select the local backend",
            "/async distributed": "Select the distributed backend",
        }

    async def execute(self, context: CommandContext) -> str:
        mode = context.user_args.strip().lower() or "status"
        if mode not in (*ASYNC_MODES, "status"):
            return "Usage: /async [on|off|local|distributed|status]"
        session_id = context.session_id
        if not session_id:
            return "No active session."

        owner = context.executor or context.runtime
        store = getattr(owner, "_async_session_store", None) or CliSessionStore(
            root=context.cwd if getattr(context.runtime, "headless", False) else None,
        )
        if mode != "status":
            store.set_async_mode(
                session_id, mode, cwd=context.cwd,
                agent_name=getattr(owner, "_async_agent_name", None),
            )
            set_mode = getattr(owner, "set_session_async_mode", None)
            if callable(set_mode):
                set_mode(session_id, mode)

        stored_mode = store.get_async_mode(session_id)
        resolve = getattr(owner, "resolve_session_async_policy", None)
        policy = (
            await resolve(session_id)
            if callable(resolve)
            else resolve_effective_async_policy(session_mode=stored_mode)
        )
        state = "on" if policy.enabled else "off"
        status = (
            f"Session {session_id}\n"
            f"async_mode={stored_mode or 'inherit'}\n"
            f"effective={state}, backend={policy.backend}, source={policy.source}"
        )
        if mode == "off":
            status += (
                "\nNew background dispatches are disabled. In-flight tasks can finish "
                "or be cancelled with /tasks cancel <task-id>."
            )
        return status
