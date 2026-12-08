from __future__ import annotations

import argparse
import asyncio
import os
import socket
from inspect import Parameter, signature
from pathlib import Path
from typing import Sequence

import uvicorn

from aworld_cli.core.boot_logging import enable_quiet_gateway_boot
from aworld_cli.top_level_commands.invocation import (
    find_command_index,
    parse_command_invocation_args,
)
from aworld_gateway import GATEWAY_DISPLAY_NAME
from aworld_gateway.agent_resolver import AgentResolver
from aworld_gateway.config import GatewayConfigLoader
from aworld_gateway.config import GatewayConfig
from aworld_gateway.http.artifact_service import ArtifactService
from aworld_gateway.http.server import create_gateway_app
from aworld_gateway.logging import (
    GATEWAY_CONSOLE_LOG_ENV,
    configure_gateway_logging,
    get_gateway_logger,
)
from aworld_gateway.registry import ChannelRegistry
from aworld_gateway.router import GatewayRouter, LocalCliAgentBackend
from aworld_gateway.runtime import GatewayRuntime
from aworld_gateway.session_binding import SessionBinding

GLOBAL_OPTIONS_WITH_VALUES = {
    "--agent",
    "--task",
    "--max-runs",
    "--max-cost",
    "--max-duration",
    "--completion-signal",
    "--completion-threshold",
    "--session_id",
    "--session-id",
    "--env-file",
    "--remote-backend",
    "--agent-dir",
    "--agent-file",
    "--skill-path",
    "--http-host",
    "--http-port",
    "--mcp-name",
    "--mcp-transport",
    "--mcp-host",
    "--mcp-port",
}


def build_gateway_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=f"{GATEWAY_DISPLAY_NAME} management commands",
        prog="aworld-cli gateway",
    )
    register_gateway_subcommands(parser)
    return parser


def register_gateway_subcommands(parser: argparse.ArgumentParser) -> None:
    from aworld_cli.commands.async_cmd import register_async_options

    register_async_options(parser)
    subparsers = parser.add_subparsers(
        dest="gateway_action",
        help="Gateway action to perform",
        required=True,
    )

    subparsers.add_parser("server", help="Start the gateway service")
    subparsers.add_parser("status", help="Show gateway status")

    channels_parser = subparsers.add_parser("channels", help="Channel operations")
    channel_subparsers = channels_parser.add_subparsers(
        dest="channels_action",
        required=True,
    )
    channel_subparsers.add_parser("list", help="List registered channels")


def build_gateway_global_parser() -> argparse.ArgumentParser:
    from aworld_cli.commands.async_cmd import register_async_options

    parser = argparse.ArgumentParser(add_help=False)
    register_async_options(parser)
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--remote-backend", action="append")
    parser.add_argument("--agent-dir", action="append")
    parser.add_argument("--agent-file", action="append")
    parser.add_argument("--skill-path", action="append")
    return parser


def parse_gateway_global_args(argv: Sequence[str]) -> argparse.Namespace:
    return parse_command_invocation_args(
        argv,
        command_name="gateway",
        parser=build_gateway_global_parser(),
        options_with_values=GLOBAL_OPTIONS_WITH_VALUES,
    )


def find_gateway_command_index(argv: Sequence[str]) -> int | None:
    return find_command_index(
        argv,
        command_name="gateway",
        options_with_values=GLOBAL_OPTIONS_WITH_VALUES,
    )


def extract_gateway_argv(argv: Sequence[str]) -> list[str]:
    gateway_index = find_gateway_command_index(argv)
    if gateway_index is None:
        return []
    return list(argv[gateway_index + 1 :])


def _load_gateway_config_read_only(base_dir: Path | str | None = None) -> GatewayConfig:
    resolved_base_dir = Path.cwd() if base_dir is None else Path(base_dir)
    loader = GatewayConfigLoader(base_dir=resolved_base_dir)
    if loader.config_path.exists():
        return loader.load_or_init()
    return GatewayConfig()


def _resolve_dingding_workspace_dir(*, base_dir: Path, config: GatewayConfig) -> Path:
    configured_workspace_dir = config.channels.dingding.workspace_dir
    configured_workspace_dir = (
        configured_workspace_dir.strip() if configured_workspace_dir is not None else None
    )
    if configured_workspace_dir:
        workspace_dir = Path(configured_workspace_dir).expanduser()
        if not workspace_dir.is_absolute():
            workspace_dir = base_dir / workspace_dir
    else:
        workspace_dir = base_dir / ".aworld" / "gateway" / "dingding"

    resolved_workspace_dir = workspace_dir.resolve()
    resolved_workspace_dir.mkdir(parents=True, exist_ok=True)
    config.channels.dingding.workspace_dir = str(resolved_workspace_dir)
    return resolved_workspace_dir


def _detect_gateway_host_ip() -> str | None:
    udp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        udp_socket.connect(("8.8.8.8", 80))
        detected_ip = udp_socket.getsockname()[0].strip()
        if detected_ip and detected_ip != "0.0.0.0":
            return detected_ip
    except OSError:
        pass
    finally:
        udp_socket.close()

    try:
        detected_ip = socket.gethostbyname(socket.gethostname()).strip()
    except OSError:
        return None
    if not detected_ip or detected_ip in {"0.0.0.0", "127.0.0.1"}:
        return None
    return detected_ip


def _resolve_gateway_public_base_url(config: GatewayConfig) -> str | None:
    configured_public_base_url = (
        str(config.gateway.public_base_url).strip()
        if config.gateway.public_base_url is not None
        else ""
    )
    if configured_public_base_url:
        return configured_public_base_url

    detected_ip = _detect_gateway_host_ip()
    if not detected_ip:
        return None
    return f"http://{detected_ip}:{config.gateway.port}"


def _build_artifact_service(
    *,
    base_dir: Path,
    config: GatewayConfig,
) -> ArtifactService | None:
    if not config.channels.dingding.enabled:
        return None
    try:
        workspace_dir = _resolve_dingding_workspace_dir(base_dir=base_dir, config=config)
    except OSError:
        return None
    return ArtifactService(
        public_base_url=_resolve_gateway_public_base_url(config),
        allowed_roots=[workspace_dir],
    )


def _suppress_gateway_console_logging() -> None:
    os.environ["AWORLD_DISABLE_CONSOLE_LOG"] = "true"
    os.environ[GATEWAY_CONSOLE_LOG_ENV] = "false"

    try:
        from aworld.logs import util as log_util
    except Exception:
        return

    aworld_logger = getattr(log_util, "logger", None)
    if aworld_logger is None or getattr(aworld_logger, "disable_console", False):
        return

    log_id = getattr(aworld_logger, "log_id", None)
    bound_logger = getattr(aworld_logger, "_logger", None)
    if log_id is not None and bound_logger is not None:
        try:
            bound_logger.remove(log_id)
        except Exception:
            pass

    file_log_config = getattr(aworld_logger, "file_log_config", None)
    if isinstance(file_log_config, dict):
        file_log_config = dict(file_log_config)

    aworld_logger.__init__(
        tag=getattr(aworld_logger, "tag", "aworld"),
        name=getattr(aworld_logger, "name", "AWorld"),
        console_level=getattr(aworld_logger, "console_level", "INFO"),
        formatter=getattr(aworld_logger, "formater", None),
        disable_console=True,
        file_log_config=file_log_config,
    )


def _restore_env_var(name: str, previous_value: str | None) -> None:
    if previous_value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = previous_value


def _configure_gateway_file_logging(*, base_dir: Path) -> Path:
    log_path = (base_dir / "logs" / "gateway.log").resolve()
    os.environ["AWORLD_GATEWAY_LOG_PATH"] = str(log_path)
    configure_gateway_logging(log_path=log_path)
    return log_path


def handle_gateway_status(base_dir: Path | str | None = None) -> dict[str, object]:
    config = _load_gateway_config_read_only(base_dir)
    runtime = GatewayRuntime(
        config=config,
        registry=ChannelRegistry(),
        router=None,
    )
    runtime_status = runtime.status()
    return {
        "default_agent_id": config.default_agent_id,
        "state": runtime_status["state"],
        "channels": runtime_status["channels"],
    }


def handle_gateway_channels_list(
    base_dir: Path | str | None = None,
) -> dict[str, dict[str, object]]:
    config = _load_gateway_config_read_only(base_dir)
    channel_meta = ChannelRegistry().list_channels()
    return {
        channel_id: {
            "label": meta["label"],
            "enabled": getattr(config.channels, channel_id).enabled,
            "implemented": meta["implemented"],
        }
        for channel_id, meta in channel_meta.items()
    }


async def serve_gateway(
    *,
    base_dir: Path | str | None,
    remote_backends: list[str] | None,
    local_dirs: list[str] | None,
    agent_files: list[str] | None,
    cli_mode: str | None = None,
) -> None:
    resolved_base_dir = Path.cwd() if base_dir is None else Path(base_dir)
    previous_disable_console_log = os.environ.get("AWORLD_DISABLE_CONSOLE_LOG")
    previous_gateway_console_log = os.environ.get(GATEWAY_CONSOLE_LOG_ENV)
    gateway_log_path: Path | None = None
    _suppress_gateway_console_logging()
    try:
        gateway_log_path = _configure_gateway_file_logging(base_dir=resolved_base_dir)
        gateway_logger = get_gateway_logger("cli")
        enable_quiet_gateway_boot()
        gateway_logger.info(
            "Gateway server boot starting "
            f"base_dir={resolved_base_dir.resolve()} log_path={gateway_log_path}"
        )

        from aworld_cli.main import load_all_agents

        await load_all_agents(
            remote_backends=remote_backends,
            local_dirs=local_dirs,
            agent_files=agent_files,
        )

        config = GatewayConfigLoader(base_dir=resolved_base_dir).load_or_init()
        artifact_service = _build_artifact_service(base_dir=resolved_base_dir, config=config)
        backend = LocalCliAgentBackend(cli_mode=cli_mode) if cli_mode is not None else LocalCliAgentBackend()
        router_parameters = signature(GatewayRouter).parameters
        router_options = {}
        if "channels_config" in router_parameters or any(
            parameter.kind == Parameter.VAR_KEYWORD for parameter in router_parameters.values()
        ):
            router_options["channels_config"] = config.channels
        router = GatewayRouter(
            session_binding=SessionBinding(),
            agent_resolver=AgentResolver(default_agent_id=config.default_agent_id),
            agent_backend=backend,
            **router_options,
        )
        runtime = GatewayRuntime(
            config=config,
            registry=ChannelRegistry(),
            router=router,
            artifact_service=artifact_service,
        )

        await runtime.start()
        gateway_logger.info(
            "Gateway runtime started "
            f"host={config.gateway.host} port={config.gateway.port}"
        )
        telegram_adapter = runtime.get_started_channel("telegram")
        app = create_gateway_app(
            runtime_status=runtime.status(),
            artifact_service=artifact_service,
            telegram_adapter=telegram_adapter,
            telegram_webhook_path=config.channels.telegram.webhook_path,
        )
        uvicorn_config = uvicorn.Config(
            app=app,
            host=config.gateway.host,
            port=config.gateway.port,
            log_level=str(os.getenv("AWORLD_GATEWAY_UVICORN_LOG_LEVEL") or "warning"),
        )
        server = uvicorn.Server(uvicorn_config)

        try:
            await server.serve()
        finally:
            gateway_logger.info("Gateway runtime stopping")
            await runtime.stop()
            gateway_logger.info("Gateway runtime stopped")
    finally:
        _restore_env_var("AWORLD_DISABLE_CONSOLE_LOG", previous_disable_console_log)
        _restore_env_var(GATEWAY_CONSOLE_LOG_ENV, previous_gateway_console_log)
        if gateway_log_path is not None:
            configure_gateway_logging(log_path=gateway_log_path)
