import json
from collections.abc import Callable
from typing import Any, cast

import pyotp
from dishka import AsyncContainer
from fastapi import HTTPException, Request
from fido2.server import Fido2Server
from fido2.webauthn import (
    AttestedCredentialData,
    PublicKeyCredentialRpEntity,
    PublicKeyCredentialUserEntity,
    UserVerificationRequirement,
)
from sqlalchemy import Row, distinct, func, select

from api import constants, models, utils
from api.db import AsyncSession
from api.exceptions import EmailSendError
from api.logging import get_exception_message, get_logger
from api.redis import Redis
from api.schemas.auth import LoginFIDOData, ResetPasswordFIDO2Begin, ResetPasswordFinalize
from api.schemas.policies import Policy
from api.schemas.tasks import SendVerificationEmailMessage
from api.schemas.tokens import CreateDBToken
from api.schemas.users import DisplayUser, DisplayUserWithToken, TOTPSetup
from api.services.crud import CRUDService, ModelDictT
from api.services.crud.repositories import UserRepository
from api.services.crud.templates import TemplateService
from api.services.crud.tokens import TokenService
from api.services.email import EmailService
from api.services.plugin_registry import PluginRegistry
from api.services.security_alerts import SecurityAlertService
from api.services.settings import SettingService
from api.services.two_factor import TwoFactorService
from api.settings import Settings
from api.types import PasswordHasherProtocol, TasksBroker

logger = get_logger(__name__)

RESET_REDIS_KEY = "reset_password"
VERIFY_REDIS_KEY = "verify_email"


class UserService(CRUDService[models.User]):
    repository_type = UserRepository

    def __init__(
        self,
        session: AsyncSession,
        container: AsyncContainer,
        redis_pool: Redis,
        broker: TasksBroker,
        settings: Settings,
        setting_service: SettingService,
        token_service: TokenService,
        password_hasher: PasswordHasherProtocol,
        template_service: TemplateService,
        email_service: EmailService,
        plugin_registry: PluginRegistry,
        two_factor: TwoFactorService,
        security_alerts: SecurityAlertService,
    ) -> None:
        super().__init__(session, container)
        self.redis_pool = redis_pool
        self.broker = broker
        self.settings = settings
        self.setting_service = setting_service
        self.token_service = token_service
        self.password_hasher = password_hasher
        self.template_service = template_service
        self.email_service = email_service
        self.plugin_registry = plugin_registry
        self.two_factor = two_factor
        self.security_alerts = security_alerts

    async def prepare_create(self, data: dict[str, Any], user: models.User | None = None) -> dict[str, Any]:
        data = await super().prepare_create(data)
        data["totp_key"] = pyotp.random_base32()
        return data

    async def prepare_data(self, data: dict[str, Any]) -> dict[str, Any]:
        data = await super().prepare_data(data)
        if "password" in data:
            data["hashed_password"] = self.password_hasher.get_password_hash(data["password"])
            del data["password"]
        return data

    async def create(
        self, data: "ModelDictT[models.User]", auth_user: models.User | None = None, *, call_hooks: bool = True
    ) -> models.User:
        await self.check_can_create(auth_user)
        data = self._check_data(data, update=False)
        data.pop("captcha_code", None)
        if not (auth_user and auth_user.is_superuser):
            data["is_superuser"] = auth_user is None and await self.repository.count() == 0
        is_first_user = auth_user is None and data["is_superuser"]
        if auth_user is None and not is_first_user:
            await self.email_service.ensure_deliverable(data["email"])
        user = await super().create(data, auth_user, call_hooks=call_hooks)
        if is_first_user:
            await self.plugin_registry.run_hook("first_user", user)
            await self.setting_service.set_setting(Policy(disable_registration=True))
        return user

    async def check_can_create(self, auth_user: models.User | None) -> None:
        if auth_user is not None and not auth_user.is_superuser:
            raise HTTPException(403, "Only server admins can create users")
        if auth_user is None and (await self.setting_service.get_setting(Policy)).disable_registration:
            raise HTTPException(422, "Registration disabled")

    async def create_with_token(
        self, data: "ModelDictT[models.User]", auth_user: models.User | None = None
    ) -> DisplayUserWithToken:
        user = await self.create(data, auth_user)
        await self.session.commit()
        await self.broker.publish("send_verification_email", SendVerificationEmailMessage(user_id=user.id))
        policies = await self.setting_service.get_setting(Policy)
        data = DisplayUser.model_validate(user).model_dump()
        token = None
        if not policies.require_verified_email:
            token = await self.token_service.create(CreateDBToken(permissions=["full_control"], user_id=user.id))
            data["token"] = token.id
        await self.plugin_registry.run_hook("user_created", user, token)
        return DisplayUserWithToken.model_validate(data)

    async def get_stats(self, user: models.User) -> dict[str, int]:
        queries = []
        output_formats = []
        for index, label in enumerate(constants.CRUD_MODELS):
            model_key = label.rstrip("s ").capitalize()
            orm_model = getattr(models, model_key)
            query = select(func.count(distinct(orm_model.id)))
            if orm_model != models.User:
                query = query.where(orm_model.user_id == user.id)
            queries.append(query.label(label))
            output_formats.append((label, index))
        result = cast(Row[Any], (await self.session.execute(select(*queries))).first())
        response = {key: result[ind] for key, ind in output_formats}
        response.pop("users", None)
        return response

    def prepare_next_url(self, path: str) -> str:
        base = self.settings.admin_url.rstrip("/")
        tail = path.lstrip("/")
        return f"{base}/{tail}"

    async def check_rate_limit(self, rate_key: str, max_attempts: int, error_message: str) -> None:
        await utils.redis.check_rate_limit(self.redis_pool, rate_key, max_attempts, constants.RESET_RATE_WINDOW, error_message)

    async def check_request_rate_limit(self, redis_key: str, user: models.User) -> None:
        await self.check_rate_limit(
            f"{redis_key}:request:rate:user:{user.id}",
            constants.RESET_REQUEST_MAX_ATTEMPTS,
            "Too many requests. Please try again later.",
        )

    async def generic_email_code_flow(
        self,
        redis_key: str,
        template_name: str,
        email_title: str,
        hook_name: str,
        user: models.User,
        next_url: str,
        expire_time: int = constants.SHORT_EXPIRATION,
        token_generator: Callable[[], str] = utils.authorization.generate_reset_token,
    ) -> None:
        await self.check_request_rate_limit(redis_key, user)
        policy = await self.setting_service.get_setting(Policy)
        if not self.email_service.is_enabled(policy.email_settings):  # pragma: no cover
            return
        token = token_generator()
        token_hash = utils.authorization.hash_reset_token(token)
        reset_url = utils.routing.get_redirect_url(next_url, code=token)
        message = await self.template_service.render(template_name, email=user.email, link=reset_url, code=token)
        await self.redis_pool.set(f"{redis_key}:{token_hash}", user.id, ex=expire_time)
        await self.email_service.for_server(policy).send(user.email, email_title, message.text, html=message.is_html)
        await self.plugin_registry.run_hook(f"{hook_name}_requested", user, token)

    @staticmethod
    def requires_admin_reset(user: models.User) -> bool:
        return user.is_superuser and not user.has_second_factor

    @staticmethod
    def can_get_token_by_email(user: models.User) -> bool:
        return not user.is_superuser and not user.has_second_factor

    async def reset_user_password(self, user: models.User) -> None:
        if not user.is_enabled:
            return
        if self.requires_admin_reset(user):
            await self.check_request_rate_limit(RESET_REDIS_KEY, user)
            await self.security_alerts.superuser_reset_requested(user)
            return
        try:
            await self.generic_email_code_flow(
                RESET_REDIS_KEY,
                "forgotpassword",
                "Password reset",
                "password_reset",
                user,
                self.prepare_next_url("/forgotpassword"),
            )
        except EmailSendError as e:
            logger.warning(f"User {user.id}: failed to email the password reset link: {get_exception_message(e)}")

    async def send_verification_email(self, user: models.User, expire_time: int = constants.VERIFY_EMAIL_EXPIRATION) -> None:
        if not user.is_enabled:
            return
        await self.generic_email_code_flow(
            VERIFY_REDIS_KEY,
            "verifyemail",
            "Verify email",
            "verify_email",
            user,
            self.prepare_next_url("/login/email"),
            expire_time=expire_time,
            token_generator=utils.authorization.generate_verify_code,
        )

    async def change_password(self, user: models.User, password: str, logout_all: bool = True) -> None:
        await self.update({"password": password}, user.id)
        if logout_all:
            await self.token_service.logout_all(user)
        await self.plugin_registry.run_hook("password_changed", user)
        await self.session.commit()
        await self.security_alerts.password_changed(user)

    async def get_pending_reset(self, code: str) -> tuple[str, models.User]:
        pending_key = f"{RESET_REDIS_KEY}:{utils.authorization.hash_reset_token(code)}"
        user_id = await self.redis_pool.get(pending_key)
        user = await self.get_or_none(user_id) if user_id is not None else None
        if user and self.requires_admin_reset(user):
            logger.warning(f"Refused to reset the password of superuser {user.id} by email")
            user = None
        if not user or not user.is_enabled:
            raise HTTPException(422, "Invalid code")
        return pending_key, user

    async def check_reset_rate_limit(self, client_ip: str) -> None:
        await self.check_rate_limit(
            f"{RESET_REDIS_KEY}:rate:{client_ip}",
            constants.RESET_FINALIZE_MAX_ATTEMPTS,
            "Too many reset attempts. Please try again later.",
        )

    async def begin_password_reset_fido2(self, data: ResetPasswordFIDO2Begin, client_ip: str = "unknown") -> dict[str, Any]:
        await self.check_reset_rate_limit(client_ip)
        _, user = await self.get_pending_reset(data.code)
        return await self.two_factor.begin_fido2(user, constants.FIDO2_RESET_KEY, data.auth_host)

    async def verify_reset_second_factor(self, user: models.User, pending_key: str, data: ResetPasswordFinalize) -> None:
        if not user.has_second_factor:
            return
        if not data.totp_code and not data.fido2:
            raise HTTPException(
                403,
                {"message": "Two-factor authentication is required", "tfa_types": self.two_factor.get_types(user)},
            )
        async with self.two_factor.limit_attempts(pending_key):
            if data.fido2:
                await self.two_factor.complete_fido2(
                    user, constants.FIDO2_RESET_KEY, data.fido2.auth_host, data.fido2.credential
                )
            else:
                await self.two_factor.verify_code(user, data.totp_code)

    async def finalize_password_reset(self, code: str, data: ResetPasswordFinalize, client_ip: str = "unknown") -> bool:
        await self.check_reset_rate_limit(client_ip)
        pending_key, user = await self.get_pending_reset(code)
        await self.verify_reset_second_factor(user, pending_key, data)
        await self.two_factor.consume(pending_key)
        await self.change_password(user, data.password, data.logout_all)
        return True

    async def finalize_email_verification(
        self, code: str, add_token: bool = False, client_ip: str = "unknown", password: str = ""
    ) -> dict[str, Any]:
        await self.check_rate_limit(
            f"{VERIFY_REDIS_KEY}:rate:{client_ip}",
            constants.RESET_FINALIZE_MAX_ATTEMPTS,
            "Too many attempts. Please try again later.",
        )
        token_hash = utils.authorization.hash_reset_token(code)
        user_id = await self.redis_pool.getdel(f"{VERIFY_REDIS_KEY}:{token_hash}")
        if user_id is None:
            raise HTTPException(422, "Invalid code")
        user = await self.get_or_none(user_id)
        if not user or not user.is_enabled:
            raise HTTPException(422, "Invalid code")
        if user.is_verified:
            raise HTTPException(422, "User is already verified")
        user.is_verified = True
        response: dict[str, Any] = {"success": True, "token": None}
        if (
            add_token
            and self.can_get_token_by_email(user)
            and self.password_hasher.verify_password(password, user.hashed_password)
        ):
            token = await self.token_service.create(CreateDBToken(permissions=["full_control"], user_id=user.id))
            response["token"] = token.id
        return response

    async def require_verified_email(self, user: models.User) -> None:
        if user.is_verified:
            return
        policy = await self.setting_service.get_setting(Policy)
        if self.email_service.is_enabled(policy.email_settings):
            raise HTTPException(403, "Verify your email before setting up two-factor authentication")

    async def get_totp_setup(self, user: models.User) -> TOTPSetup:
        await self.require_verified_email(user)
        if user.tfa_enabled:
            raise HTTPException(422, "Two-factor authentication is already enabled")
        return TOTPSetup(key=user.totp_key, url=user.totp_url)

    async def verify_totp(self, user: models.User, code: str) -> list[str]:
        if user.tfa_enabled:
            raise HTTPException(422, "Two-factor authentication is already enabled")
        if not await self.two_factor.use_totp(user, code):
            raise HTTPException(422, "Invalid code")
        recovery_codes = [utils.authorization.generate_tfa_recovery_code() for _ in range(10)]
        user.update(tfa_enabled=True, recovery_codes=recovery_codes)
        await self.session.commit()
        await self.security_alerts.tfa_enabled(user)
        return recovery_codes

    async def disable_totp(self, user: models.User) -> bool:
        if not user.tfa_enabled:
            raise HTTPException(422, "Two-factor authentication is not enabled")
        user.update(tfa_enabled=False, totp_key=pyotp.random_base32(), last_totp_step=None, recovery_codes=[])
        await self.session.commit()
        await self.security_alerts.tfa_disabled(user)
        return True

    async def register_fido2_begin(self, user: models.User, auth_data: LoginFIDOData) -> dict[str, Any]:
        await self.require_verified_email(user)
        existing_credentials = [AttestedCredentialData(bytes.fromhex(x["device_data"])) for x in user.fido2_devices]
        options, state = Fido2Server(PublicKeyCredentialRpEntity(name="Bitcart", id=auth_data.auth_host)).register_begin(
            PublicKeyCredentialUserEntity(
                id=user.id.encode(),
                name=user.email,
                display_name=user.email,
            ),
            existing_credentials,
            user_verification=UserVerificationRequirement.PREFERRED,
        )
        await self.redis_pool.set(
            f"{constants.FIDO2_REGISTER_KEY}:{user.id}", json.dumps(state), ex=constants.SHORT_EXPIRATION
        )
        return dict(options)

    async def fido2_complete_registration(self, user: models.User, request: Request) -> bool:
        data = await request.json()
        if "name" not in data or "auth_host" not in data:
            raise HTTPException(422, "Missing name")
        auth_host = data["auth_host"]
        state = await self.redis_pool.getdel(f"{constants.FIDO2_REGISTER_KEY}:{user.id}")
        state = json.loads(state) if state else None
        try:
            auth_data = Fido2Server(PublicKeyCredentialRpEntity(name="Bitcart", id=auth_host)).register_complete(state, data)
        except Exception as e:
            raise HTTPException(422, str(e)) from None
        user.fido2_devices.append(
            {
                "name": data["name"],
                "id": utils.common.unique_id(),
                "device_data": cast(AttestedCredentialData, auth_data.credential_data).hex(),
            }
        )
        await self.session.commit()
        await self.security_alerts.security_key_added(user)
        return True

    async def fido2_delete_device(self, user: models.User, device_id: str) -> bool:
        for device in user.fido2_devices:
            if device["id"] == device_id:
                user.fido2_devices.remove(device)
                await self.session.commit()
                await self.security_alerts.security_key_removed(user)
                break
        return True
