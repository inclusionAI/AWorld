from __future__ import annotations

import asyncio
import base64
import hashlib
from collections.abc import Mapping, Sequence
from datetime import datetime
from inspect import isawaitable
import json
import os
import secrets
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

from aworld.core.async_subtask import SubTaskRegistry
from aworld_gateway.async_push import AsyncPushBridge, ChannelReplyTarget, build_wakeup_delivery_id
from aworld_gateway.async_push.types import OutboxMediaItem
from aworld_gateway.channels.wechat.account_store import load_account
from aworld_gateway.channels.wechat.context_token_store import ContextTokenStore
from aworld_gateway.channels.wechat.media import (
    DEFAULT_CDN_BASE_URL,
    ITEM_FILE,
    ITEM_IMAGE,
    ITEM_TEXT,
    ITEM_VIDEO,
    ITEM_VOICE,
    OutboundMediaRequest,
    aes128_ecb_decrypt,
    aes128_ecb_encrypt,
    aes_padded_size,
    assert_wechat_cdn_url,
    build_attachment_prompt,
    build_image_data_url,
    build_outbound_media_item,
    cdn_download_url,
    cdn_upload_url,
    extract_local_file_path,
    extract_outbound_media_requests,
    mime_from_filename,
    parse_aes_key,
    sanitize_filename,
)
from aworld_gateway.channels.wechat.session_state_store import WechatSessionStateStore
from aworld_gateway.config import WechatChannelConfig
from aworld_gateway.cron_push import CronPushBindingStore, CronPushBridge
from aworld_gateway.logging import get_gateway_logger
from aworld_gateway.router import GatewayRouter, SESSION_BINDING_CONVERSATION_ID_METADATA_KEY
from aworld_gateway.types import InboundEnvelope
from aworld_cli.commands.async_cmd import is_session_control_command
from aworld_cli.steering import STEERING_CAPTURED_ACK
from aworld_cli.core.command_bridge import CommandBridge

try:
    import aiohttp
except ImportError:  # pragma: no cover - optional dependency boundary
    aiohttp = None  # type: ignore[assignment]

try:
    from aworld.core.context.amni import ApplicationContext, TaskInput
except ImportError:  # pragma: no cover
    ApplicationContext = None
    TaskInput = None

DEFAULT_BASE_URL = "https://ilinkai.weixin.qq.com"
CHANNEL_VERSION = "2.2.0"
ILINK_APP_ID = "bot"
ILINK_APP_CLIENT_VERSION = str((2 << 16) | (2 << 8) | 0)
EP_GET_UPDATES = "ilink/bot/getupdates"
EP_SEND_MESSAGE = "ilink/bot/sendmessage"
EP_GET_UPLOAD_URL = "ilink/bot/getuploadurl"
DEDUP_MAX_SIZE = 1000
LOG_TEXT_TRUNCATE_LIMIT = 300
POLL_RETRY_DELAY_SECONDS = 2.0
OUTBOX_RETRY_DELAY_SECONDS = 5.0
MEDIA_DOWNLOAD_RETRY_ATTEMPTS = 3
MEDIA_DOWNLOAD_RETRY_BASE_DELAY_SECONDS = 0.5
MEDIA_DOWNLOAD_RETRYABLE_HTTP_STATUSES = frozenset({429, 500, 502, 503, 504})
NEW_SESSION_COMMANDS = {"/new", "/summary", "新会话", "压缩上下文"}
NEW_SESSION_CONFIRMATION_TEXT = "✨ 已开启新会话，之前的上下文已清空。"

SendMessageFunc = Callable[..., Awaitable[dict[str, object]]]
GetUpdatesFunc = Callable[..., Awaitable[dict[str, object]]]
DownloadMediaFunc = Callable[..., Awaitable[bytes]]
GetUploadUrlFunc = Callable[..., Awaitable[dict[str, object]]]
UploadCiphertextFunc = Callable[..., Awaitable[str]]
SendMediaMessageFunc = Callable[..., Awaitable[dict[str, object]]]
logger = get_gateway_logger("wechat.connector")


class _RetryableDownloadStatusError(RuntimeError):
    def __init__(self, status: int) -> None:
        super().__init__(f"media download HTTP {status}")
        self.status = status


def _download_log_target(url: str) -> str:
    parsed = urlparse(url)
    return parsed.netloc or parsed.path or "unknown"


def _is_retryable_download_error(exc: BaseException) -> bool:
    if isinstance(exc, asyncio.TimeoutError):
        return True
    if isinstance(exc, _RetryableDownloadStatusError):
        return True
    if aiohttp is not None:
        if isinstance(exc, aiohttp.ClientResponseError):
            return exc.status in MEDIA_DOWNLOAD_RETRYABLE_HTTP_STATUSES
        if isinstance(
            exc,
            (
                aiohttp.ClientConnectionError,
                aiohttp.ServerDisconnectedError,
                aiohttp.ClientPayloadError,
            ),
        ):
            return True
    return isinstance(exc, (ConnectionError, OSError))


def _base_info() -> dict[str, str]:
    return {"channel_version": CHANNEL_VERSION}


async def _default_post_json(
    *,
    session,
    base_url: str,
    token: str,
    endpoint: str,
    payload: dict[str, Any],
    timeout_ms: int,
) -> dict[str, object]:
    request_summary = _summarize_wechat_request_payload(payload)
    log_success = logger.debug if endpoint == EP_GET_UPDATES else logger.info
    log_success(
        "WeChat API request "
        f"endpoint={endpoint} timeout_ms={timeout_ms}"
        f"{f' {request_summary}' if request_summary else ''}"
    )
    body = _json_dumps({**payload, "base_info": _base_info()})
    try:
        async with session.post(
            _endpoint_url(base_url, endpoint),
            data=body,
            headers=_headers(token, body),
            timeout=_build_timeout(timeout_ms),
        ) as response:
            raw = await response.text()
            if not getattr(response, "ok", False):
                logger.warning(
                    "WeChat API request failed "
                    f"endpoint={endpoint} http_status={response.status} "
                    f"body={_truncate_log_text(raw, limit=200)}"
                )
                raise RuntimeError(f"iLink POST {endpoint} HTTP {response.status}: {raw[:200]}")
            data = json.loads(raw)
            log_success(
                "WeChat API response "
                f"endpoint={endpoint} http_status={getattr(response, 'status', 'unknown')} "
                f"ret={data.get('ret', 'missing')} "
                f"body={_truncate_log_text(raw, limit=200)}"
            )
            return data
    except Exception as exc:
        if not isinstance(exc, RuntimeError):
            logger.exception(
                "WeChat API request exception "
                f"endpoint={endpoint} error={exc}"
            )
        raise


async def _default_send_message(
    *,
    session,
    base_url: str,
    token: str,
    to: str,
    text: str,
    context_token: str | None,
    client_id: str,
) -> dict[str, object]:
    payload: dict[str, Any] = {
        "msg": {
            "from_user_id": "",
            "to_user_id": to,
            "client_id": client_id,
            "message_type": 2,
            "message_state": 2,
            "item_list": [{"type": ITEM_TEXT, "text_item": {"text": text}}],
        }
    }
    if context_token:
        payload["msg"]["context_token"] = context_token
    return await _default_post_json(
        session=session,
        base_url=base_url,
        token=token,
        endpoint=EP_SEND_MESSAGE,
        payload=payload,
        timeout_ms=15_000,
    )


async def _default_send_media_message(
    *,
    session,
    base_url: str,
    token: str,
    to: str,
    item: dict[str, object],
    context_token: str | None,
    client_id: str,
) -> dict[str, object]:
    payload: dict[str, Any] = {
        "msg": {
            "from_user_id": "",
            "to_user_id": to,
            "client_id": client_id,
            "message_type": 2,
            "message_state": 2,
            "item_list": [item],
        }
    }
    if context_token:
        payload["msg"]["context_token"] = context_token
    return await _default_post_json(
        session=session,
        base_url=base_url,
        token=token,
        endpoint=EP_SEND_MESSAGE,
        payload=payload,
        timeout_ms=15_000,
    )


async def _default_get_updates(
    *,
    session,
    base_url: str,
    token: str,
    sync_buf: str,
    timeout_ms: int,
) -> dict[str, object]:
    try:
        return await _default_post_json(
            session=session,
            base_url=base_url,
            token=token,
            endpoint=EP_GET_UPDATES,
            payload={"get_updates_buf": sync_buf},
            timeout_ms=timeout_ms,
        )
    except asyncio.TimeoutError:
        return {"ret": 0, "msgs": [], "get_updates_buf": sync_buf}


async def _default_get_upload_url(
    *,
    session,
    base_url: str,
    token: str,
    to_user_id: str,
    media_type: int,
    filekey: str,
    rawsize: int,
    rawfilemd5: str,
    filesize: int,
    aeskey_hex: str,
) -> dict[str, object]:
    return await _default_post_json(
        session=session,
        base_url=base_url,
        token=token,
        endpoint=EP_GET_UPLOAD_URL,
        payload={
            "filekey": filekey,
            "media_type": media_type,
            "to_user_id": to_user_id,
            "rawsize": rawsize,
            "rawfilemd5": rawfilemd5,
            "filesize": filesize,
            "no_need_thumb": True,
            "aeskey": aeskey_hex,
        },
        timeout_ms=15_000,
    )


async def _default_upload_ciphertext(
    *,
    session,
    ciphertext: bytes,
    upload_url: str,
) -> str:
    host = _summarize_url_host(upload_url)
    logger.info(
        f"WeChat CDN upload request host={host} bytes={len(ciphertext)}"
    )
    try:
        async with session.post(
            upload_url,
            data=ciphertext,
            headers={"Content-Type": "application/octet-stream"},
            timeout=_build_timeout_seconds(120.0),
        ) as response:
            if response.status == 200:
                encrypted_param = response.headers.get("x-encrypted-param")
                if encrypted_param:
                    await response.read()
                    logger.info(
                        "WeChat CDN upload response "
                        f"host={host} http_status=200 has_encrypted_param=True"
                    )
                    return encrypted_param
                raw = await response.text()
                logger.warning(
                    "WeChat CDN upload failed "
                    f"host={host} http_status=200 reason=missing_encrypted_param "
                    f"body={_truncate_log_text(raw, limit=200)}"
                )
                raise RuntimeError(f"CDN upload missing x-encrypted-param header: {raw[:200]}")
            raw = await response.text()
            logger.warning(
                "WeChat CDN upload failed "
                f"host={host} http_status={response.status} "
                f"body={_truncate_log_text(raw, limit=200)}"
            )
            raise RuntimeError(f"CDN upload HTTP {response.status}: {raw[:200]}")
    except Exception as exc:
        if not isinstance(exc, RuntimeError):
            logger.exception(
                f"WeChat CDN upload exception host={host} error={exc}"
            )
        raise


async def _download_bytes(
    *,
    session,
    url: str,
    timeout_seconds: float,
) -> bytes:
    delay_seconds = MEDIA_DOWNLOAD_RETRY_BASE_DELAY_SECONDS
    for attempt in range(1, MEDIA_DOWNLOAD_RETRY_ATTEMPTS + 1):
        try:
            async with session.get(
                url,
                timeout=_build_timeout_seconds(timeout_seconds),
            ) as response:
                if response.status in MEDIA_DOWNLOAD_RETRYABLE_HTTP_STATUSES:
                    await response.read()
                    raise _RetryableDownloadStatusError(response.status)
                response.raise_for_status()
                return await response.read()
        except Exception as exc:
            if (
                attempt >= MEDIA_DOWNLOAD_RETRY_ATTEMPTS
                or not _is_retryable_download_error(exc)
            ):
                raise
            logger.warning(
                "WeChat media download retrying "
                f"target={_download_log_target(url)} "
                f"attempt={attempt}/{MEDIA_DOWNLOAD_RETRY_ATTEMPTS} "
                f"error_type={type(exc).__name__} error={exc}"
            )
            await asyncio.sleep(delay_seconds)
            delay_seconds *= 2
    raise RuntimeError("media download retry loop exhausted")


async def _default_download_media(
    *,
    session,
    cdn_base_url: str,
    encrypted_query_param: str | None,
    aes_key_b64: str | None,
    full_url: str | None,
    timeout_seconds: float,
) -> bytes:
    if encrypted_query_param:
        raw = await _download_bytes(
            session=session,
            url=cdn_download_url(cdn_base_url, encrypted_query_param),
            timeout_seconds=timeout_seconds,
        )
    elif full_url:
        assert_wechat_cdn_url(full_url)
        raw = await _download_bytes(
            session=session,
            url=full_url,
            timeout_seconds=timeout_seconds,
        )
    else:
        raise RuntimeError("media item had neither encrypt_query_param nor full_url")
    if aes_key_b64:
        raw = aes128_ecb_decrypt(raw, parse_aes_key(aes_key_b64))
    return raw


class WechatConnector:
    def __init__(
        self,
        *,
        config: WechatChannelConfig,
        router: object | None = None,
        storage_root: Path | None = None,
        get_updates_func: GetUpdatesFunc | None = None,
        send_message_func: SendMessageFunc | None = None,
        download_media_func: DownloadMediaFunc | None = None,
        get_upload_url_func: GetUploadUrlFunc | None = None,
        upload_ciphertext_func: UploadCiphertextFunc | None = None,
        send_media_message_func: SendMediaMessageFunc | None = None,
        command_bridge: CommandBridge | None = None,
    ) -> None:
        self.config = config
        self.router = router
        self.started = False
        self._storage_root = storage_root or (Path.cwd() / ".aworld" / "gateway" / "wechat")
        self._token_store = ContextTokenStore(self._storage_root)
        self._session_state_store = WechatSessionStateStore(self._storage_root)
        self._async_push: AsyncPushBridge | None = None
        self._get_updates_func = get_updates_func or _default_get_updates
        self._send_message_func = send_message_func or _default_send_message
        self._download_media_func = download_media_func or _default_download_media
        self._get_upload_url_func = get_upload_url_func or _default_get_upload_url
        self._upload_ciphertext_func = upload_ciphertext_func or _default_upload_ciphertext
        self._send_media_message_func = send_media_message_func or _default_send_media_message
        self._poll_session: object | None = None
        self._send_session: object | None = None
        self._poll_task: asyncio.Task[None] | None = None
        self._outbox_retry_task: asyncio.Task[None] | None = None
        self._background_tasks: set[asyncio.Task[None]] = set()
        self._conversation_tails: dict[str, asyncio.Future[None]] = {}
        self._session_binding_conversation_ids: dict[str, str] = {}
        self._account_id = ""
        self._token = ""
        self._base_url = DEFAULT_BASE_URL
        self._cdn_base_url = DEFAULT_CDN_BASE_URL
        self._cron_scheduler = None
        self._cron_scheduler_started_by_connector = False
        self._sync_buf = ""
        self._seen_message_ids: dict[str, None] = {}
        self._poll_connection_established = False
        self._poll_connection_healthy = False
        self._command_bridge = command_bridge or CommandBridge()
        self._cron_push_bridge = CronPushBridge(
            binding_store=CronPushBindingStore(self._storage_root / "cron-push-bindings.json")
        )
        self._cron_push_bridge.register_sender("wechat", self._send_cron_push_text)

    async def start(self) -> None:
        account_id_env = self._optional_env(self.config.account_id_env)
        token_env = self._optional_env(self.config.token_env)
        base_url_env = self._optional_env(self.config.base_url_env)
        cdn_base_url_env = self._optional_env(self.config.cdn_base_url_env)

        persisted = load_account(self._storage_root, account_id_env) if account_id_env else None
        self._account_id = account_id_env or str((persisted or {}).get("account_id") or "")
        self._token = token_env or str((persisted or {}).get("token") or "")
        self._base_url = base_url_env or str((persisted or {}).get("base_url") or "") or DEFAULT_BASE_URL
        self._cdn_base_url = cdn_base_url_env or DEFAULT_CDN_BASE_URL

        if not self._account_id:
            raise ValueError("Missing WeChat account id env")
        if not self._token:
            raise ValueError("Missing WeChat token env")

        logger.info(
            "WeChat connector starting "
            f"account={self._account_id} base_url={self._base_url} "
            f"cdn_base_url={self._cdn_base_url} storage_root={self._storage_root.resolve()}"
        )
        self._token_store.restore(self._account_id)
        states = self._session_state_store.restore(self._account_id)
        self._session_binding_conversation_ids = {
            key: state.session_binding_conversation_id for key, state in states.items()
            if state.session_binding_conversation_id is not None
        }
        self._poll_session = self._build_session()
        self._send_session = self._build_session()
        await self._prepare_cron_runtime()
        self.started = True
        self._async_push = getattr(self.router, "async_push_bridge", None) or AsyncPushBridge(
            storage_dir=self._storage_root / "async_push",
        )
        self._async_push.register_channel_sender(
            "wechat", account_id=self._account_id, send_chunk_func=self._send_outbox_chunk,
            send_media_func=self._send_outbox_media, split_text_func=self._split_text,
        )
        for key, state in states.items():
            for session_id, generation in state.retired_sessions.items():
                self._isolate_retired_session(key, session_id, generation)
        await self._flush_delivery_outbox()
        self._outbox_retry_task = asyncio.create_task(self._retry_delivery_outbox())
        self._poll_connection_established = False
        self._poll_connection_healthy = False
        self._poll_task = asyncio.create_task(self._poll_loop())
        logger.info(
            "WeChat connector started "
            f"account={self._account_id} poll_task={self._poll_task is not None}"
        )

    async def stop(self) -> None:
        logger.info(f"WeChat connector stopping account={self._account_id}")
        self.started = False
        if self._async_push is not None:
            self._async_push.unregister_channel_sender("wechat", account_id=self._account_id)
        if self._outbox_retry_task is not None:
            self._outbox_retry_task.cancel()
            await asyncio.gather(self._outbox_retry_task, return_exceptions=True)
            self._outbox_retry_task = None
        if self._poll_task is not None:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
        self._poll_task = None
        for task in list(self._background_tasks):
            task.cancel()
        if self._background_tasks:
            await asyncio.gather(*self._background_tasks, return_exceptions=True)
        self._background_tasks.clear()
        await _close_session(self._poll_session)
        await _close_session(self._send_session)
        self._poll_session = None
        self._send_session = None
        self._poll_connection_healthy = False
        if self._cron_scheduler is not None:
            self._cron_push_bridge.uninstall_scheduler_sink(self._cron_scheduler)
        if self._cron_scheduler_started_by_connector and self._cron_scheduler is not None:
            stop = getattr(self._cron_scheduler, "stop", None)
            if callable(stop):
                stop_result = stop()
                if isawaitable(stop_result):
                    await stop_result
        self._cron_scheduler_started_by_connector = False
        self._cron_scheduler = None
        logger.info(f"WeChat connector stopped account={self._account_id}")

    async def _flush_delivery_outbox(self) -> None:
        if self._async_push is not None:
            await self._async_push.flush_pending(channel="wechat", account_id=self._account_id)

    async def _retry_delivery_outbox(self) -> None:
        while self.started:
            await asyncio.sleep(OUTBOX_RETRY_DELAY_SECONDS)
            try:
                await self._flush_delivery_outbox()
            except Exception:
                logger.exception(f"WeChat outbox retry failed account={self._account_id}")

    async def _send_outbox_chunk(self, target: ChannelReplyTarget, text: str, client_id: str) -> None:
        context_token = self._token_store.get(
            self._account_id, target.chat_id, conversation_type=target.conversation_type,
        )
        await self._send_text_chunk(
            chat_id=target.chat_id, text=text, context_token=context_token, client_id=client_id,
        )

    async def _send_outbox_media(self, target: ChannelReplyTarget, item: OutboxMediaItem) -> None:
        context_token = self._token_store.get(
            self._account_id, target.chat_id, conversation_type=target.conversation_type,
        )
        await self._send_local_media(
            chat_id=target.chat_id, context_token=context_token, client_id=item.client_id,
            request=OutboundMediaRequest(Path(item.path), item.force_file_attachment, item.media_kind_override),
        )

    async def _prepare_cron_runtime(self) -> None:
        try:
            from aworld.core.scheduler import get_scheduler
            from aworld_cli.core.agent_registry import LocalAgentRegistry
        except Exception as exc:
            logger.warning(f"Failed to import cron runtime dependencies for WeChat: {exc}")
            return

        scheduler = get_scheduler()
        self._cron_scheduler = scheduler
        executor = getattr(scheduler, "executor", None)
        if executor is not None:
            if hasattr(executor, "set_swarm_resolver"):

                async def resolve_swarm(agent_name: str):
                    agent = LocalAgentRegistry.get_agent(agent_name)
                    if agent is None:
                        return None
                    return await self._get_swarm_with_context_fallback(
                        agent,
                        refresh=agent_name == "Aworld",
                    )

                executor.set_swarm_resolver(resolve_swarm)

            if hasattr(executor, "set_default_agent_name"):
                try:
                    executor.set_default_agent_name(self._resolve_agent_id())
                except ValueError:
                    pass

        self._cron_push_bridge.install_scheduler_sink(scheduler)

        if getattr(scheduler, "running", False):
            return

        start = getattr(scheduler, "start", None)
        if not callable(start):
            return

        start_result = start()
        if isawaitable(start_result):
            await start_result
        self._cron_scheduler_started_by_connector = True

    def _resolve_agent_id(self) -> str:
        agent_id = str(self.config.default_agent_id or "").strip()
        if agent_id:
            return agent_id
        raise ValueError("No agent id configured for WeChat channel.")

    @staticmethod
    async def _get_swarm_with_context_fallback(agent: Any, refresh: bool = False) -> Any:
        context_config = getattr(agent, "context_config", None)
        try:
            if refresh:
                try:
                    return await agent.get_swarm(None, refresh=True)
                except TypeError as exc:
                    if "unexpected keyword argument 'refresh'" not in str(exc):
                        raise
            return await agent.get_swarm(None)
        except (TypeError, AttributeError):
            if TaskInput is None or ApplicationContext is None:
                raise
            temp_task_input = TaskInput(
                user_id="gateway_user",
                session_id=f"temp_session_{datetime.now().strftime('%Y%m%d%H%M%S')}",
                task_id=f"temp_task_{datetime.now().strftime('%Y%m%d%H%M%S')}",
                task_content="",
                origin_user_input="",
            )
            temp_context = await ApplicationContext.from_input(
                temp_task_input,
                context_config=context_config,
            )
            if refresh:
                try:
                    return await agent.get_swarm(temp_context, refresh=True)
                except TypeError as exc:
                    if "unexpected keyword argument 'refresh'" not in str(exc):
                        raise
            return await agent.get_swarm(temp_context)

    async def send_text(
        self,
        *,
        chat_id: str,
        text: str,
        metadata: dict | None = None,
    ) -> dict[str, object]:
        if not self.started or self._send_session is None:
            raise RuntimeError("WeChat connector is not started.")

        context_token = self._token_store.get(self._account_id, chat_id)
        cleaned_text, inline_requests = extract_outbound_media_requests(text)
        metadata_requests = self._metadata_media_requests(metadata)
        media_requests = [*inline_requests, *metadata_requests]
        last_result: dict[str, object] = {}
        logger.info(
            "WeChat outbound send requested "
            f"chat_id={chat_id} text_chars={len(cleaned_text or text)} "
            f"media_count={len(media_requests)} has_context_token={bool(context_token)}"
        )

        if cleaned_text:
            last_result = await self._send_text_chunks(
                chat_id=chat_id,
                text=cleaned_text,
                context_token=context_token,
            )
        elif not media_requests:
            last_result = await self._send_text_chunks(
                chat_id=chat_id,
                text=text,
                context_token=context_token,
            )

        for request in media_requests:
            last_result = await self._send_local_media(
                chat_id=chat_id,
                request=request,
                context_token=context_token,
            )
        return last_result

    async def _send_text_chunks(
        self,
        *,
        chat_id: str,
        text: str,
        context_token: str | None,
        client_ids: Sequence[str] | None = None,
    ) -> dict[str, object]:
        last_result: dict[str, object] = {}
        for index, chunk in enumerate(self._split_text(text)):
            last_result = await self._send_text_chunk(
                chat_id=chat_id, text=chunk, context_token=context_token,
                client_id=client_ids[index] if client_ids is not None else f"aworld-wechat-{uuid.uuid4().hex}",
            )
        return last_result

    async def _send_text_chunk(
        self, *, chat_id: str, text: str, context_token: str | None, client_id: str,
    ) -> dict[str, object]:
        if not self.started or self._send_session is None:
            raise RuntimeError("WeChat connector is not started.")
        try:
            result = await self._send_message_func(
                session=self._send_session, base_url=self._base_url, token=self._token,
                to=chat_id, text=text, context_token=context_token, client_id=client_id,
            )
        except Exception:
            logger.exception(
                "WeChat outbound text chunk failed "
                f"chat_id={chat_id} client_id={client_id} chars={len(text)}"
            )
            raise
        result.setdefault("client_id", client_id)
        logger.info(
            "WeChat outbound text chunk sent "
            f"chat_id={chat_id} client_id={client_id} chars={len(text)}"
        )
        return result

    async def _send_local_media(
        self,
        *,
        chat_id: str,
        request: OutboundMediaRequest,
        context_token: str | None,
        client_id: str | None = None,
    ) -> dict[str, object]:
        if not self.started or self._send_session is None:
            raise RuntimeError("WeChat connector is not started.")
        logger.info(
            "WeChat outbound media upload starting "
            f"chat_id={chat_id} path={request.path} "
            f"kind={request.media_kind_override or 'auto'}"
        )
        try:
            plaintext = await asyncio.to_thread(request.path.read_bytes)
            rawsize = len(plaintext)
            rawfilemd5 = hashlib.md5(plaintext).hexdigest()
            filekey = secrets.token_hex(16)
            aes_key = secrets.token_bytes(16)
            media_type, media_item = build_outbound_media_item(
                path=request.path,
                encrypted_query_param="",
                aes_key_for_api="",
                ciphertext_size=0,
                plaintext_size=rawsize,
                rawfilemd5=rawfilemd5,
                force_file_attachment=request.force_file_attachment,
                media_kind_override=request.media_kind_override,
            )
            upload_response = await self._get_upload_url_func(
                session=self._send_session,
                base_url=self._base_url,
                token=self._token,
                to_user_id=chat_id,
                media_type=media_type,
                filekey=filekey,
                rawsize=rawsize,
                rawfilemd5=rawfilemd5,
                filesize=aes_padded_size(rawsize),
                aeskey_hex=aes_key.hex(),
            )
            upload_param = str(upload_response.get("upload_param") or "").strip()
            upload_full_url = str(upload_response.get("upload_full_url") or "").strip()
            ciphertext = aes128_ecb_encrypt(plaintext, aes_key)
            if upload_full_url:
                upload_url = upload_full_url
            elif upload_param:
                upload_url = cdn_upload_url(self._cdn_base_url, upload_param, filekey)
            else:
                raise RuntimeError(
                    f"getUploadUrl returned neither upload_param nor upload_full_url: {upload_response}"
                )
            encrypted_query_param = await self._upload_ciphertext_func(
                session=self._send_session,
                ciphertext=ciphertext,
                upload_url=upload_url,
            )
            aes_key_for_api = base64.b64encode(aes_key.hex().encode("ascii")).decode("ascii")
            _media_type, media_item = build_outbound_media_item(
                path=request.path,
                encrypted_query_param=encrypted_query_param,
                aes_key_for_api=aes_key_for_api,
                ciphertext_size=len(ciphertext),
                plaintext_size=rawsize,
                rawfilemd5=rawfilemd5,
                force_file_attachment=request.force_file_attachment,
                media_kind_override=request.media_kind_override,
            )
            client_id = client_id or f"aworld-wechat-{uuid.uuid4().hex}"
            result = await self._send_media_message_func(
                session=self._send_session,
                base_url=self._base_url,
                token=self._token,
                to=chat_id,
                item=media_item,
                context_token=context_token,
                client_id=client_id,
            )
            if "client_id" not in result:
                result["client_id"] = client_id
            logger.info(
                "WeChat outbound media sent "
                f"chat_id={chat_id} client_id={client_id} bytes={rawsize} path={request.path}"
            )
            return result
        except Exception:
            logger.exception(
                "WeChat outbound media failed "
                f"chat_id={chat_id} path={request.path} "
                f"kind={request.media_kind_override or 'auto'}"
            )
            raise

    async def _process_message(self, message: dict[str, Any]) -> None:
        sender_id = str(message.get("from_user_id") or "").strip()
        if not sender_id:
            return

        message_id = str(message.get("message_id") or "").strip()
        if self._remember_seen_message_id(message_id):
            return

        conversation_type, conversation_id = self._conversation_target(message, sender_id)
        if conversation_type == "group":
            if not self._is_group_allowed(conversation_id):
                logger.info(
                    "WeChat inbound message skipped "
                    f"conversation={conversation_id} message_id={message_id} reason=group_policy"
                )
                return
        elif not self._is_dm_allowed(sender_id):
            logger.info(
                "WeChat inbound message skipped "
                f"conversation={conversation_id} message_id={message_id} reason=dm_policy"
            )
            return

        context_token = str(message.get("context_token") or "").strip()
        if context_token:
            self._token_store.set(
                self._account_id, conversation_id, context_token, conversation_type=conversation_type,
            )
        conversation_key = self._session_binding_key(
            conversation_type=conversation_type, conversation_id=conversation_id,
        )
        item_list = message.get("item_list") or []
        text = self._extract_text(item_list)
        if text.lower() in {command.lower() for command in NEW_SESSION_COMMANDS}:
            previous = self._session_state_store.get(self._account_id, conversation_key)
            rotated = self._session_state_store.rotate_generation(
                self._account_id, conversation_type=conversation_type, conversation_id=conversation_id,
            )
            self._session_binding_conversation_ids[conversation_key] = rotated.session_binding_conversation_id
            if previous.active_session_id:
                self._isolate_retired_session(
                    conversation_key, previous.active_session_id, previous.session_generation,
                )
            await self.send_text(
                chat_id=conversation_id,
                text=NEW_SESSION_CONFIRMATION_TEXT,
            )
            return

        inbound_media = await self._collect_inbound_attachments(
            message_id=message_id or f"wx-{uuid.uuid4().hex}",
            item_list=item_list,
        )
        attachments = inbound_media["attachments"]
        attachment_prompt = build_attachment_prompt(attachments)
        attachment_failure_prompt = self._build_attachment_failure_prompt(
            inbound_media["attachment_failures"]
        )
        prompt_parts = [part for part in (attachment_prompt, attachment_failure_prompt) if part]
        combined_attachment_prompt = "\n".join(prompt_parts).strip()
        if combined_attachment_prompt:
            if text and not CommandBridge.is_slash_command(text):
                text = f"{text}\n\n{combined_attachment_prompt}".strip()
            elif not text:
                text = combined_attachment_prompt
        if not text:
            logger.info(
                "WeChat inbound message skipped "
                f"conversation={conversation_id} message_id={message_id} reason=empty_text"
            )
            return

        if self.router is None:
            logger.info(
                "WeChat inbound message dropped "
                f"conversation={conversation_id} message_id={message_id} reason=no_router"
            )
            return

        logger.info(
            "WeChat inbound message "
            f"conversation={conversation_id} sender={sender_id} message_id={message_id} "
            f"attachments={len(attachments)} text={self._truncate_log_text(text, limit=LOG_TEXT_TRUNCATE_LIMIT)}"
        )

        session_state = self._session_state_store.get(self._account_id, conversation_key)
        metadata: dict[str, Any] = {"session_generation": session_state.session_generation}
        if attachments:
            metadata["attachments"] = attachments
            metadata["wechat_media"] = inbound_media["wechat_media"]
            metadata["multimodal_parts"] = inbound_media["multimodal_parts"]
        if inbound_media["attachment_failures"]:
            metadata["attachment_failures"] = inbound_media["attachment_failures"]
        session_binding_conversation_id = session_state.session_binding_conversation_id
        if session_binding_conversation_id:
            metadata[SESSION_BINDING_CONVERSATION_ID_METADATA_KEY] = (
                session_binding_conversation_id
            )

        async def on_output(output) -> None:
            self._cron_push_bridge.bind_output(
                output,
                {
                    "channel": "wechat",
                    "account_id": self._account_id,
                    "conversation_id": conversation_id,
                    "sender_id": sender_id,
                    "target": {"chat_id": conversation_id},
                },
            )

        router_kwargs = {}
        if isinstance(self.router, GatewayRouter):
            def record_resolved_session(session_id: str) -> None:
                self._session_state_store.record_resolved_session_id(self._account_id, conversation_key, session_id)

            router_kwargs["on_session_resolved"] = record_resolved_session
        outbound = await self.router.handle_inbound(
            InboundEnvelope(
                channel="wechat",
                account_id=self._account_id,
                conversation_id=conversation_id,
                conversation_type=conversation_type,
                sender_id=sender_id,
                sender_name=sender_id,
                message_id=message_id or f"wx-{uuid.uuid4().hex}",
                text=text,
                raw_payload=message,
                metadata=metadata,
            ),
            channel_default_agent_id=self.config.default_agent_id,
            on_output=on_output,
            **router_kwargs,
        )
        if self._should_suppress_auto_steer_reply(
            conversation_type=conversation_type,
            text=outbound.text,
        ):
            logger.info(
                "WeChat steering reply suppressed "
                f"chat_id={conversation_id} reply_to={outbound.reply_to_message_id or message_id}"
            )
            return
        logger.info(
            "WeChat outbound reply "
            f"chat_id={outbound.conversation_id} reply_to={outbound.reply_to_message_id or message_id} "
            f"text={self._truncate_log_text(outbound.text, limit=LOG_TEXT_TRUNCATE_LIMIT)}"
        )
        await self.send_text(
            chat_id=outbound.conversation_id,
            text=outbound.text,
            metadata=outbound.metadata,
        )

    async def _send_cron_push_text(self, binding, text: str, notification) -> None:
        target = binding.get("target") if isinstance(binding, dict) else None
        if not isinstance(target, dict):
            return
        chat_id = str(target.get("chat_id") or "").strip()
        if not chat_id:
            return
        await self.send_text(chat_id=chat_id, text=text)

    async def _collect_inbound_attachments(
        self,
        *,
        message_id: str,
        item_list: list[dict[str, Any]],
    ) -> dict[str, list[dict[str, Any]]]:
        if self._poll_session is None:
            return {
                "attachments": [],
                "wechat_media": [],
                "multimodal_parts": [],
                "attachment_failures": [],
            }
        attachments: list[dict[str, str]] = []
        wechat_media: list[dict[str, Any]] = []
        multimodal_parts: list[dict[str, Any]] = []
        attachment_failures: list[dict[str, Any]] = []
        for index, item in enumerate(item_list):
            candidate = self._inbound_media_candidate(item)
            if candidate is None:
                continue
            try:
                payload = await self._download_media_func(
                    session=self._poll_session,
                    cdn_base_url=self._cdn_base_url,
                    encrypted_query_param=candidate["encrypted_query_param"],
                    aes_key_b64=candidate["aes_key_b64"],
                    full_url=candidate["full_url"],
                    timeout_seconds=candidate["timeout_seconds"],
                )
            except Exception:
                logger.exception(
                    "WeChat inbound media download failed "
                    f"message_id={message_id} index={index}"
                )
                attachment_failures.append(
                    {
                        "type": candidate["type"],
                        "file_name": candidate["file_name"],
                        "mime_type": candidate["mime_type"],
                        "item_index": index,
                        "reason": "download failed",
                    }
                )
                continue
            path = await asyncio.to_thread(
                self._write_inbound_attachment,
                message_id,
                index,
                candidate["file_name"],
                payload,
            )
            attachments.append(
                {
                    "type": candidate["type"],
                    "path": str(path),
                    "file_name": candidate["file_name"],
                    "mime_type": candidate["mime_type"],
                }
            )
            wechat_media.append(
                {
                    "kind": candidate["type"],
                    "local_path": str(path),
                    "file_name": candidate["file_name"],
                    "mime_type": candidate["mime_type"],
                    "size_bytes": len(payload),
                    "item_index": index,
                }
            )
            image_data_url = build_image_data_url(payload, candidate["mime_type"])
            if image_data_url:
                multimodal_parts.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": image_data_url},
                    }
                )
        return {
            "attachments": attachments,
            "wechat_media": wechat_media,
            "multimodal_parts": multimodal_parts,
            "attachment_failures": attachment_failures,
        }

    @staticmethod
    def _build_attachment_failure_prompt(
        attachment_failures: list[dict[str, Any]],
    ) -> str:
        if not attachment_failures:
            return ""
        lines = ["Attachment issues:"]
        for failure in attachment_failures:
            kind = str(failure.get("type") or "file").strip() or "file"
            reason = str(failure.get("reason") or "download failed").strip() or "download failed"
            lines.append(f"- {kind}: unavailable ({reason})")
        return "\n".join(lines)

    def _write_inbound_attachment(
        self,
        message_id: str,
        index: int,
        file_name: str,
        payload: bytes,
    ) -> Path:
        target_dir = (self._storage_root / "attachments" / sanitize_filename(self._account_id)).resolve()
        target_dir.mkdir(parents=True, exist_ok=True)
        safe_message_id = sanitize_filename(message_id).replace(".", "_")
        safe_name = sanitize_filename(file_name)
        target_path = target_dir / f"{safe_message_id}_{index}_{safe_name}"
        target_path.write_bytes(payload)
        return target_path

    def _inbound_media_candidate(self, item: dict[str, Any]) -> dict[str, Any] | None:
        item_type = item.get("type")
        if item_type == ITEM_IMAGE:
            image_item = item.get("image_item") or {}
            media = image_item.get("media") or {}
            return {
                "type": "image",
                "file_name": "image.jpg",
                "mime_type": "image/jpeg",
                "encrypted_query_param": media.get("encrypt_query_param"),
                "aes_key_b64": self._image_aes_key(image_item),
                "full_url": media.get("full_url"),
                "timeout_seconds": 30.0,
            }
        if item_type == ITEM_VIDEO:
            video_item = item.get("video_item") or {}
            media = video_item.get("media") or {}
            return {
                "type": "video",
                "file_name": "video.mp4",
                "mime_type": "video/mp4",
                "encrypted_query_param": media.get("encrypt_query_param"),
                "aes_key_b64": media.get("aes_key"),
                "full_url": media.get("full_url"),
                "timeout_seconds": 120.0,
            }
        if item_type == ITEM_FILE:
            file_item = item.get("file_item") or {}
            media = file_item.get("media") or {}
            file_name = str(file_item.get("file_name") or "document.bin")
            return {
                "type": "file",
                "file_name": file_name,
                "mime_type": mime_from_filename(file_name),
                "encrypted_query_param": media.get("encrypt_query_param"),
                "aes_key_b64": media.get("aes_key"),
                "full_url": media.get("full_url"),
                "timeout_seconds": 60.0,
            }
        if item_type == ITEM_VOICE:
            voice_item = item.get("voice_item") or {}
            media = voice_item.get("media") or {}
            return {
                "type": "voice",
                "file_name": "voice.silk",
                "mime_type": "audio/silk",
                "encrypted_query_param": media.get("encrypt_query_param"),
                "aes_key_b64": media.get("aes_key"),
                "full_url": media.get("full_url"),
                "timeout_seconds": 60.0,
            }
        return None

    @staticmethod
    def _image_aes_key(image_item: dict[str, Any]) -> str | None:
        aes_key_hex = str(image_item.get("aeskey") or "").strip()
        if aes_key_hex:
            try:
                return base64.b64encode(bytes.fromhex(aes_key_hex)).decode("ascii")
            except ValueError:
                return None
        media = image_item.get("media") or {}
        value = str(media.get("aes_key") or "").strip()
        return value or None

    @staticmethod
    def _extract_text(item_list: list[dict[str, Any]]) -> str:
        texts: list[str] = []
        for item in item_list:
            if item.get("type") != ITEM_TEXT:
                continue
            text_item = item.get("text_item") or {}
            text = str(text_item.get("text") or "").strip()
            if text:
                texts.append(text)
        return "\n".join(texts)

    @staticmethod
    def _session_binding_key(*, conversation_type: str, conversation_id: str) -> str:
        return f"{conversation_type}:{conversation_id}"

    def _isolate_retired_session(self, conversation_key: str, session_id: str, generation: int) -> None:
        bridge = self._async_push
        if bridge is None:
            return
        registry = SubTaskRegistry.for_workspace(bridge.workspace_path)
        if not self.config.allow_cross_generation_subtasks:
            registry.register_stale_generation_notifier(session_id, None)
            registry.cancel_generation(session_id, max_generation=generation)
            return

        conversation_type, conversation_id = conversation_key.split(":", 1)
        account_id = self._account_id

        async def notify(record, envelope) -> None:
            target = ChannelReplyTarget.from_dict(record.reply_target) if record.reply_target else (
                bridge.binding_store.resolve_target(session_id=session_id, sub_task_id=record.sub_task_id)
            )
            if target is None:
                target = ChannelReplyTarget(
                    "wechat", account_id, conversation_type, conversation_id,
                    session_id=session_id, session_generation=generation,
                )
            answer = envelope.summary or envelope.error or envelope.status
            await bridge.enqueue_and_deliver(
                delivery_id=build_wakeup_delivery_id(session_id, ["stale", envelope.envelope_id]),
                target=target, text=f"[旧会话任务 #{record.sub_task_id}]\n{answer}",
                media_requests=[
                    OutboundMediaRequest(path) for ref in envelope.artifact_refs
                    if (path := extract_local_file_path(ref)) is not None
                ],
            )

        registry.register_stale_generation_notifier(session_id, notify)
        registry.retire_generation(session_id, max_generation=generation)

    @staticmethod
    def _optional_env(name: str | None) -> str:
        if not name:
            return ""
        return str(os.getenv(name, "")).strip()

    def _split_text(self, text: str) -> list[str]:
        if not self.config.split_multiline_messages:
            return [text]
        return [line.strip() for line in text.splitlines() if line.strip()] or [text]

    @staticmethod
    def _extract_room_id(message: Mapping[str, Any]) -> str:
        return str(message.get("room_id") or message.get("chat_room_id") or message.get("roomid") or "").strip()

    @staticmethod
    def _conversation_target(message: Mapping[str, Any], sender_id: str) -> tuple[str, str]:
        room_id = WechatConnector._extract_room_id(message)
        if room_id:
            return "group", room_id
        return "dm", sender_id

    def _is_dm_allowed(self, sender_id: str) -> bool:
        if self.config.dm_policy == "disabled":
            return False
        if self.config.dm_policy == "allowlist":
            return sender_id in self.config.allow_from
        return True

    def _is_group_allowed(self, group_id: str) -> bool:
        if self.config.group_policy == "disabled":
            return False
        if self.config.group_policy == "allowlist":
            return group_id in self.config.group_allow_from
        return True

    def _metadata_media_requests(self, metadata: dict | None) -> list[OutboundMediaRequest]:
        if not isinstance(metadata, dict):
            return []
        requests: list[OutboundMediaRequest] = []
        raw_items = metadata.get("outbound_attachments")
        if not isinstance(raw_items, list):
            return requests
        for raw_item in raw_items:
            raw_path = ""
            force_file_attachment = False
            attachment_type = ""
            if isinstance(raw_item, str):
                raw_path = raw_item
            elif isinstance(raw_item, dict):
                raw_path = str(
                    raw_item.get("path")
                    or raw_item.get("file_path")
                    or raw_item.get("local_path")
                    or ""
                ).strip()
                force_file_attachment = bool(raw_item.get("force_file_attachment"))
                attachment_type = str(raw_item.get("type") or "").strip().lower()
            if not raw_path:
                continue
            local_path = extract_local_file_path(raw_path)
            if local_path is None:
                continue
            requests.append(
                OutboundMediaRequest(
                    path=local_path,
                    force_file_attachment=force_file_attachment or attachment_type == "file",
                    media_kind_override=attachment_type if attachment_type in {"image", "video", "voice", "file"} else None,
                )
            )
        return requests

    async def _poll_loop(self) -> None:
        logger.info(f"WeChat poll loop started account={self._account_id}")
        while self.started:
            try:
                response = await self._get_updates_func(
                    session=self._poll_session,
                    base_url=self._base_url,
                    token=self._token,
                    sync_buf=self._sync_buf,
                    timeout_ms=35_000,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._poll_connection_healthy = False
                logger.exception(
                    "WeChat poll request failed "
                    f"account={self._account_id} base_url={self._base_url} error={exc}"
                )
                if not self.started:
                    break
                await asyncio.sleep(self._poll_retry_delay_seconds())
                continue
            if not self._poll_connection_healthy:
                transition = (
                    "established"
                    if not self._poll_connection_established
                    else "recovered"
                )
                logger.info(
                    "WeChat poll connection "
                    f"{transition} account={self._account_id} base_url={self._base_url}"
                )
                self._poll_connection_established = True
                self._poll_connection_healthy = True
            next_sync_buf = str(response.get("get_updates_buf") or "").strip()
            if next_sync_buf:
                self._sync_buf = next_sync_buf
            messages = [message for message in response.get("msgs") or [] if isinstance(message, dict)]
            if messages:
                logger.info(
                    "WeChat poll batch received "
                    f"account={self._account_id} message_count={len(messages)}"
                )
            for message in messages:
                self._schedule_message(message)
        logger.info(f"WeChat poll loop stopped account={self._account_id}")

    def _schedule_message(self, message: dict[str, Any]) -> None:
        text = self._extract_text(message.get("item_list") or []).strip()
        if text.lower() in NEW_SESSION_COMMANDS or is_session_control_command(text):
            conversation_key = None
        else:
            conversation_key = self._conversation_key_for_message(message)
        task = asyncio.create_task(
            self._process_message_serialized(conversation_key, message)
        )
        self._background_tasks.add(task)
        task.add_done_callback(self._finalize_background_task)

    async def _process_message_serialized(
        self,
        conversation_key: str | None,
        message: dict[str, Any],
    ) -> None:
        previous: asyncio.Future[None] | None = None
        current: asyncio.Future[None] | None = None
        if conversation_key:
            loop = asyncio.get_running_loop()
            previous = self._conversation_tails.get(conversation_key)
            current = loop.create_future()
            self._conversation_tails[conversation_key] = current

        try:
            if previous is not None:
                try:
                    await previous
                except Exception:
                    pass
            await self._process_message_with_logging(message)
        finally:
            if current is not None:
                if self._conversation_tails.get(conversation_key or "") is current:
                    self._conversation_tails.pop(conversation_key or "", None)
                if not current.done():
                    current.set_result(None)

    async def _process_message_with_logging(self, message: dict[str, Any]) -> None:
        try:
            await self._process_message(message)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "WeChat poll loop failed to process message "
                f"message_id={str(message.get('message_id') or '').strip()}"
            )

    def _finalize_background_task(self, task: asyncio.Task[None]) -> None:
        self._background_tasks.discard(task)

    @staticmethod
    def _poll_retry_delay_seconds() -> float:
        return POLL_RETRY_DELAY_SECONDS

    def _conversation_key_for_message(self, message: dict[str, Any]) -> str | None:
        room_id = self._extract_room_id(message)
        if room_id:
            return f"group:{room_id}"
        sender_id = str(message.get("from_user_id") or "").strip()
        if sender_id and not self.config.auto_steer_while_running:
            return f"dm:{sender_id}"
        return None

    def _should_suppress_auto_steer_reply(
        self,
        *,
        conversation_type: str,
        text: str,
    ) -> bool:
        return (
            conversation_type == "dm"
            and self.config.auto_steer_while_running
            and text == STEERING_CAPTURED_ACK
        )

    @staticmethod
    def _truncate_log_text(value: object, *, limit: int = LOG_TEXT_TRUNCATE_LIMIT) -> str:
        return _truncate_log_text(value, limit=limit)

    def _remember_seen_message_id(self, message_id: str) -> bool:
        normalized = str(message_id or "").strip()
        if not normalized:
            return False
        if normalized in self._seen_message_ids:
            return True
        self._seen_message_ids[normalized] = None
        while len(self._seen_message_ids) > DEDUP_MAX_SIZE:
            self._seen_message_ids.pop(next(iter(self._seen_message_ids)))
        return False

    def _build_session(self) -> object:
        if aiohttp is None:
            return _NoopSession()
        return aiohttp.ClientSession(trust_env=True)


class _NoopSession:
    def post(self, *args, **kwargs):
        raise RuntimeError("aiohttp is required for default WeChat network operations")

    def get(self, *args, **kwargs):
        raise RuntimeError("aiohttp is required for default WeChat network operations")


def _json_dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _summarize_wechat_request_payload(payload: dict[str, Any]) -> str:
    msg = payload.get("msg")
    if isinstance(msg, dict):
        return " ".join(
            [
                f"target={str(msg.get('to_user_id') or '').strip() or 'unknown'}",
                f"client_id={str(msg.get('client_id') or '').strip() or 'unknown'}",
                f"item_count={len(msg.get('item_list') or [])}",
                f"has_context_token={bool(str(msg.get('context_token') or '').strip())}",
            ]
        )
    if "get_updates_buf" in payload:
        sync_buf = str(payload.get("get_updates_buf") or "").strip()
        return f"has_sync_buf={bool(sync_buf)}"
    if "to_user_id" in payload:
        return " ".join(
            [
                f"target={str(payload.get('to_user_id') or '').strip() or 'unknown'}",
                f"media_type={payload.get('media_type', 'unknown')}",
                f"rawsize={payload.get('rawsize', 'unknown')}",
                f"filesize={payload.get('filesize', 'unknown')}",
            ]
        )
    return ""


def _summarize_url_host(url: str) -> str:
    parsed = urlparse(url)
    return parsed.netloc or "unknown-host"


def _truncate_log_text(value: object, *, limit: int) -> str:
    text = str(value or "").replace("\n", "\\n").strip()
    if len(text) <= limit:
        return text
    return f"{text[:limit]}..."


def _endpoint_url(base_url: str, endpoint: str) -> str:
    return f"{base_url.rstrip('/')}/{endpoint}"


def _headers(token: str, body: str) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "Content-Length": str(len(body.encode("utf-8"))),
        "X-WECHAT-UIN": uuid.uuid4().hex[:16],
        "iLink-App-Id": ILINK_APP_ID,
        "iLink-App-ClientVersion": ILINK_APP_CLIENT_VERSION,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _build_timeout(timeout_ms: int):
    if aiohttp is None:
        return timeout_ms / 1000
    return aiohttp.ClientTimeout(total=timeout_ms / 1000)


def _build_timeout_seconds(timeout_seconds: float):
    if aiohttp is None:
        return timeout_seconds
    return aiohttp.ClientTimeout(total=timeout_seconds)


async def _close_session(session: object | None) -> None:
    if session is None:
        return
    close = getattr(session, "close", None)
    if close is None:
        return
    result = close()
    if asyncio.iscoroutine(result):
        await result
