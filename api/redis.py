from collections.abc import AsyncIterator
from typing import Any, Literal

import redis.asyncio as _async_redis
from fastapi import Request
from redis import ConnectionError as RedisConnectionError
from redis.asyncio.client import PubSub
from redis.asyncio.retry import Retry
from redis.backoff import default_backoff
from redis.maint_notifications import MaintNotificationsConfig

from api.settings import Settings

Redis = _async_redis.Redis

type RedisClientName = Literal["app", "worker", "tasks", "task-results", "client-tasks", "client-task-results", "schedules"]

REDIS_RETRY = Retry(default_backoff(), retries=50, supported_errors=(RedisConnectionError,))
REDIS_MAINT_NOTIFICATIONS = MaintNotificationsConfig(enabled=False)


def get_redis_options(settings: Settings, name: RedisClientName) -> dict[str, Any]:
    return {
        "client_name": f"{settings.ENV.value}.{name}",
        "socket_timeout": 10,
        "socket_connect_timeout": 3,
        "retry": REDIS_RETRY,
        "maint_notifications_config": REDIS_MAINT_NOTIFICATIONS,
    }


async def create_redis(settings: Settings) -> AsyncIterator[Redis]:
    redis = Redis.from_url(
        settings.REDIS_URL,
        **get_redis_options(settings, "worker" if settings.IS_WORKER else "app"),
        decode_responses=True,
        max_connections=2**31,
    )
    yield redis
    await redis.aclose()


async def get_redis(request: Request) -> Redis:
    return request.state.redis


__all__ = [
    "Redis",
    "PubSub",
    "REDIS_RETRY",
    "REDIS_MAINT_NOTIFICATIONS",
    "create_redis",
    "get_redis",
    "get_redis_options",
]
