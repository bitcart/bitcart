import asyncio

import typer

from api.cli.container import app_container
from api.services.plugin_manager import PluginManager


def update_plugins() -> None:
    """Update plugins to the newest versions compatible with this Bitcart version."""
    results = asyncio.run(run_update())
    if not results:
        typer.echo("Plugins are up to date")
    for name, result in results.items():
        typer.echo(f"{name}: {result}")


async def run_update() -> dict[str, str]:
    async with app_container() as container:
        return await (await container.get(PluginManager)).update_plugins()
