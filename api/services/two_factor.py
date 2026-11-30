import contextlib
import json
from collections.abc import AsyncGenerator
from typing import Any

import pyotp
from fastapi import HTTPException
from fido2.server import Fido2Server
from fido2.webauthn import AttestedCredentialData, PublicKeyCredentialRpEntity, UserVerificationRequirement
from pyotp.utils import strings_equal

from api import constants, models, utils
from api.redis import Redis
from api.services.crud.repositories import UserRepository
from api.services.security_alerts import SecurityAlertService

USER_ATTEMPTS_KEY = "tfa_attempts:user"
PENDING_ATTEMPTS_KEY = "tfa_attempts:pending"


class TwoFactorService:
    def __init__(self, user_repository: UserRepository, redis_pool: Redis, security_alerts: SecurityAlertService) -> None:
        self.user_repository = user_repository
        self.redis_pool = redis_pool
        self.security_alerts = security_alerts

    @staticmethod
    def get_types(user: models.User) -> list[str]:
        types = []
        if user.fido2_devices:
            types.append("fido2")
        if user.tfa_enabled:
            types.append("totp")
        return types

    @contextlib.asynccontextmanager
    async def limit_attempts(self, pending_key: str) -> AsyncGenerator[None]:
        attempts = await utils.redis.count_attempt(
            self.redis_pool, f"{PENDING_ATTEMPTS_KEY}:{pending_key}", constants.TFA_PENDING_ATTEMPTS_WINDOW
        )
        if attempts > constants.TFA_PENDING_MAX_ATTEMPTS:
            raise HTTPException(422, "Invalid token")
        try:
            yield
        except HTTPException:
            if attempts == constants.TFA_PENDING_MAX_ATTEMPTS:
                await self.redis_pool.delete(pending_key)
            raise

    async def consume(self, pending_key: str) -> None:
        if not await self.redis_pool.delete(pending_key):
            raise HTTPException(422, "Invalid token")

    async def verify_code(self, user: models.User, code: str) -> None:
        if not user.tfa_enabled:
            raise HTTPException(422, "Invalid code")
        attempts_key = f"{USER_ATTEMPTS_KEY}:{user.id}"
        attempts = await utils.redis.count_attempt(self.redis_pool, attempts_key, constants.TFA_USER_ATTEMPTS_WINDOW)
        if attempts > constants.TFA_USER_MAX_ATTEMPTS:
            raise HTTPException(429, "Too many attempts. Please try again later.")
        if not await self.use_totp(user, code) and not await self.use_recovery_code(user, code):
            if attempts >= constants.TFA_ALERT_MIN_ATTEMPTS:
                await self.security_alerts.wrong_tfa_code(user)
            raise HTTPException(422, "Invalid code")
        await self.redis_pool.delete(attempts_key)

    async def use_totp(self, user: models.User, code: str) -> bool:
        if not code.isascii():
            return False
        code = code.replace(" ", "")
        totp = pyotp.TOTP(user.totp_key)
        current_step = totp.timecode(utils.time.now())
        drift = constants.TFA_TOTP_DRIFT_STEPS
        for step in range(current_step - drift, current_step + drift + 1):
            if not strings_equal(code, totp.generate_otp(step)):
                continue
            if await self.user_repository.use_totp_step(user, step):
                return True
        return False

    async def use_recovery_code(self, user: models.User, code: str) -> bool:
        if not code.isascii() or not code.isprintable():
            return False
        return await self.user_repository.use_recovery_code(user, code)

    async def begin_fido2(self, user: models.User, state_key: str, auth_host: str) -> dict[str, Any]:
        if not user.fido2_devices:
            raise HTTPException(422, "No security keys are registered")
        options, state = self._get_fido2_server(auth_host).authenticate_begin(
            self._get_fido2_credentials(user), user_verification=UserVerificationRequirement.DISCOURAGED
        )
        await self.redis_pool.set(f"{state_key}:{user.id}", json.dumps(state), ex=constants.SHORT_EXPIRATION)
        return dict(options)

    async def complete_fido2(self, user: models.User, state_key: str, auth_host: str, data: dict[str, Any]) -> None:
        state = await self.redis_pool.getdel(f"{state_key}:{user.id}")
        if state is None:
            raise HTTPException(422, "Invalid state")
        try:
            self._get_fido2_server(auth_host).authenticate_complete(json.loads(state), self._get_fido2_credentials(user), data)
        except Exception as e:
            raise HTTPException(422, str(e)) from None

    @staticmethod
    def _get_fido2_server(auth_host: str) -> Fido2Server:
        return Fido2Server(PublicKeyCredentialRpEntity(name="Bitcart", id=auth_host))

    @staticmethod
    def _get_fido2_credentials(user: models.User) -> list[AttestedCredentialData]:
        return [AttestedCredentialData(bytes.fromhex(device["device_data"])) for device in user.fido2_devices]
