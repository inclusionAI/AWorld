from unittest.mock import AsyncMock, MagicMock, patch
import asyncio

import docker

with patch.object(docker, "from_env", return_value=MagicMock()):
    from container_server import container_server_manager
    from container_server.dockers import docker_helper


def test_create_mcp_server_container_uses_least_privilege_defaults():
    async def exercise():
        container = MagicMock(name="mcp-server")
        container.name = "mcp-server"
        container.id = "container-id"
        container.logs.return_value = iter(())

        response = MagicMock()
        response.raise_for_status.return_value = None
        http_client = MagicMock()
        http_client.__aenter__ = AsyncMock(return_value=http_client)
        http_client.__aexit__ = AsyncMock(return_value=None)
        http_client.get = AsyncMock(return_value=response)

        with (
            patch.object(
                container_server_manager, "assert_memory_allows_new_container"
            ),
            patch.object(
                container_server_manager.docker_helper,
                "get_available_port",
                side_effect=[8080, 5901, 8765, 8000],
            ),
            patch.object(
                container_server_manager, "get_local_ip", return_value="127.0.0.1"
            ),
            patch.object(
                container_server_manager.docker_helper,
                "run_async",
                new=AsyncMock(return_value=container),
            ) as run_async,
            patch.object(container_server_manager.threading, "Thread") as thread,
            patch.object(
                container_server_manager.httpx,
                "AsyncClient",
                return_value=http_client,
            ),
        ):
            result = await container_server_manager.create_mcp_server_container(
                session_id=None,
                image_version=None,
                image_env=None,
            )

        assert result == ("mcp-server", "127.0.0.1", 8080, 5901, 8765, 8000)
        run_async.assert_awaited_once()
        kwargs = run_async.await_args.kwargs
        assert kwargs["cap_drop"] == ["ALL"]
        assert kwargs["security_opt"] == ["no-new-privileges:true"]
        assert "privileged" not in kwargs
        thread.assert_called_once()

    asyncio.run(exercise())


def test_run_forwards_container_security_options():
    container = object()
    with patch.object(
        docker_helper.client.containers, "run", return_value=container
    ) as run:
        result = docker_helper.run(
            image_id="example:latest",
            container_name="example",
            privileged=False,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
        )

    assert result is container
    run.assert_called_once_with(
        name="example",
        image="example:latest",
        detach=True,
        ports={},
        network="",
        volumes={},
        environment={},
        cpu_period=100000,
        cpu_quota=90000,
        mem_limit="2G",
        privileged=False,
        cap_drop=["ALL"],
        security_opt=["no-new-privileges:true"],
    )
