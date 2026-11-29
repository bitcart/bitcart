import typer

from api.cli.commands import plugins, users

app = typer.Typer(no_args_is_help=True)
app.command("reset-password")(users.reset_password)
app.command("update-plugins")(plugins.update_plugins)
