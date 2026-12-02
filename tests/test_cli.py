from __future__ import annotations

import functools
from typing import TYPE_CHECKING, Any

import anyio
import pytest
import pytest_mock
from typer.testing import CliRunner, Result

from api.cli import app
from tests.conftest import build_test_container
from tests.fixtures import static_data

if TYPE_CHECKING:
    from httpx import AsyncClient as TestClient

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def cli_uses_test_providers(mocker: pytest_mock.MockerFixture, worker_id: str) -> None:
    mocker.patch("api.cli.container.build_container", functools.partial(build_test_container, worker_id=worker_id))


async def run_cli(*args: str, stdin: str = "") -> Result:
    return await anyio.to_thread.run_sync(functools.partial(CliRunner().invoke, app, list(args), input=stdin))


async def can_log_in(client: TestClient, user: dict[str, Any], password: str) -> bool:
    return (await client.post("/token", json={"email": user["email"], "password": password})).status_code == 200


async def test_reset_password_reads_stdin_and_logs_out(client: TestClient, user: dict[str, Any], token: str) -> None:
    result = await run_cli("reset-password", user["email"], stdin=" new password \n")
    assert result.exit_code == 0, result.output
    assert await can_log_in(client, user, " new password ")
    assert not await can_log_in(client, user, static_data.USER_PWD)
    assert (await client.get("/users/me", headers={"Authorization": f"Bearer {token}"})).status_code == 401


async def test_reset_password_needs_a_known_user_and_a_password(client: TestClient, user: dict[str, Any]) -> None:
    for email, stdin, error in (
        (user["email"], "\n", "Password must be at least 8 characters"),
        (user["email"], " 1234567 \n", "Password must be at least 8 characters"),
        ("missing@example.com", "", "User missing@example.com not found"),
    ):
        result = await run_cli("reset-password", email, stdin=stdin)
        assert result.exit_code != 0
        assert error in result.output
    assert await can_log_in(client, user, static_data.USER_PWD)


async def test_update_plugins_prints_the_results(mocker: pytest_mock.MockerFixture) -> None:
    mocker.patch("api.services.plugin_manager.PluginManager.update_plugins", return_value={"plugin": "updated"})
    result = await run_cli("update-plugins")
    assert (result.exit_code, result.output) == (0, "plugin: updated\n")
