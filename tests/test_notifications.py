from __future__ import annotations

import itertools
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
import pytest_mock
from dishka import Scope
from fastapi import FastAPI
from sqlalchemy import update

from api import constants, models, utils
from api.db import AsyncSession
from api.exceptions import EmailNotConfiguredError, EmailSendError
from api.ext.notifiers import all_notifers, get_safe_data
from api.schemas.tasks import RetryNotificationMessage
from api.services.email import Mailer
from api.services.notification_manager import MAX_ATTEMPTS, RETRY_DELAYS, NotificationManager, NotifyResult
from tests.helper import create_notification, create_store

if TYPE_CHECKING:
    from httpx import AsyncClient as TestClient

pytestmark = pytest.mark.anyio

DISCORD = {"webhook_id": "0" * 18, "webhook_token": "a" * 68}
MATRIX = {"user": "bot", "password": "password", "targets": ["#room:matrix.org"]}


async def create_notified_store(client: TestClient, token: str, provider: str, data: dict[str, Any]) -> str:
    notification = await create_notification(client, token, provider=provider, data=data)
    store = await create_store(client, token, custom_store_attrs={"notifications": [notification["id"]]})
    return store["id"]


async def notify(app: FastAPI, client: TestClient, token: str, provider: str, data: dict[str, Any]) -> NotifyResult:
    store_id = await create_notified_store(client, token, provider, data)
    manager = await app.state.dishka_container.get(NotificationManager)
    return await manager.notify(store_id, "Text")


def scheduled_retry(schedule_by_time: AsyncMock, since: datetime) -> RetryNotificationMessage:
    task_name, retry_at, retry = schedule_by_time.call_args.args
    assert task_name == "retry_notification"
    assert since <= retry_at - timedelta(seconds=RETRY_DELAYS[retry.attempt - 2]) <= utils.time.now()
    return retry


async def test_only_allowed_providers_are_available(client: TestClient) -> None:
    providers = {"Telegram", "Discord", "Slack", "Pushover", "Simplepush", "Matrix", "E-Mail"}
    assert set((await client.get("/notifications/list")).json()["result"]) == providers
    schema = (await client.get("/notifications/schema")).json()
    assert set(schema) == providers
    for provider in schema.values():
        assert not {"redirect", "template", "retry", "wait", "optional"} & {item["key"] for item in provider["properties"]}
    assert not {"host", "port", "mode", "path"} & {item["key"] for item in schema["Matrix"]["properties"]}


async def test_removed_provider_is_kept_with_an_error_and_not_sent(
    app: FastAPI, client: TestClient, token: str, mocker: pytest_mock.MockerFixture, schedule_by_time: AsyncMock
) -> None:
    instantiate = mocker.patch("apprise.Apprise.instantiate")
    result = await notify(app, client, token, "JSON", {})
    assert (result.sent, result.failed) == (0, 1)
    instantiate.assert_not_called()
    schedule_by_time.assert_not_called()
    stored = (await client.get("/notifications", headers={"Authorization": f"Bearer {token}"})).json()["result"][0]
    assert (stored["provider"], stored["error"]) == ("JSON", True)


def test_retry_offsets_become_delays_between_attempts() -> None:
    assert tuple(itertools.accumulate(RETRY_DELAYS)) == constants.NOTIFICATION_RETRY_OFFSETS
    assert all(delay > 0 for delay in RETRY_DELAYS)


def test_unsafe_and_unknown_arguments_are_not_passed_to_providers() -> None:
    schema = next(notifier for notifier in all_notifers() if notifier["service_name"] == "Telegram")
    data = {
        "bot_token": "token",
        "verify": False,
        "asset": {},
        "template": "custom",
        "redirect": "yes",
        "retry": 10,
        "wait": 20,
        "optional": True,
    }
    assert get_safe_data(schema, data) == {"bot_token": "token"}


async def test_failed_sends_are_retried_on_a_schedule(
    app: FastAPI, client: TestClient, token: str, mocker: pytest_mock.MockerFixture, schedule_by_time: AsyncMock
) -> None:
    manager = await app.state.dishka_container.get(NotificationManager)
    post = mocker.patch("requests.post", return_value=mocker.Mock(status_code=500, content=b""))
    since = utils.time.now()
    result = await notify(app, client, token, "Discord", {**DISCORD, "retry": 10})
    assert (result.sent, result.failed, post.call_count) == (0, 1, 1)
    retry = scheduled_retry(schedule_by_time, since)
    assert (retry.attempt, retry.text) == (2, "Text")
    assert since <= retry.created_at <= utils.time.now()
    for attempt in range(2, MAX_ATTEMPTS):
        schedule_by_time.reset_mock()
        since = utils.time.now()
        await manager.retry(retry)
        retry = scheduled_retry(schedule_by_time, since)
        assert retry.attempt == attempt + 1
    schedule_by_time.reset_mock()
    await manager.retry(retry)
    schedule_by_time.assert_not_called()
    assert post.call_count == MAX_ATTEMPTS


async def test_unconfigured_email_is_not_retried(
    app: FastAPI, client: TestClient, token: str, schedule_by_time: AsyncMock
) -> None:
    result = await notify(app, client, token, "E-Mail", {})
    assert (result.sent, result.failed) == (0, 1)
    assert isinstance(result.errors[0].__cause__, EmailNotConfiguredError)
    schedule_by_time.assert_not_called()


async def test_email_send_failures_are_retried(
    app: FastAPI, client: TestClient, token: str, mocker: pytest_mock.MockerFixture, schedule_by_time: AsyncMock
) -> None:
    mocker.patch.object(Mailer, "send", side_effect=EmailSendError("SMTP is down"))
    result = await notify(app, client, token, "E-Mail", {})
    assert (result.sent, result.failed) == (0, 1)
    assert schedule_by_time.call_args.args[2].attempt == 2


async def test_retry_stops_once_delivered(
    app: FastAPI, client: TestClient, token: str, mocker: pytest_mock.MockerFixture, schedule_by_time: AsyncMock
) -> None:
    manager = await app.state.dishka_container.get(NotificationManager)
    failure, success = mocker.Mock(status_code=500, content=b""), mocker.Mock(status_code=204, content=b"")
    post = mocker.patch("requests.post", side_effect=[failure, success])
    await notify(app, client, token, "Discord", DISCORD)
    retry = schedule_by_time.call_args.args[2]
    schedule_by_time.reset_mock()
    await manager.retry(retry)
    assert post.call_count == 2
    schedule_by_time.assert_not_called()


async def test_stale_or_detached_retries_are_dropped(
    app: FastAPI, client: TestClient, token: str, mocker: pytest_mock.MockerFixture, schedule_by_time: AsyncMock
) -> None:
    manager = await app.state.dishka_container.get(NotificationManager)
    post = mocker.patch("requests.post", return_value=mocker.Mock(status_code=500, content=b""))
    await notify(app, client, token, "Discord", DISCORD)
    retry = schedule_by_time.call_args.args[2]
    schedule_by_time.reset_mock()
    stale = retry.created_at - timedelta(seconds=constants.NOTIFICATION_MAX_AGE + 1)
    await manager.retry(retry.model_copy(update={"created_at": stale}))
    await manager.retry(retry.model_copy(update={"notification_id": "removed"}))
    await manager.retry(retry.model_copy(update={"store_id": "removed"}))
    assert post.call_count == 1
    schedule_by_time.assert_not_called()


async def test_queued_notifications_are_sent_by_the_worker(
    app: FastAPI, client: TestClient, token: str, mocker: pytest_mock.MockerFixture, schedule_by_time: AsyncMock
) -> None:
    manager = await app.state.dishka_container.get(NotificationManager)
    post = mocker.patch("requests.post", return_value=mocker.Mock(status_code=204, content=b""))
    store_id = await create_notified_store(client, token, "Discord", DISCORD)
    await manager.queue(store_id, "Text")
    task_name, send_at, message = schedule_by_time.call_args.args
    assert (task_name, send_at, message.store_id, message.text) == ("send_notification", message.created_at, store_id, "Text")
    await manager.send_queued(message)
    assert post.call_count == 1
    stale = message.created_at - timedelta(seconds=constants.NOTIFICATION_MAX_AGE + 1)
    await manager.send_queued(message.model_copy(update={"created_at": stale}))
    assert post.call_count == 1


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
    await manager.notify(store["id"], "Text")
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
    result = await manager.notify(store["id"], "Text")
    assert (result.sent, result.failed) == (0, 1)
    assert get.call_args_list == post.call_args_list == []
    assert (await client.get(f"/notifications/{notification['id']}", headers=headers)).json()["error"]
