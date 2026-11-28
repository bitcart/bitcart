import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlsplit

import pytest
from pydantic import ValidationError
from redis.exceptions import TimeoutError as RedisTimeoutError
from taskiq import ScheduledTask
from taskiq.api import run_receiver_task
from taskiq.result import TaskiqResult

from api import tasks, utils
from api.redis import (
    Redis,
    create_redis,
    get_redis_options,
)
from api.settings import Settings
from api.types import TasksBroker

pytestmark = pytest.mark.anyio


@pytest.fixture
async def redis(settings: Settings) -> AsyncIterator[Redis]:
    async with contextlib.asynccontextmanager(create_redis)(settings) as redis:
        yield redis


class RedisProxy:
    def __init__(self, target_url: str) -> None:
        target = urlsplit(target_url)
        self.target = (target.hostname, target.port or 6379)
        self.port = 0
        self.connections = 0
        self.server: asyncio.Server | None = None
        self.writers: set[asyncio.StreamWriter] = set()

    async def pipe(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(OSError):
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        writer.close()

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        upstream_reader, upstream_writer = await asyncio.open_connection(*self.target)
        self.writers |= {writer, upstream_writer}
        await asyncio.gather(self.pipe(reader, upstream_writer), self.pipe(upstream_reader, writer))

    async def start(self) -> None:
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", self.port)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        assert self.server
        self.server.close()
        for writer in self.writers:
            writer.close()
        self.writers.clear()


@pytest.fixture
async def redis_proxy(settings: Settings) -> AsyncIterator[RedisProxy]:
    proxy = RedisProxy(settings.REDIS_URL)
    await proxy.start()
    yield proxy
    await proxy.stop()


@pytest.mark.parametrize(
    "url",
    ["redis://:secret@redis:6379/3", "rediss://redis", "unix:///run/redis/redis.sock?db=2"],
)
def test_redis_url_accepts(url: str) -> None:
    assert url == Settings(REDIS_URL=url).REDIS_URL


@pytest.mark.parametrize(
    "url",
    ["http://redis:6379", "redis://:sec/ret@redis:6379/0"],
)
def test_redis_url_rejects_without_printing_it(url: str) -> None:
    with pytest.raises(ValidationError) as e:
        Settings(REDIS_URL=url)
    assert "REDIS_URL" in str(e.value)
    assert not any(secret in str(e.value) for secret in ("sec/ret", "secret", "'sec'"))


def test_redis_options_fit_unix_connections(settings: Settings) -> None:
    pool = Redis.from_url("unix:///run/redis/redis.sock", **get_redis_options(settings, "app")).connection_pool
    connection: Any = pool.connection_class(**pool.connection_kwargs)
    assert (connection.socket_timeout, connection.socket_connect_timeout) == (10, 3)


def test_every_redis_client_shares_the_options() -> None:
    pools = [
        tasks.broker.connection_pool,
        tasks.client_tasks_broker.connection_pool,
        tasks.broker.result_backend.redis_pool,  # type: ignore[attr-defined]
        tasks.client_tasks_broker.result_backend.redis_pool,  # type: ignore[attr-defined]
        tasks.redis_scheduler_source._connection_pool,
    ]
    names = {pool.connection_kwargs["client_name"].partition(".")[2] for pool in pools}
    assert names == {"tasks", "task-results", "client-tasks", "client-task-results", "schedules"}
    assert all(pool.connection_kwargs["socket_timeout"] == 10 for pool in pools)


async def test_timeouts_are_not_retried(settings: Settings) -> None:
    attempts = 0

    async def ignore_client(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal attempts
        attempts += 1
        await asyncio.sleep(5)
        writer.close()

    server = await asyncio.start_server(ignore_client, "127.0.0.1", 0)
    options = {**get_redis_options(settings, "app"), "socket_timeout": 0.1}
    async with Redis.from_url(f"redis://127.0.0.1:{server.sockets[0].getsockname()[1]}", **options) as client:
        with pytest.raises(RedisTimeoutError):
            await client.ping()
    server.close()
    assert attempts == 1


async def test_receiver_does_not_spin_while_redis_is_down(
    settings: Settings, redis_proxy: RedisProxy, caplog: pytest.LogCaptureFixture
) -> None:
    logging.getLogger("taskiq.receiver").disabled = False
    broker = TasksBroker(
        url=f"redis://127.0.0.1:{redis_proxy.port}/0",
        queue_name=utils.common.unique_id(),
        **get_redis_options(settings, "tasks"),
    )
    executed = asyncio.Event()

    @broker.task("test_receiver")
    async def run() -> None:
        executed.set()

    broker.is_worker_process = True
    await redis_proxy.stop()
    receiver = asyncio.create_task(run_receiver_task(broker))
    try:
        with caplog.at_level(logging.WARNING, logger="taskiq.receiver"):
            await asyncio.sleep(1)
        assert "Exception found while listening to the broker" not in caplog.text
        assert not receiver.done()
        await redis_proxy.start()
        async with asyncio.timeout(5):
            while not executed.is_set():
                await run.kiq()
                await asyncio.sleep(0.05)
    finally:
        receiver.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await receiver
        await broker.shutdown()


async def test_listening_outlives_the_socket_timeout_and_a_restart(settings: Settings, redis_proxy: RedisProxy) -> None:
    options = {**get_redis_options(settings, "app"), "socket_timeout": 0.2}
    async with Redis.from_url(f"redis://127.0.0.1:{redis_proxy.port}/0", **options) as client:
        channel = utils.common.unique_id()
        subscriber = await utils.redis.make_subscriber(client, channel)
        received: asyncio.Queue[Any] = asyncio.Queue()

        async def listen() -> None:
            async for message in utils.redis.listen_channel(subscriber):
                received.put_nowait(message)

        listener = asyncio.create_task(listen())
        connections = redis_proxy.connections
        await asyncio.sleep(1)
        assert redis_proxy.connections == connections
        await utils.redis.publish_message(client, channel, "before")
        async with asyncio.timeout(2):
            assert await received.get() == "before"
        await redis_proxy.stop()
        await asyncio.sleep(0.5)
        await redis_proxy.start()
        async with asyncio.timeout(5):
            while received.empty():
                await utils.redis.publish_message(client, channel, "after")
                await asyncio.sleep(0.05)
        listener.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await listener
        await subscriber.aclose()


async def test_results_and_schedules_are_stored_as_json(redis: Redis) -> None:
    result: TaskiqResult[Any] = TaskiqResult(is_err=False, return_value={"amount": "0.1"}, execution_time=0.1)
    task_id = utils.common.unique_id()
    await tasks.broker.result_backend.set_result(task_id, result)
    assert json.loads(str(await redis.getdel(task_id)))["return_value"] == {"amount": "0.1"}
    schedule = ScheduledTask(
        task_name="rates_action", labels={}, args=[], kwargs={}, cron="0 0 1 1 *", schedule_id=utils.common.unique_id()
    )
    await tasks.redis_scheduler_source.add_schedule(schedule)
    try:
        assert json.loads(str(await redis.get(f"schedule:data:{schedule.schedule_id}")))["cron"] == schedule.cron
    finally:
        await tasks.redis_scheduler_source.delete_schedule(schedule.schedule_id)


async def test_rate_limit_counts_and_expires_atomically(redis: Redis) -> None:
    key = utils.common.unique_id()
    results = await asyncio.gather(
        *(utils.redis.check_rate_limit(redis, key, 10, 60, "Too many") for _ in range(50)), return_exceptions=True
    )
    assert results.count(None) == 10
    assert 0 < await redis.ttl(key) <= 60
    await redis.persist(key)
    with pytest.raises(Exception, match="Too many"):
        await utils.redis.check_rate_limit(redis, key, 10, 60, "Too many")
    assert 0 < await redis.ttl(key) <= 60
    await redis.delete(key)
