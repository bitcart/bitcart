import asyncio
import contextlib
from datetime import datetime
from typing import Any

import pytest
import pytest_mock
from fastapi import FastAPI
from sqlalchemy import text

from api import utils
from api.db import create_async_engine
from api.services.crud.repositories import InvoiceRepository
from api.services.payment_processor import PaymentProcessor
from api.settings import Settings

pytestmark = pytest.mark.anyio

TERMINATE_CONNECTION = text("SELECT pg_terminate_backend(:pid)")


async def test_pooled_connections_survive_a_restart(settings: Settings, worker_database: str) -> None:
    dsn = settings.build_postgres_dsn(db_name=worker_database)
    engine = create_async_engine(settings, "test", dsn=dsn)
    admin_engine = create_async_engine(settings, "test", dsn=dsn)
    async with engine.connect() as connection:
        pid = (await connection.execute(text("SELECT pg_backend_pid()"))).scalar_one()
    async with admin_engine.connect() as connection:
        await connection.execute(TERMINATE_CONNECTION, {"pid": pid})
    async with engine.connect() as connection:
        assert (await connection.execute(text("SELECT pg_backend_pid()"))).scalar_one() != pid
    await engine.dispose()
    await admin_engine.dispose()


async def test_invoice_expiration_survives_a_lost_connection(app: FastAPI, mocker: pytest_mock.MockerFixture) -> None:
    payment_processor = await app.state.dishka_container.get(PaymentProcessor)
    get_invoices_for_expiry = InvoiceRepository.get_invoices_for_expiry
    calls = 0
    recovered = asyncio.Event()

    async def lose_first_connection(self: InvoiceRepository, now: datetime) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            await self.session.execute(text("SELECT pg_terminate_backend(pg_backend_pid())"))
        result = await get_invoices_for_expiry(self, now)
        recovered.set()
        return result

    mocker.patch.object(InvoiceRepository, "get_invoices_for_expiry", lose_first_connection)
    loop_task = asyncio.create_task(payment_processor.manage_invoice_expiration())
    recovered_task = asyncio.create_task(recovered.wait())
    try:
        done, _ = await asyncio.wait({loop_task, recovered_task}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
        assert done == {recovered_task}
    finally:
        for task in (loop_task, recovered_task):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


async def test_run_repeated_continues_after_an_error() -> None:
    calls = 0
    repeated = asyncio.Event()

    async def fail_once() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("connection lost")
        repeated.set()

    task = asyncio.create_task(utils.common.run_repeated(fail_once, 0))
    try:
        async with asyncio.timeout(2):
            await repeated.wait()
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, ConnectionError):
            await task
