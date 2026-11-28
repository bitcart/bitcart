from __future__ import annotations

import json as json_module
import random
from collections.abc import Generator
from contextlib import contextmanager
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

from httpx import AsyncClient
from httpx_ws.transport import ASGIWebSocketTransport
from outbound_guard import OutboundGuard, parse_destination

from api import utils
from api.settings import Settings
from tests.fixtures import static_data

if TYPE_CHECKING:
    import pytest_mock
    from fastapi import FastAPI
    from httpx import AsyncClient as TestClient
    from httpx import Response


async def get_totp_key(client: AsyncClient, token: str) -> str:
    resp = await client.get("/users/2fa/totp/setup", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200, resp.text
    return resp.json()["key"]


def make_client(app: FastAPI) -> AsyncClient:
    client_ip = f"test-{utils.common.unique_id()}"
    return AsyncClient(transport=ASGIWebSocketTransport(app=app, client=(client_ip, 123)), base_url="http://testserver")


def allow_outbound(mocker: pytest_mock.MockerFixture, *hosts: str) -> None:
    allowed = frozenset(parse_destination(host) for host in hosts)
    mocker.patch.object(OutboundGuard, "get_allowed", AsyncMock(return_value=allowed))


async def set_allowed_hosts(client: TestClient, token: str, hosts: Any) -> Response:
    headers = {"Authorization": f"Bearer {token}"}
    return await client.post("/manage/policies", json={"allowed_internal_hosts": hosts}, headers=headers)


async def create_user(client: TestClient, *, token: str | None = None, **custom_attrs: Any) -> dict[str, Any]:
    default_attrs = {
        "email": f"user_{utils.common.unique_id()}@bitcart.test",
        "password": static_data.USER_PWD,
        "is_superuser": True,
    }
    user = await create_model_obj(client, "users", default_attrs, custom_attrs, token=token)
    token = user.pop("token")
    await client.delete(f"/token/{token}", headers={"Authorization": f"Bearer {token}"})
    return user


async def create_token(client: TestClient, user: dict[str, Any], **custom_attrs: Any) -> dict[str, Any]:
    default_attrs = {
        "email": user["email"],
        "password": static_data.USER_PWD,
        "permissions": ["full_control"],
    }
    return await create_model_obj(client, "token", default_attrs, custom_attrs)


async def create_invoice(client: TestClient, token: str, **custom_attrs: Any) -> dict[str, Any]:
    store_id = custom_attrs.pop("store_id") if "store_id" in custom_attrs else (await create_store(client, token))["id"]
    default_attrs = {
        "price": random.randint(1, 10),
        "store_id": store_id,
    }
    return await create_model_obj(client, "invoices", default_attrs, custom_attrs, token=token)


async def create_product(client: TestClient, token: str, **custom_attrs: Any) -> dict[str, Any]:
    name = f"dummy_{utils.common.unique_id()}"
    store_id = custom_attrs.pop("store_id") if "store_id" in custom_attrs else (await create_store(client, token))["id"]
    default_attrs = {
        "name": name,
        "price": random.randint(1, 10),
        "quantity": random.randint(100, 200),
        "store_id": store_id,
    }
    return await create_model_obj(client, "products", default_attrs, custom_attrs, token=token)


async def create_wallet(client: TestClient, token: str, **custom_attrs: Any) -> dict[str, Any]:
    name = f"dummy_wallet_{utils.common.unique_id()}"
    default_attrs = {
        "name": name,
        "xpub": static_data.TEST_XPUB,
    }
    return await create_model_obj(client, "wallets", default_attrs, custom_attrs, token=token)


async def create_store(
    client: TestClient,
    token: str,
    custom_store_attrs: dict[str, Any] | None = None,
    custom_wallet_attrs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if custom_wallet_attrs is None:
        custom_wallet_attrs = {}
    if custom_store_attrs is None:
        custom_store_attrs = {}
    wallet = await create_wallet(client, token, **custom_wallet_attrs)
    name = f"dummy_store_{utils.common.unique_id()}"
    default_attrs = {
        "name": name,
        "wallets": [wallet["id"]],
    }
    return await create_model_obj(client, "stores", default_attrs, custom_store_attrs, token=token)


async def create_discount(client: TestClient, token: str, **custom_attrs: Any) -> dict[str, Any]:
    name = f"dummy_discount_{utils.common.unique_id()}"
    end_date = utils.time.now() + timedelta(days=1)
    default_attrs = {
        "name": name,
        "percent": 5,
        "promocode": "TEST",
        "end_date": end_date.isoformat(),
    }
    return await create_model_obj(client, "discounts", default_attrs, custom_attrs, token=token)


async def create_notification(client: TestClient, token: str, **custom_attrs: Any) -> dict[str, Any]:
    name = f"dummy_notf_{utils.common.unique_id()}"
    default_attrs = {
        "name": name,
        "provider": "Telegram",
        "data": {},
    }
    return await create_model_obj(client, "notifications", default_attrs, custom_attrs, token=token)


async def create_payout(
    client: TestClient,
    token: str,
    custom_payout_attrs: dict[str, Any] | None = None,
    custom_store_attrs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if custom_store_attrs is None:
        custom_store_attrs = {}
    if custom_payout_attrs is None:
        custom_payout_attrs = {}
    if "store_id" not in custom_payout_attrs:
        store = await create_store(client, token, **custom_store_attrs)
        custom_payout_attrs = {"store_id": store["id"], "wallet_id": store["wallets"][0], **custom_payout_attrs}
    default_attrs = {"amount": 5, "destination": static_data.PAYOUT_DESTINATION}
    return await create_model_obj(client, "payouts", default_attrs, custom_payout_attrs, token=token)


async def create_model_obj(
    client: TestClient,
    endpoint: str,
    default_attrs: dict[str, Any],
    custom_attrs: dict[str, Any] | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    if custom_attrs is None:
        custom_attrs = {}
    attrs = {**default_attrs, **custom_attrs}
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    if endpoint in static_data.FILE_UPLOAD_ENDPOINTS:
        resp = await client.post(endpoint, data={"data": json_module.dumps(attrs)}, headers=headers)
    else:
        resp = await client.post(endpoint, json=attrs, headers=headers)
    assert resp.status_code == 200, resp.json()
    return resp.json()


@contextmanager
def enabled_logs(settings: Settings, datadir: str | None = None) -> Generator[None]:
    old_datadir = settings.DATADIR
    settings.DATADIR = datadir or "tests/fixtures"
    settings.LOG_FILE_NAME = "bitcart.log"
    yield
    settings.DATADIR = old_datadir
    settings.LOG_FILE_NAME = None
