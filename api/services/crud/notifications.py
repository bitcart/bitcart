from typing import Any

from dishka import AsyncContainer
from fastapi import HTTPException

from api import models
from api.db import AsyncSession
from api.ext.notifiers import get_destination_error, get_notifier
from api.services.crud import CRUDService
from api.services.crud.repositories import NotificationRepository
from api.services.notification_manager import NotificationManager
from api.settings import Settings


class NotificationService(CRUDService[models.Notification]):
    repository_type = NotificationRepository

    def __init__(
        self,
        session: AsyncSession,
        container: AsyncContainer,
        settings: Settings,
        notification_manager: NotificationManager,
    ) -> None:
        super().__init__(session, container)
        self.settings = settings
        self.notification_manager = notification_manager

    async def prepare_create(self, data: dict[str, Any], user: models.User | None = None) -> dict[str, Any]:
        data = await super().prepare_create(data, user)
        self.check_destination(data["provider"], data.get("data", {}))
        return data

    async def prepare_update(self, data: dict[str, Any], model: models.Notification) -> dict[str, Any]:
        data = await super().prepare_update(data, model)
        if "provider" in data and "data" not in data and model.provider != data["provider"]:
            data["data"] = {}
        self.check_destination(data.get("provider", model.provider), data.get("data", model.data))
        return data

    @staticmethod
    def check_destination(provider: str, provider_data: dict[str, Any]) -> None:
        schema = get_notifier(provider)
        if schema is not None and (error := get_destination_error(schema, provider_data)):
            raise HTTPException(422, error)

    async def load_one(self, item: models.Notification) -> None:
        await super().load_one(item)
        item.error = False
        schema = get_notifier(item.provider)
        item.error = item.provider not in self.notification_manager.notifiers or (
            schema is not None and get_destination_error(schema, item.data) is not None
        )
