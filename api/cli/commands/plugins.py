import asyncio

import typer

from api.cli.container import app_container
from api.services.plugin_manager import PluginManager

app = typer.Typer()


@app.command("update-plugins", help="Update plugins to the newest versions compatible with this Bitcart version.")
def update_plugins() -> None:
    results = asyncio.run(run_update())
    if not results:
        typer.echo("Plugins are up to date")
    for name, result in results.items():
        typer.echo(f"{name}: {result}")


async def run_update() -> dict[str, str]:
    async with app_container() as container:
        return await (await container.get(PluginManager)).update_plugins()
