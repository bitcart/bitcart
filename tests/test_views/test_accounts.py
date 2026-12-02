from __future__ import annotations

import asyncio
import json
import shlex
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pyotp
import pytest
import pytest_mock
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from dishka import Scope
from fastapi import FastAPI
from fido2.cose import ES256
from fido2.utils import sha256, websafe_encode
from fido2.webauthn import AttestationObject, AttestedCredentialData, AuthenticatorData, CollectedClientData

from api import utils
from api.constants import (
    RESET_FINALIZE_MAX_ATTEMPTS,
    RESET_REQUEST_MAX_ATTEMPTS,
    TFA_ALERT_MIN_ATTEMPTS,
    TFA_LOGIN_EXPIRATION,
    TFA_PENDING_MAX_ATTEMPTS,
    TFA_USER_MAX_ATTEMPTS,
)
from api.redis import Redis
from api.services.crud.repositories import UserRepository
from api.services.crud.tokens import TFA_REDIS_KEY
from api.services.crud.users import UserService
from api.services.two_factor import TwoFactorService
from tests.conftest import TOTPClock
from tests.fixtures import static_data
from tests.helper import create_token, get_totp_key, make_client

if TYPE_CHECKING:
    from httpx import AsyncClient as TestClient
    from httpx import Response

pytestmark = pytest.mark.anyio

NEW_PASSWORD = "new-password"
AUTH_HOST = "bitcart.example.com"
WRONG_CODE = "wrong-code"


class SecurityKey:
    def __init__(self) -> None:
        self.private_key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = utils.common.unique_id().encode()
        self.credential = AttestedCredentialData.create(
            b"\0" * 16, self.credential_id, ES256.from_cryptography_key(self.private_key.public_key())
        )
        self.device = {"name": "key", "id": "device", "device_data": self.credential.hex()}

    def register(self, options: dict[str, Any]) -> dict[str, Any]:
        client_data = CollectedClientData.create(
            CollectedClientData.TYPE.CREATE, options["publicKey"]["challenge"], f"https://{AUTH_HOST}"
        )
        flags = AuthenticatorData.FLAG.UP | AuthenticatorData.FLAG.AT
        auth_data = AuthenticatorData.create(sha256(AUTH_HOST.encode()), flags, 0, bytes(self.credential))
        return {
            "id": websafe_encode(self.credential_id),
            "rawId": websafe_encode(self.credential_id),
            "type": "public-key",
            "response": {
                "clientDataJSON": websafe_encode(client_data),
                "attestationObject": websafe_encode(AttestationObject.create("none", auth_data, {})),
            },
        }

    def sign(self, options: dict[str, Any]) -> dict[str, Any]:
        client_data = CollectedClientData.create(
            CollectedClientData.TYPE.GET, options["publicKey"]["challenge"], f"https://{AUTH_HOST}"
        )
        auth_data = AuthenticatorData.create(sha256(AUTH_HOST.encode()), AuthenticatorData.FLAG.UP, 1)
        signature = self.private_key.sign(bytes(auth_data) + client_data.hash, ec.ECDSA(hashes.SHA256()))
        return {
            "id": websafe_encode(self.credential_id),
            "rawId": websafe_encode(self.credential_id),
            "type": "public-key",
            "response": {
                "clientDataJSON": websafe_encode(client_data),
                "authenticatorData": websafe_encode(auth_data),
                "signature": websafe_encode(signature),
            },
        }


@pytest.fixture
async def redis(app: FastAPI) -> Redis:
    return await app.state.dishka_container.get(Redis)


@pytest.fixture
def sent_emails(mocker: pytest_mock.MockerFixture) -> AsyncMock:
    mocker.patch("api.services.email.EmailService.is_enabled", return_value=True)
    return mocker.patch("api.services.email.Mailer.send", autospec=True)


@pytest.fixture
def email_codes(sent_emails: AsyncMock, mocker: pytest_mock.MockerFixture) -> list[str]:
    codes: list[str] = []
    mocker.patch("api.utils.routing.get_redirect_url", side_effect=lambda _, code: codes.append(code))
    return codes


def subjects(sent_emails: AsyncMock) -> list[str]:
    return [call.args[2] for call in sent_emails.call_args_list]


async def update_user(app: FastAPI, user_id: str, **values: Any) -> None:
    async with app.state.dishka_container(scope=Scope.SESSION) as container:
        user_service = await container.get(UserService)
        (await user_service.get(user_id)).update(**values)


async def get_user(app: FastAPI, user_id: str) -> Any:
    async with app.state.dishka_container(scope=Scope.SESSION) as container:
        return await (await container.get(UserService)).get(user_id)


async def enable_totp(client: TestClient, user: dict[str, Any], clock: TOTPClock) -> list[str]:
    token = (await create_token(client, user, permissions=["full_control"]))["access_token"]
    user["totp_key"] = await get_totp_key(client, token)
    resp = await client.post(
        "/users/2fa/totp/verify",
        json={"code": clock.code(user["totp_key"]), "password": static_data.USER_PWD},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200
    return resp.json()


async def log_in(client: TestClient, user: dict[str, Any]) -> str:
    resp = await client.post("/token", json={"email": user["email"], "password": static_data.USER_PWD})
    assert resp.json()["tfa_required"] is True
    return resp.json()["tfa_code"]


async def send_code(client: TestClient, login_code: str, code: str) -> Response:
    return await client.post("/token/2fa/totp", json={"token": login_code, "code": code})


async def request_reset(client: TestClient, user: dict[str, Any], codes: list[str]) -> str:
    assert (await client.post("/users/reset_password", json={"email": user["email"]})).json() is True
    return codes[-1]


async def finalize_reset(client: TestClient, code: str, **data: Any) -> Response:
    return await client.post("/users/reset_password/finalize", json={"code": code, "password": NEW_PASSWORD, **data})


async def has_password(client: TestClient, user: dict[str, Any], password: str) -> bool:
    return (await client.post("/token", json={"email": user["email"], "password": password})).status_code == 200


async def test_login_code_lives_15_minutes_or_until_the_fifth_wrong_code(
    client: TestClient, limited_user: dict[str, Any], totp_clock: TOTPClock, redis: Redis
) -> None:
    await enable_totp(client, limited_user, totp_clock)
    login_code = await log_in(client, limited_user)
    assert 0 < await redis.ttl(f"{TFA_REDIS_KEY}:{login_code}") <= TFA_LOGIN_EXPIRATION
    for _ in range(TFA_PENDING_MAX_ATTEMPTS):
        await send_code(client, login_code, WRONG_CODE)
    assert not await redis.exists(f"{TFA_REDIS_KEY}:{login_code}")
    login_code = await log_in(client, limited_user)
    for _ in range(TFA_PENDING_MAX_ATTEMPTS - 1):
        await send_code(client, login_code, WRONG_CODE)
    assert (await send_code(client, login_code, totp_clock.next_code(limited_user["totp_key"]))).status_code == 200


async def test_odd_codes_are_just_wrong(client: TestClient, limited_user: dict[str, Any], totp_clock: TOTPClock) -> None:
    await enable_totp(client, limited_user, totp_clock)
    login_code = await log_in(client, limited_user)
    for code in ("a\x00b", "\ud800"):
        content = json.dumps({"token": login_code, "code": code})
        resp = await client.post("/token/2fa/totp", content=content, headers={"Content-Type": "application/json"})
        assert (resp.status_code, resp.json()["detail"]) == (422, "Invalid code")


def count_verified_guesses(mocker: pytest_mock.MockerFixture) -> MagicMock:
    return mocker.spy(TwoFactorService, "use_totp")


async def test_parallel_guesses_with_one_login_code(
    client: TestClient, limited_user: dict[str, Any], totp_clock: TOTPClock, mocker: pytest_mock.MockerFixture
) -> None:
    await enable_totp(client, limited_user, totp_clock)
    login_code = await log_in(client, limited_user)
    guesses = count_verified_guesses(mocker)
    responses = await asyncio.gather(*(send_code(client, login_code, f"{i:06}") for i in range(250)))
    assert {response.status_code for response in responses} == {422}
    assert guesses.call_count == TFA_PENDING_MAX_ATTEMPTS


async def test_parallel_guesses_with_many_login_codes(
    client: TestClient, limited_user: dict[str, Any], totp_clock: TOTPClock, mocker: pytest_mock.MockerFixture
) -> None:
    await enable_totp(client, limited_user, totp_clock)
    login_codes = [await log_in(client, limited_user) for _ in range(50)]
    guesses = count_verified_guesses(mocker)
    responses = await asyncio.gather(*(send_code(client, login_codes[i % 50], f"{i:06}") for i in range(250)))
    assert {response.status_code for response in responses} == {422, 429}
    assert guesses.call_count == TFA_USER_MAX_ATTEMPTS
    resp = await send_code(client, await log_in(client, limited_user), totp_clock.next_code(limited_user["totp_key"]))
    assert resp.status_code == 429


async def test_limit_is_per_user(
    client: TestClient, user: dict[str, Any], limited_user: dict[str, Any], totp_clock: TOTPClock, redis: Redis
) -> None:
    for account in (user, limited_user):
        await enable_totp(client, account, totp_clock)
    await redis.set(f"tfa_attempts:user:{limited_user['id']}", TFA_USER_MAX_ATTEMPTS - 1)
    statuses = [(await send_code(client, await log_in(client, limited_user), WRONG_CODE)).status_code for _ in range(2)]
    assert statuses == [422, 429]
    assert (await send_code(client, await log_in(client, user), totp_clock.next_code(user["totp_key"]))).status_code == 200


async def test_correct_code_resets_the_limit(
    client: TestClient, limited_user: dict[str, Any], totp_clock: TOTPClock, redis: Redis
) -> None:
    recovery_codes = await enable_totp(client, limited_user, totp_clock)
    await send_code(client, await log_in(client, limited_user), WRONG_CODE)
    assert (await send_code(client, await log_in(client, limited_user), recovery_codes[0])).status_code == 200
    assert not await redis.exists(f"tfa_attempts:user:{limited_user['id']}")


async def test_user_is_emailed_about_repeated_wrong_codes_once_an_hour(
    app: FastAPI,
    client: TestClient,
    limited_user: dict[str, Any],
    totp_clock: TOTPClock,
    sent_emails: AsyncMock,
    redis: Redis,
) -> None:
    await update_user(app, limited_user["id"], is_verified=True)
    await enable_totp(client, limited_user, totp_clock)
    sent_emails.reset_mock()
    for _ in range(TFA_ALERT_MIN_ATTEMPTS - 1):
        await send_code(client, await log_in(client, limited_user), WRONG_CODE)
    assert subjects(sent_emails) == []
    await send_code(client, await log_in(client, limited_user), WRONG_CODE)
    assert subjects(sent_emails) == ["Wrong two-factor code"]
    await send_code(client, await log_in(client, limited_user), WRONG_CODE)
    assert subjects(sent_emails) == ["Wrong two-factor code"]
    assert sent_emails.call_args.args[1] == limited_user["email"]
    assert await redis.ttl(f"tfa_alert:{limited_user['id']}") > 0


async def test_totp_code_cannot_be_reused(client: TestClient, limited_user: dict[str, Any], totp_clock: TOTPClock) -> None:
    await enable_totp(client, limited_user, totp_clock)
    key = limited_user["totp_key"]
    assert (await send_code(client, await log_in(client, limited_user), totp_clock.code(key))).status_code == 422
    code = totp_clock.next_code(key)
    login_codes = [await log_in(client, limited_user) for _ in range(9)]
    responses = await asyncio.gather(*(send_code(client, login_code, code) for login_code in login_codes))
    assert sorted(response.status_code for response in responses) == [200] + [422] * 8


async def test_totp_accepts_codes_one_step_away_once(
    client: TestClient, limited_user: dict[str, Any], totp_clock: TOTPClock
) -> None:
    await enable_totp(client, limited_user, totp_clock)
    totp = pyotp.TOTP(limited_user["totp_key"])
    totp_clock.time += timedelta(minutes=5)

    async def send_step(offset: int) -> int:
        code = totp.at(totp_clock.time, offset)
        return (await send_code(client, await log_in(client, limited_user), code)).status_code

    assert [await send_step(offset) for offset in (-2, -1, -1, 1, 0)] == [422, 200, 422, 200, 422]


async def test_only_one_request_consumes_a_login_code(
    client: TestClient, limited_user: dict[str, Any], totp_clock: TOTPClock, mocker: pytest_mock.MockerFixture
) -> None:
    await enable_totp(client, limited_user, totp_clock)
    login_code = await log_in(client, limited_user)
    mocker.patch("api.services.two_factor.TwoFactorService.verify_code")
    responses = await asyncio.gather(*(send_code(client, login_code, "any") for _ in range(50)))
    assert sorted(response.status_code for response in responses) == [200] + [422] * 49


async def test_parallel_recovery_codes_are_used_once(
    client: TestClient, limited_user: dict[str, Any], totp_clock: TOTPClock, app: FastAPI
) -> None:
    recovery_codes = await enable_totp(client, limited_user, totp_clock)
    logins = [(await log_in(client, limited_user), code) for code in recovery_codes[:5] * 2]
    responses = await asyncio.gather(*(send_code(client, login_code, code) for login_code, code in logins))
    assert sorted(response.status_code for response in responses) == [200] * 5 + [422] * 5
    assert (await get_user(app, limited_user["id"])).recovery_codes == recovery_codes[5:]


async def test_used_codes_are_updated_on_the_loaded_user(
    client: TestClient, limited_user: dict[str, Any], totp_clock: TOTPClock, app: FastAPI
) -> None:
    recovery_codes = await enable_totp(client, limited_user, totp_clock)
    async with app.state.dishka_container(scope=Scope.SESSION) as container:
        repository = await container.get(UserRepository)
        user = await repository.get_one(id=limited_user["id"])
        step = user.last_totp_step + 1
        assert await repository.use_recovery_code(user, recovery_codes[0])
        assert await repository.use_totp_step(user, step)
        assert (user.recovery_codes, user.last_totp_step) == (recovery_codes[1:], step)


async def test_fido2_login(client: TestClient, limited_user: dict[str, Any], app: FastAPI) -> None:
    key = SecurityKey()
    await update_user(app, limited_user["id"], fido2_devices=[key.device])
    body = {"token": await log_in(client, limited_user), "auth_host": AUTH_HOST}
    assert (await client.post("/token/2fa/fido2/complete", json=body)).json()["detail"] == "Invalid state"
    await client.post("/token/2fa/fido2/begin", json=body)
    resp = await client.post("/token/2fa/fido2/complete", json=body)
    assert resp.status_code == 422
    assert resp.json()["detail"] != "Invalid state"
    for _ in range(TFA_PENDING_MAX_ATTEMPTS - 2):
        await client.post("/token/2fa/fido2/complete", json=body)
    assert (await client.post("/token/2fa/fido2/begin", json=body)).json()["detail"] == "Invalid token"
    body["token"] = await log_in(client, limited_user)
    signed = key.sign((await client.post("/token/2fa/fido2/begin", json=body)).json())
    assert (await client.post("/token/2fa/fido2/complete", json={**body, **signed})).status_code == 200
    body["token"] = await log_in(client, limited_user)
    assert (await client.post("/token/2fa/fido2/complete", json={**body, **signed})).json()["detail"] == "Invalid state"


async def test_totp_setup_is_hidden_once_enabled(
    client: TestClient, user: dict[str, Any], token: str, totp_clock: TOTPClock
) -> None:
    await enable_totp(client, user, totp_clock)
    resp = await client.get("/users/2fa/totp/setup", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 422


async def test_totp_cannot_be_enabled_twice(
    client: TestClient, user: dict[str, Any], token: str, totp_clock: TOTPClock
) -> None:
    await enable_totp(client, user, totp_clock)
    resp = await client.post(
        "/users/2fa/totp/verify",
        json={"code": totp_clock.next_code(user["totp_key"]), "password": static_data.USER_PWD},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 422


async def test_adding_a_second_factor_requires_password(
    client: TestClient, user: dict[str, Any], token: str, totp_clock: TOTPClock
) -> None:
    headers = {"Authorization": f"Bearer {token}"}
    code = totp_clock.code(await get_totp_key(client, token))
    resp = await client.post("/users/2fa/totp/verify", json={"code": code, "password": "wrong"}, headers=headers)
    assert resp.status_code == 422
    for password, status in (("wrong", 422), (static_data.USER_PWD, 200)):
        body = {"auth_host": AUTH_HOST, "password": password}
        assert (await client.post("/users/2fa/fido2/register/begin", json=body, headers=headers)).status_code == status


async def test_second_factor_needs_a_verified_email(
    app: FastAPI, client: TestClient, limited_user: dict[str, Any], sent_emails: AsyncMock
) -> None:
    token = (await create_token(client, limited_user, permissions=["full_control"]))["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    body = {"auth_host": AUTH_HOST, "password": static_data.USER_PWD}
    for status in (403, 200):
        assert (await client.get("/users/2fa/totp/setup", headers=headers)).status_code == status
        assert (await client.post("/users/2fa/fido2/register/begin", json=body, headers=headers)).status_code == status
        await update_user(app, limited_user["id"], is_verified=True)


async def test_user_is_emailed_about_security_changes(
    app: FastAPI, client: TestClient, limited_user: dict[str, Any], totp_clock: TOTPClock, sent_emails: AsyncMock
) -> None:
    await update_user(app, limited_user["id"], is_verified=True)
    token = (await create_token(client, limited_user, permissions=["full_control"]))["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    body = {"auth_host": AUTH_HOST, "password": static_data.USER_PWD}
    options = (await client.post("/users/2fa/fido2/register/begin", json=body, headers=headers)).json()
    key = {"name": "key", "auth_host": AUTH_HOST, **SecurityKey().register(options)}
    assert (await client.post("/users/2fa/fido2/register/complete", json=key, headers=headers)).status_code == 200
    assert len((await client.get("/users/me", headers=headers)).json()["fido2_devices"]) == 1
    code = totp_clock.code(await get_totp_key(client, token))
    body = {"code": code, "password": static_data.USER_PWD}
    assert (await client.post("/users/2fa/totp/verify", json=body, headers=headers)).status_code == 200
    body = {"old_password": static_data.USER_PWD, "password": NEW_PASSWORD}
    assert (await client.post("/users/password", json=body, headers=headers)).status_code == 200
    assert subjects(sent_emails) == ["Security key added", "Two-factor authentication turned on", "Your password was changed"]


async def test_totp_disable_requires_password(
    app: FastAPI, client: TestClient, user: dict[str, Any], token: str, totp_clock: TOTPClock, sent_emails: AsyncMock
) -> None:
    await update_user(app, user["id"], is_verified=True)
    headers = {"Authorization": f"Bearer {token}"}
    body = {"password": static_data.USER_PWD}
    assert (await client.post("/users/2fa/disable", json=body, headers=headers)).status_code == 422
    await enable_totp(client, user, totp_clock)
    assert (await client.post("/users/2fa/disable", json={"password": "wrong"}, headers=headers)).status_code == 422
    assert (await client.post("/users/2fa/disable", json=body, headers=headers)).status_code == 200
    assert subjects(sent_emails) == ["Two-factor authentication turned on", "Two-factor authentication turned off"]
    await enable_totp(client, user, totp_clock)


async def test_fido2_device_delete_requires_password(
    client: TestClient, user: dict[str, Any], token: str, app: FastAPI, sent_emails: AsyncMock
) -> None:
    headers = {"Authorization": f"Bearer {token}"}
    await update_user(app, user["id"], fido2_devices=[SecurityKey().device])
    for password, status in (("wrong", 422), (static_data.USER_PWD, 200)):
        resp = await client.request("DELETE", "/users/2fa/fido2/device", json={"password": password}, headers=headers)
        assert resp.status_code == status
    assert (await client.get("/users/me", headers=headers)).json()["fido2_devices"] == []
    assert subjects(sent_emails) == ["Security key removed"]


async def test_reset_without_second_factor(
    client: TestClient, limited_user: dict[str, Any], email_codes: list[str], sent_emails: AsyncMock
) -> None:
    token = (await create_token(client, limited_user))["access_token"]
    assert (await client.post("/users/reset_password", json={"email": "missing@bitcart.test"})).json() is True
    assert email_codes == []
    code = await request_reset(client, limited_user, email_codes)
    assert (await finalize_reset(client, "missing")).status_code == 422
    responses = await asyncio.gather(*(finalize_reset(client, code) for _ in range(5)))
    assert sorted(response.status_code for response in responses) == [200] + [422] * 4
    assert (await client.get("/users/me", headers={"Authorization": f"Bearer {token}"})).status_code == 401
    assert not await has_password(client, limited_user, static_data.USER_PWD)
    assert await has_password(client, limited_user, NEW_PASSWORD)
    assert subjects(sent_emails) == ["Password reset", "Your password was changed"]
    assert sent_emails.call_args.args[1] == limited_user["email"]


async def test_superuser_reset_with_totp(
    app: FastAPI, client: TestClient, user: dict[str, Any], totp_clock: TOTPClock, email_codes: list[str]
) -> None:
    await update_user(app, user["id"], is_verified=True)
    await enable_totp(client, user, totp_clock)
    code = await request_reset(client, user, email_codes)
    resp = await finalize_reset(client, code)
    assert (resp.status_code, resp.json()["detail"]["tfa_types"]) == (403, ["totp"])
    begin = {"code": code, "auth_host": AUTH_HOST}
    assert (await client.post("/users/reset_password/fido2/begin", json=begin)).status_code == 422
    assert (await finalize_reset(client, code, totp_code=WRONG_CODE)).status_code == 422
    assert (await finalize_reset(client, code, totp_code=totp_clock.next_code(user["totp_key"]))).status_code == 200
    assert await has_password(client, user, NEW_PASSWORD)


async def test_reset_with_fido2(client: TestClient, user: dict[str, Any], app: FastAPI, email_codes: list[str]) -> None:
    key = SecurityKey()
    await update_user(app, user["id"], fido2_devices=[key.device])
    code = await request_reset(client, user, email_codes)
    resp = await finalize_reset(client, code)
    assert (resp.status_code, resp.json()["detail"]["tfa_types"]) == (403, ["fido2"])
    login_options = (
        await client.post("/token/2fa/fido2/begin", json={"token": await log_in(client, user), "auth_host": AUTH_HOST})
    ).json()
    fido2 = {"auth_host": AUTH_HOST, "credential": key.sign(login_options)}
    assert (await finalize_reset(client, code, fido2=fido2)).status_code == 422
    options = (await client.post("/users/reset_password/fido2/begin", json={"code": code, "auth_host": AUTH_HOST})).json()
    fido2 = {"auth_host": AUTH_HOST, "credential": key.sign(options)}
    assert (await finalize_reset(client, code, fido2=fido2)).status_code == 200
    assert await has_password(client, user, NEW_PASSWORD)


async def test_reset_code_dies_on_the_fifth_wrong_code(
    app: FastAPI, client: TestClient, limited_user: dict[str, Any], totp_clock: TOTPClock, email_codes: list[str]
) -> None:
    await update_user(app, limited_user["id"], is_verified=True)
    await enable_totp(client, limited_user, totp_clock)
    code = await request_reset(client, limited_user, email_codes)
    for _ in range(TFA_PENDING_MAX_ATTEMPTS):
        await finalize_reset(client, code, totp_code=WRONG_CODE)
    totp_code = totp_clock.next_code(limited_user["totp_key"])
    assert (await finalize_reset(client, code, totp_code=totp_code)).json()["detail"] == "Invalid code"


async def test_superuser_without_second_factor_cannot_reset_by_email(
    app: FastAPI, client: TestClient, user: dict[str, Any], email_codes: list[str], sent_emails: AsyncMock
) -> None:
    email = "o'brien`id`@bitcart.test"
    await update_user(app, user["id"], email=email)
    assert (await client.post("/users/reset_password", json={"email": email})).json() is True
    assert email_codes == []
    assert sent_emails.call_args.args[1] == email
    command = next(line for line in sent_emails.call_args.args[3].splitlines() if line.startswith("./admin.sh"))
    assert shlex.split(command) == ["./admin.sh", "reset-password", email]


async def test_superuser_reset_requests_are_limited_like_others(
    client: TestClient, user: dict[str, Any], limited_user: dict[str, Any], email_codes: list[str]
) -> None:
    for account in (user, limited_user):
        statuses = [
            (await client.post("/users/reset_password", json={"email": account["email"]})).status_code
            for _ in range(RESET_REQUEST_MAX_ATTEMPTS + 1)
        ]
        assert statuses == [200] * RESET_REQUEST_MAX_ATTEMPTS + [429]


async def test_reset_code_stops_working_when_the_user_becomes_superuser(
    client: TestClient, limited_user: dict[str, Any], app: FastAPI, email_codes: list[str]
) -> None:
    code = await request_reset(client, limited_user, email_codes)
    await update_user(app, limited_user["id"], is_superuser=True)
    assert (await finalize_reset(client, code)).status_code == 422


async def test_reset_code_checks_are_limited_per_ip(app: FastAPI, client: TestClient) -> None:
    async def check(attempt: int) -> int:
        if attempt % 2:
            begin = {"code": "missing", "auth_host": AUTH_HOST}
            return (await client.post("/users/reset_password/fido2/begin", json=begin)).status_code
        return (await finalize_reset(client, "missing")).status_code

    statuses = [await check(attempt) for attempt in range(RESET_FINALIZE_MAX_ATTEMPTS + 2)]
    assert statuses == [422] * RESET_FINALIZE_MAX_ATTEMPTS + [429, 429]
    async with make_client(app) as other_client:
        assert (await finalize_reset(other_client, "missing")).status_code == 422


async def test_security_alerts_use_the_global_templates(
    client: TestClient, token: str, limited_user: dict[str, Any], email_codes: list[str], sent_emails: AsyncMock
) -> None:
    headers = {"Authorization": f"Bearer {token}"}
    body = {"name": "alert", "text": "custom {{ email }}: {{ change }}"}
    template = (await client.post("/templates", json=body, headers=headers)).json()
    await client.post("/manage/policies", json={"global_templates": {"security_change": template["id"]}}, headers=headers)
    assert (await finalize_reset(client, await request_reset(client, limited_user, email_codes))).status_code == 200
    email = limited_user["email"]
    expected = (email, "Your password was changed", f"custom {email}: The password of your account was changed.")
    assert sent_emails.call_args.args[1:4] == expected


async def test_disabled_users_get_no_codes_and_cannot_use_them(
    client: TestClient, limited_user: dict[str, Any], app: FastAPI, email_codes: list[str], sent_emails: AsyncMock
) -> None:
    reset_code = await request_reset(client, limited_user, email_codes)
    await client.post("/users/verify", json={"email": limited_user["email"]})
    verify_code = email_codes[-1]
    await update_user(app, limited_user["id"], is_enabled=False)
    sent_emails.reset_mock()
    await client.post("/users/reset_password", json={"email": limited_user["email"]})
    await client.post("/users/verify", json={"email": limited_user["email"]})
    assert sent_emails.call_count == 0
    assert (await finalize_reset(client, reset_code)).status_code == 422
    assert (await client.post("/users/verify/finalize", json={"code": verify_code})).status_code == 422


async def test_email_failure_after_a_reset_is_hidden(
    client: TestClient, limited_user: dict[str, Any], email_codes: list[str], sent_emails: AsyncMock
) -> None:
    code = await request_reset(client, limited_user, email_codes)
    sent_emails.side_effect = RuntimeError("SMTP is down")
    assert (await finalize_reset(client, code)).status_code == 200
    assert await has_password(client, limited_user, NEW_PASSWORD)


async def test_only_one_verification_code_works(
    client: TestClient, limited_user: dict[str, Any], email_codes: list[str]
) -> None:
    for _ in range(2):
        await client.post("/users/verify", json={"email": limited_user["email"]})
    statuses = [
        (await client.post("/users/verify/finalize?add_token=true", json={"code": code})).status_code for code in email_codes
    ]
    assert statuses == [200, 422]


async def test_passwords_need_at_least_8_characters(
    client: TestClient, token: str, limited_user: dict[str, Any], email_codes: list[str]
) -> None:
    short = " 1234567 "
    admin_headers = {"Authorization": f"Bearer {token}"}
    user_token = (await create_token(client, limited_user, permissions=["full_control"]))["access_token"]
    user_headers = {"Authorization": f"Bearer {user_token}"}
    new_user = {"email": "short-password@example.com", "password": short}
    assert (await client.post("/users", json=new_user, headers=admin_headers)).status_code == 422
    resp = await client.patch(f"/users/{limited_user['id']}", json={"password": short}, headers=admin_headers)
    assert resp.status_code == 422
    body = {"old_password": static_data.USER_PWD, "password": short}
    assert (await client.post("/users/password", json=body, headers=user_headers)).status_code == 422
    reset_code = await request_reset(client, limited_user, email_codes)
    assert (await finalize_reset(client, reset_code, password=short)).status_code == 422
    assert await has_password(client, limited_user, static_data.USER_PWD)
    body = {"old_password": static_data.USER_PWD, "password": "12345678"}
    assert (await client.post("/users/password", json=body, headers=user_headers)).status_code == 200
    assert await has_password(client, limited_user, "12345678")
