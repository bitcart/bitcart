import asyncio
import sys

import typer

from api import constants, models
from api.cli.container import app_container
from api.services.crud.users import UserService

app = typer.Typer()


@app.command("reset-password", help="Set a new password and log the user out everywhere.")
def reset_password(email: str) -> None:
    asyncio.run(check_user(email))
    password = (
        typer.prompt("New password", hide_input=True, confirmation_prompt=True) if sys.stdin.isatty() else sys.stdin.readline()
    ).strip()
    if len(password) < constants.PASSWORD_MIN_LENGTH:
        raise typer.BadParameter(f"Password must be at least {constants.PASSWORD_MIN_LENGTH} characters")
    asyncio.run(change_password(email, password))
    typer.echo(f"Password of {email} changed, all its tokens were deleted")


async def check_user(email: str) -> None:
    async with app_container() as container:
        await get_user(await container.get(UserService), email)


async def change_password(email: str, password: str) -> None:
    async with app_container() as container:
        user_service = await container.get(UserService)
        await user_service.change_password(await get_user(user_service, email), password)


async def get_user(user_service: UserService, email: str) -> models.User:
    user = await user_service.get_or_none(None, email=email)
    if not user:
        raise typer.BadParameter(f"User {email} not found")
    return user
