import contextlib
import itertools
import logging
from collections.abc import Generator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from io import StringIO
from typing import Any, cast

import apprise
from dishka import AsyncContainer, Scope
from outbound_guard import OutboundDenied
from sqlalchemy.orm import selectinload

from api import constants, models, utils
from api.exceptions import EmailNotConfiguredError, EmailSendError, NotificationSendError
from api.ext.notifiers import (
    ASSET,
    EMAIL_PROVIDER,
    FIXED_PARAMS,
    all_notifers,
    get_destination_error,
    get_notifier,
    get_params,
    get_safe_data,
)
from api.logging import get_exception_message, get_logger
from api.schemas.tasks import RetryNotificationMessage, SendNotificationMessage
from api.services.crud.repositories import StoreRepository
from api.services.crud.stores import StoreService
from api.services.email import EmailService
from api.types import TasksBroker

logger = get_logger(__name__)

RETRY_DELAYS = tuple(b - a for a, b in itertools.pairwise((0, *constants.NOTIFICATION_RETRY_OFFSETS)))
MAX_ATTEMPTS = len(RETRY_DELAYS) + 1


# needed because we need to capture logs without sending them to logserver
@contextlib.contextmanager
def apprise_log_capture() -> Generator[StringIO]:
    apprise_logger = logging.getLogger("apprise")
    old_disabled = apprise_logger.disabled
    old_propagate = apprise_logger.propagate
    old_level = apprise_logger.level
    apprise_logger.disabled = False
    apprise_logger.propagate = False
    apprise_logger.setLevel(logging.DEBUG)
    try:
        with apprise.LogCapture(level=logging.DEBUG) as output:
            yield output
    finally:
        apprise_logger.disabled = old_disabled
        apprise_logger.propagate = old_propagate
        apprise_logger.setLevel(old_level)


@dataclass
class NotifyResult:
    sent: int = 0
    failed: int = 0
    errors: list[Exception] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.sent > 0 and self.failed == 0

    @property
    def has_providers(self) -> bool:
        return (self.sent + self.failed) > 0


class NotificationManager:
    def __init__(self, container: AsyncContainer, email_service: EmailService, broker: TasksBroker) -> None:
        self.container = container
        self.email_service = email_service
        self.broker = broker
        self.load_notification_providers()

    def load_notification_providers(self) -> None:
        self.notifiers = {}
        for notifier in all_notifers():
            self.notifiers[str(notifier["service_name"])] = {
                "properties": get_params(notifier),
                "required": get_params(notifier, need_required=True),
                "setup_url": notifier["setup_url"],
            }
        self.notifiers[EMAIL_PROVIDER] = {"properties": [], "required": [], "setup_url": ""}

    # Apply common type conversions which aren't user errors
    @staticmethod
    def validate_data(provider: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:  # pragma: no cover
        for json_part in ("args", "tokens"):
            for k, v in provider["details"][json_part].items():
                if "type" in v and k in data:
                    field_type = v["type"]
                    with contextlib.suppress(Exception):
                        if field_type == "int":
                            data[k] = int(data[k])
                        elif field_type == "float":
                            data[k] = float(data[k])
                        elif field_type == "bool":
                            data[k] = utils.common.str_to_bool(data[k])
        data["schema"] = provider["details"]["tokens"]["schema"]["values"][0]
        return data

    async def queue(self, store_id: str, text: str) -> None:
        now = utils.time.now()
        await self.broker.schedule_by_time(
            "send_notification", now, SendNotificationMessage(store_id=store_id, text=text, created_at=now)
        )

    async def send_queued(self, params: SendNotificationMessage) -> None:
        if not self.is_expired(params.store_id, params.created_at):
            await self.notify(params.store_id, params.text, created_at=params.created_at)

    async def notify(self, store_id: str, text: str, *, created_at: datetime | None = None) -> NotifyResult:
        result = NotifyResult()
        store = await self.load_store(store_id)
        if store is None:
            return result
        created_at = created_at or utils.time.now()
        for notification in store.notifications:
            try:
                await self.send(store, notification, text)
            except NotificationSendError as e:
                result.failed += 1
                result.errors.append(e)
                await self.handle_failure(store.id, notification, text, created_at, 1, e)
            else:
                result.sent += 1
        return result

    async def retry(self, params: RetryNotificationMessage) -> None:
        if self.is_expired(params.store_id, params.created_at):
            return
        store = await self.load_store(params.store_id)
        notification = next((n for n in store.notifications if n.id == params.notification_id), None) if store else None
        if store is None or notification is None:
            logger.info(
                f"Dropping notification retry for store {params.store_id}: "
                f"the store or its notification provider {params.notification_id} no longer exists"
            )
            return
        try:
            await self.send(store, notification, params.text)
        except NotificationSendError as e:
            await self.handle_failure(store.id, notification, params.text, params.created_at, params.attempt, e)
        else:
            logger.info(
                f"Sent notification via {notification.provider} for store {store.id} "
                f"on attempt {params.attempt}/{MAX_ATTEMPTS}"
            )

    async def load_store(self, store_id: str) -> models.Store | None:
        async with self.container(scope=Scope.REQUEST) as container:
            store_service = await container.get(StoreService)
            return await store_service.get_or_none(
                store_id, load=[*StoreRepository.LOAD_OPTIONS, selectinload(models.Store.user)]
            )

    @staticmethod
    def is_expired(store_id: str, created_at: datetime) -> bool:
        if utils.time.now() - created_at <= timedelta(seconds=constants.NOTIFICATION_MAX_AGE):
            return False
        logger.warning(
            f"Dropping notification for store {store_id} created at {created_at.isoformat(timespec='seconds')}: "
            f"older than {constants.NOTIFICATION_MAX_AGE // 60} minutes"
        )
        return True

    async def handle_failure(
        self,
        store_id: str,
        notification: models.Notification,
        text: str,
        created_at: datetime,
        attempt: int,
        error: NotificationSendError,
    ) -> None:
        failure = f"Failed to send notification via {notification.provider} for store {store_id}"
        if not error.retryable:
            logger.error(f"{failure}:\n{error}")
            return
        if attempt >= MAX_ATTEMPTS:
            logger.error(f"{failure} after {MAX_ATTEMPTS} attempts:\n{error}")
            return
        delay = RETRY_DELAYS[attempt - 1]
        logger.warning(f"{failure} (attempt {attempt}/{MAX_ATTEMPTS}), retrying in {delay}s:\n{error}")
        retry = RetryNotificationMessage(
            store_id=store_id, notification_id=notification.id, text=text, created_at=created_at, attempt=attempt + 1
        )
        try:
            await self.broker.schedule_by_time("retry_notification", utils.time.now() + timedelta(seconds=delay), retry)
        except Exception as e:
            logger.error(f"{failure}: could not schedule a retry: {get_exception_message(e)}")

    async def send(self, store: models.Store, notification: models.Notification, text: str) -> None:
        if notification.provider == EMAIL_PROVIDER:
            await self.email_owner(store, text)
            return
        provider_schema = get_notifier(notification.provider)
        if provider_schema is None:
            raise NotificationSendError(f"Unknown notification provider: {notification.provider}", retryable=False)
        if destination_error := get_destination_error(provider_schema, notification.data):
            raise NotificationSendError(destination_error, retryable=False)
        data = self.validate_data(provider_schema, get_safe_data(provider_schema, notification.data))
        data |= FIXED_PARAMS.get(data["schema"], {})
        try:
            provider = apprise.Apprise.instantiate(data, asset=ASSET, suppress_exceptions=False)
        except Exception as e:
            raise NotificationSendError(f"Failed to instantiate provider: {e}", retryable=False) from e
        appr = apprise.Apprise()
        appr.add(cast(apprise.NotifyBase, provider))
        with apprise_log_capture() as output:
            if not await appr.async_notify(text):
                raise NotificationSendError(output.getvalue().strip(), retryable=True)

    async def email_owner(self, store: models.Store, text: str) -> None:
        if store.user is None:
            raise NotificationSendError("Store has no owner to email", retryable=False)
        mailer = self.email_service.for_store(store, store.user.allowed_internal_hosts)
        try:
            await mailer.send(store.user.email, f"Notification from {store.name}", text)
        except EmailNotConfiguredError as e:
            raise NotificationSendError(str(e), retryable=False) from e
        except EmailSendError as e:
            raise NotificationSendError(str(e), retryable=not isinstance(e.__cause__, OutboundDenied)) from e
