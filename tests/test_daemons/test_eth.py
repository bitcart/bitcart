import importlib
import os
import sys
import warnings
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import AsyncMock

import pytest

pytestmark = pytest.mark.anyio

DAEMONS_DIR = str(Path(__file__).resolve().parents[2] / "daemons")


def import_eth_daemon() -> ModuleType:
    # daemons/ is a flat directory of modules, and importing base.py sets the process umask
    previous_umask = os.umask(0o077)
    sys.path.insert(0, DAEMONS_DIR)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            warnings.simplefilter("ignore", PendingDeprecationWarning)
            return importlib.import_module("eth")
    finally:
        sys.path.remove(DAEMONS_DIR)
        os.umask(previous_umask)


eth = import_eth_daemon()

HEIGHT = 1000
BLOCK = 990
CONFIRMATIONS = HEIGHT - BLOCK + 1  # 11
TX_HASH = "0x" + "ab" * 32
TX_BLOCK_HASH = "0x" + "11" * 32
RECEIPT_BLOCK_HASH = "0x" + "cd" * 32
SENDER = "0x" + "22" * 20
PENDING_FIELDS: dict[str, Any] = {"blockHash": None, "blockNumber": None, "transactionIndex": None}


def make_tx(block_fields: dict[str, Any]) -> Any:
    return eth.AttributeDict({"hash": eth.HexBytes(TX_HASH), "from": SENDER, "value": 10**18, **block_fields})


def mined_fields() -> dict[str, Any]:
    return {"blockHash": eth.HexBytes(TX_BLOCK_HASH), "blockNumber": BLOCK, "transactionIndex": 7}


def make_receipt(block_number: int | None) -> Any:
    mined = block_number is not None
    return eth.AttributeDict(
        {
            "transactionHash": eth.HexBytes(TX_HASH),
            "blockNumber": block_number,
            "blockHash": eth.HexBytes(RECEIPT_BLOCK_HASH) if mined else None,
            "transactionIndex": 3 if mined else None,
            "status": 1,
            "gasUsed": 21000,
        }
    )


def make_daemon(tx: Any, receipt: Any = None, receipt_error: BaseException | None = None) -> Any:
    daemon = eth.ETHDaemon.__new__(eth.ETHDaemon)
    daemon.coin = eth.ETHFeatures(None)
    daemon.coin.get_transaction = AsyncMock(return_value=tx)
    daemon.coin.get_tx_receipt = AsyncMock(return_value=receipt, side_effect=receipt_error)
    daemon.coin.get_block_number = AsyncMock(return_value=HEIGHT)
    return daemon


async def call_gettransaction(daemon: Any) -> dict[str, Any]:
    token = eth.daemon_ctx.set(daemon)
    try:
        return await daemon.gettransaction(TX_HASH)
    finally:
        eth.daemon_ctx.reset(token)


async def test_mined_tx_uses_cached_block_without_receipt() -> None:
    daemon = make_daemon(make_tx(mined_fields()))
    data = await call_gettransaction(daemon)
    assert data == {
        "hash": TX_HASH,
        "from": SENDER,
        "value": 10**18,
        "blockHash": TX_BLOCK_HASH,
        "blockNumber": BLOCK,
        "transactionIndex": 7,
        "confirmations": CONFIRMATIONS,
    }
    daemon.coin.get_tx_receipt.assert_not_awaited()


async def test_block_zero_is_not_rechecked() -> None:
    daemon = make_daemon(make_tx({**mined_fields(), "blockNumber": 0}))
    await call_gettransaction(daemon)
    daemon.coin.get_tx_receipt.assert_not_awaited()


@pytest.mark.parametrize("pending_fields", [PENDING_FIELDS, {}], ids=["null", "absent"])
async def test_stuck_pending_tx_takes_block_from_receipt(pending_fields: dict[str, Any]) -> None:
    daemon = make_daemon(make_tx(pending_fields), receipt=make_receipt(BLOCK))
    data = await call_gettransaction(daemon)
    assert data["blockNumber"] == BLOCK
    assert data["blockHash"] == RECEIPT_BLOCK_HASH
    assert data["transactionIndex"] == 3
    assert data["confirmations"] == CONFIRMATIONS
    assert data["hash"] == TX_HASH
    assert "status" not in data
    assert "gasUsed" not in data
    daemon.coin.get_tx_receipt.assert_awaited_once_with(TX_HASH)


async def test_pending_tx_without_receipt_has_no_confirmations() -> None:
    error = eth.TransactionNotFound(f"Transaction with hash: {TX_HASH!r} not found.")
    daemon = make_daemon(make_tx(PENDING_FIELDS), receipt_error=error)
    data = await call_gettransaction(daemon)
    assert data["confirmations"] == 0
    assert data["blockNumber"] is None
    daemon.coin.get_tx_receipt.assert_awaited_once_with(TX_HASH)


async def test_receipt_while_node_indexes_has_no_confirmations() -> None:
    error = eth.TransactionIndexingInProgress("transaction indexing is in progress")
    daemon = make_daemon(make_tx(PENDING_FIELDS), receipt_error=error)
    data = await call_gettransaction(daemon)
    assert data["confirmations"] == 0
    assert data["blockNumber"] is None
    daemon.coin.get_tx_receipt.assert_awaited_once_with(TX_HASH)


async def test_receipt_without_block_has_no_confirmations() -> None:
    daemon = make_daemon(make_tx(PENDING_FIELDS), receipt=make_receipt(None))
    data = await call_gettransaction(daemon)
    assert data["confirmations"] == 0
    assert data["blockNumber"] is None
    daemon.coin.get_tx_receipt.assert_awaited_once_with(TX_HASH)


async def test_receipt_errors_other_than_not_found_propagate() -> None:
    daemon = make_daemon(make_tx(PENDING_FIELDS), receipt_error=eth.Web3Exception("rpc failed"))
    with pytest.raises(eth.Web3Exception, match="rpc failed"):
        await call_gettransaction(daemon)
