import asyncio
import sys

import typer

from api.cli.container import app_container
from api.services.crud.users import UserService

app = typer.Typer()


@app.command("reset-password", help="Set a new password and log the user out everywhere.")
def reset_password(email: str) -> None:
    password = (typer.prompt("New password", hide_input=True) if sys.stdin.isatty() else sys.stdin.readline()).strip()
    if not password:
        raise typer.BadParameter("Password must not be empty")
    asyncio.run(change_password(email, password))
    typer.echo(f"Password of {email} changed, all its tokens were deleted")


async def change_password(email: str, password: str) -> None:
    async with app_container() as container:
        user_service = await container.get(UserService)
        user = await user_service.get_or_none(None, email=email)
        if not user:
            raise typer.BadParameter(f"User {email} not found")
        await user_service.change_password(user, password)
