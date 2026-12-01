from typing import Any

from sqlalchemy import ColumnElement, func, or_, select, update
from sqlalchemy.orm import joinedload

from api import models
from api.services.crud.repository import CRUDRepository


class UserRepository(CRUDRepository[models.User]):
    model_type = models.User

    LOAD_OPTIONS = [joinedload(models.User.tokens)]

    async def get_enabled_superusers(self) -> list[models.User]:
        return await self.get_many(is_superuser=True, is_enabled=True, load=[])

    async def get_first_superuser(self) -> models.User | None:
        return (
            await self.session.execute(
                select(models.User).where(models.User.is_superuser.is_(True)).order_by(models.User.created.asc()).limit(1)
            )
        ).scalar()

    async def use_totp_step(self, user: models.User, step: int) -> bool:
        is_new_step = or_(models.User.last_totp_step.is_(None), models.User.last_totp_step < step)
        return await self._update_if(user, is_new_step, last_totp_step=step)

    async def use_recovery_code(self, user: models.User, code: str) -> bool:
        return await self._update_if(
            user,
            models.User.recovery_codes.contains([code]),
            recovery_codes=func.array_remove(models.User.recovery_codes, code),
        )

    async def _update_if(self, user: models.User, condition: ColumnElement[bool], **values: Any) -> bool:
        statement = (
            update(models.User)
            .where(models.User.id == user.id, condition)
            .values(**values)
            .returning(models.User.id)
            .execution_options(synchronize_session=False)
        )
        if (await self.session.execute(statement)).scalar_one_or_none() is None:
            return False
        await self.session.refresh(user, attribute_names=list(values))
        return True

    async def get_allowed_internal_hosts(self, user_id: str | None) -> list[str]:
        if user_id is None:
            return []
        query = select(models.User.allowed_internal_hosts).where(models.User.id == user_id)
        return await self.session.scalar(query) or []
