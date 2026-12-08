# coding: utf-8
# Copyright (c) 2025 inclusionAI.
import traceback

from aworld.config import BaseConfig
from aworld.core.distributed_async import RedisStreamOutputBus
from aworld.core.event.base import Constants, Message
from aworld.events import InMemoryEventbus
from aworld.events.serialization import dumps_message, loads_message
from aworld.logs.util import logger

__all__ = ["RedisConfig", "RedisEventbus", "RedisStreamOutputBus"]


class RedisConfig(BaseConfig):
    host: str = "localhost"
    port: int = 6379
    db: int = 0
    password: str = ""
    user_name: str = ""


class RedisEventbus(InMemoryEventbus):
    """Redis stream backed event bus.

    Messages are pickled for transport, but decoded through
    `aworld.events.serialization.loads_message`, which refuses globals outside an
    allowlist (see issue #929).  Keep the Redis instance trusted and
    network-isolated: the allowlist narrows the attack surface, it does not make an
    untrusted stream safe.
    """

    def __init__(self, conf: RedisConfig = None, **kwargs):
        import aioredis

        super().__init__(conf, **kwargs)

        con_url = f"redis://{conf.user_name}:{conf.password}@{conf.host}:{conf.port}"
        self.client = aioredis.from_url(con_url, db=conf.db)

    async def wait_consume_size(self, id: str) -> int:
        # not really reserved data size
        return await self.client.dbsize()

    async def publish(self, message: Message, **kwargs):
        if message.category == Constants.CHUNK:
            logger.debug(
                f"publish stream chunk id={message.id} task={message.task_id}"
            )
        else:
            logger.info(f"publish message: {message} of task: {message.task_id}")

        name = message.task_id
        try:
            data = {"data": dumps_message(message)}
            msg_id = await self.client.xadd(name=name, id="*", fields=data)
            if message.category == Constants.CHUNK:
                logger.debug(f"redis add stream chunk id {msg_id} to {name} channel.")
            else:
                logger.info(f"redis add id {msg_id} to {name} channel.")
            return msg_id
        except Exception:
            logger.error(
                "Error sending message to redis eventbus; "
                f"message_id={message.id} category={message.category} "
                f"task={message.task_id}\n{traceback.format_exc()}"
            )
            # Publishing is part of the terminal response delivery contract.
            # Propagate the failure so the runner can activate its local
            # fallback instead of treating a dropped Redis write as success.
            raise

    async def consume(self, message: Message = None, **kwargs):
        name = message.task_id
        response = await self.client.xread(streams={name: '0-0'}, count=1, block=0)
        for stream, msgs in response:
            for msg in msgs:
                message_id = msg[0]
                message_content = msg[1]
                data = loads_message(message_content.get(b"data"))
                if data.category == Constants.CHUNK:
                    logger.debug(
                        f"Get stream chunk message: {message_id} task={data.task_id}"
                    )
                else:
                    logger.info(f"Get message: {message_id} with content {data}")
                await self.client.xdel(name, message_id)
                return data
        return None

    async def consume_nowait(self, message: Message = None):
        response = await self.client.xread(streams={message.task_id: '0-0'}, count=1, block=1)
        for stream, msgs in response:
            for msg in msgs:
                message_id = msg[0]
                message_content = msg[1]
                data = loads_message(message_content.get(b"data"))
                logger.debug(f"Get message: {message_id} with content {data}")
                await self.client.xdel(message.task_id, message_id)
                return data
        return None

    async def done(self, id: str):
        while True:
            response = await self.client.xread(streams={id: '0-0'}, count=10, block=1)
            if response:
                for stream, msgs in response:
                    [await self.client.xdel(id, msg[0]) for msg in msgs]
            else:
                break
