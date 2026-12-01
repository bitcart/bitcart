import contextlib
from collections.abc import AsyncGenerator

from dishka import AsyncContainer, Scope

from api.ioc import build_container
from api.plugins import PluginObjects
from api.settings import Settings


@contextlib.asynccontextmanager
async def app_container() -> AsyncGenerator[AsyncContainer]:
    container = build_container(Settings(IS_WORKER=True), include_plugins=False, context_overrides={PluginObjects: {}})
    try:
        async with container(scope=Scope.REQUEST) as request_container:
            yield request_container
    finally:
        await container.close()
