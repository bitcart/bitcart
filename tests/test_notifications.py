from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
import pytest_mock
from dishka import Scope
from fastapi import FastAPI
from sqlalchemy import update

from api import models
from api.db import AsyncSession
from api.ext.notifiers import all_notifers, get_safe_data
from api.services.notification_manager import NotificationManager, NotifyResult
from tests.helper import create_notification, create_store

if TYPE_CHECKING:
    from httpx import AsyncClient as TestClient

pytestmark = pytest.mark.anyio

DISCORD = {"webhook_id": "0" * 18, "webhook_token": "a" * 68}
MATRIX = {"user": "bot", "password": "password", "targets": ["#room:matrix.org"]}


async def notify(app: FastAPI, client: TestClient, token: str, provider: str, data: dict[str, Any]) -> NotifyResult:
    notification = await create_notification(client, token, provider=provider, data=data)
    store = await create_store(client, token, custom_store_attrs={"notifications": [notification["id"]]})
    manager = await app.state.dishka_container.get(NotificationManager)
    return await manager.notify(models.Store(id=store["id"]), "Text")


async def test_only_allowed_providers_are_available(client: TestClient) -> None:
    providers = {"Telegram", "Discord", "Slack", "Pushover", "Simplepush", "Matrix", "E-Mail"}
    assert set((await client.get("/notifications/list")).json()["result"]) == providers
    schema = (await client.get("/notifications/schema")).json()
    assert set(schema) == providers
    for provider in schema.values():
        assert not {"redirect", "template"} & {item["key"] for item in provider["properties"]}
    assert not {"host", "port", "mode", "path"} & {item["key"] for item in schema["Matrix"]["properties"]}


async def test_removed_provider_is_kept_with_an_error_and_not_sent(
    app: FastAPI, client: TestClient, token: str, mocker: pytest_mock.MockerFixture
) -> None:
    instantiate = mocker.patch("apprise.Apprise.instantiate")
    result = await notify(app, client, token, "JSON", {})
    assert (result.sent, result.failed) == (0, 1)
    instantiate.assert_not_called()
    stored = (await client.get("/notifications", headers={"Authorization": f"Bearer {token}"})).json()["result"][0]
    assert (stored["provider"], stored["error"]) == ("JSON", True)


def test_unsafe_and_unknown_arguments_are_not_passed_to_providers() -> None:
    schema = next(notifier for notifier in all_notifers() if notifier["service_name"] == "Telegram")
    data = {"bot_token": "token", "verify": False, "asset": {}, "template": "custom", "redirect": "yes"}
    assert get_safe_data(schema, data) == {"bot_token": "token", "verify": False}


async def test_providers_get_no_templates_and_no_redirects(
    app: FastAPI, client: TestClient, token: str, mocker: pytest_mock.MockerFixture, tmp_path: Any
) -> None:
    template_file = tmp_path / "template.json"
    template_file.write_text('{"content": "from template"}')
    post = mocker.patch("requests.post")
    await notify(app, client, token, "Discord", {**DISCORD, "template": str(template_file), "redirect": "yes"})
    assert "from template" not in str(post.call_args)
    assert post.call_args.kwargs["allow_redirects"] is False


async def test_matrix_sends_only_to_matrix_org(
    app: FastAPI, client: TestClient, token: str, mocker: pytest_mock.MockerFixture
) -> None:
    headers = {"Authorization": f"Bearer {token}"}
    other_server = {**MATRIX, "host": "matrix.example.com"}
    resp = await client.post(
        "/notifications", json={"name": "test", "provider": "Matrix", "data": other_server}, headers=headers
    )
    assert (resp.status_code, resp.json()["detail"]) == (422, "Matrix can only send to matrix.org")
    notification = await create_notification(client, token, provider="Matrix", data={**MATRIX, "port": 8080})
    resp = await client.patch(f"/notifications/{notification['id']}", json={"data": other_server}, headers=headers)
    assert resp.status_code == 422
    store = await create_store(client, token, custom_store_attrs={"notifications": [notification["id"]]})
    manager = await app.state.dishka_container.get(NotificationManager)
    get = mocker.patch("requests.get", return_value=mocker.Mock(status_code=404, content=b"{}"))
    post = mocker.patch("requests.post", return_value=mocker.Mock(status_code=403, content=b"{}"))
    await manager.notify(models.Store(id=store["id"]), "Text")
    urls = [call.args[0] for call in get.call_args_list + post.call_args_list]
    assert urls
    assert all(url.startswith("https://matrix.org/") for url in urls)
    async with app.state.dishka_container(scope=Scope.SESSION) as container:
        session = await container.get(AsyncSession)
        await session.execute(
            update(models.Notification).where(models.Notification.id == notification["id"]).values(data=other_server)
        )
    get.reset_mock()
    post.reset_mock()
    result = await manager.notify(models.Store(id=store["id"]), "Text")
    assert (result.sent, result.failed) == (0, 1)
    assert get.call_args_list == post.call_args_list == []
    assert (await client.get(f"/notifications/{notification['id']}", headers=headers)).json()["error"]
