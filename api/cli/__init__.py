import typer

from api.cli.commands import plugins, users

app = typer.Typer(no_args_is_help=True)
app.add_typer(users.app)
app.add_typer(plugins.app)
