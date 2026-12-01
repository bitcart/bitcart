import shlex
from typing import Any

from api import constants, models
from api.logging import get_exception_message, get_logger
from api.redis import Redis
from api.schemas.policies import Policy
from api.services.crud.templates import TemplateService
from api.services.email import EmailService
from api.services.settings import SettingService

logger = get_logger(__name__)

TFA_ALERT_KEY = "tfa_alert"


def get_admin_reset_command(email: str) -> str:
    return shlex.join(["./admin.sh", "reset-password", email])


class SecurityAlertService:
    def __init__(
        self,
        redis_pool: Redis,
        email_service: EmailService,
        setting_service: SettingService,
        template_service: TemplateService,
    ) -> None:
        self.redis_pool = redis_pool
        self.email_service = email_service
        self.setting_service = setting_service
        self.template_service = template_service

    async def password_changed(self, user: models.User) -> None:
        await self._security_change(user, "Your password was changed", "The password of your account was changed.")

    async def superuser_reset_requested(self, user: models.User) -> None:
        command = get_admin_reset_command(user.email)
        await self._email(user, "Password reset", "superuser_password_reset", command=command)

    async def wrong_tfa_code(self, user: models.User) -> None:
        if await self.redis_pool.set(f"{TFA_ALERT_KEY}:{user.id}", 1, nx=True, ex=constants.TFA_ALERT_WINDOW):
            await self._email(user, "Wrong two-factor code", "wrong_tfa_code")

    async def tfa_enabled(self, user: models.User) -> None:
        await self._security_change(
            user, "Two-factor authentication turned on", "Two-factor authentication was turned on for your account."
        )

    async def tfa_disabled(self, user: models.User) -> None:
        await self._security_change(
            user, "Two-factor authentication turned off", "Two-factor authentication was turned off for your account."
        )

    async def security_key_added(self, user: models.User) -> None:
        await self._security_change(user, "Security key added", "A security key was added to your account.")

    async def security_key_removed(self, user: models.User) -> None:
        await self._security_change(user, "Security key removed", "A security key was removed from your account.")

    async def _security_change(self, user: models.User, subject: str, change: str) -> None:
        await self._email(user, subject, "security_change", change=change)

    async def _email(self, user: models.User, subject: str, template_name: str, **context: Any) -> None:
        policy = await self.setting_service.get_setting(Policy)
        if not self.email_service.is_enabled(policy.email_settings):
            return
        try:
            message = await self.template_service.render(template_name, email=user.email, **context)
            await self.email_service.for_server(policy).send(user.email, subject, message.text, html=message.is_html)
        except Exception as e:
            logger.warning(f"User {user.id}: failed to email a security alert: {get_exception_message(e)}")
