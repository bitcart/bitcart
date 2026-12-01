import os

from api.cli import app

app(prog_name=os.environ.get("BITCART_CLI_NAME"))
