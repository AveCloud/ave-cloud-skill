import asyncio
import base64
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

from solders.address_lookup_table_account import AddressLookupTableAccount  # noqa: E402
from solders.hash import Hash  # noqa: E402
from solders.instruction import AccountMeta, Instruction  # noqa: E402
from solders.message import MessageV0  # noqa: E402
from solders.pubkey import Pubkey  # noqa: E402

from ave.trade import guard  # noqa: E402
from ave.trade.guard import GuardError  # noqa: E402

NATIVE = "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
ROUTER = "0xE971D5fcDcb48c88e9fF3A89130E8bc7199888f9"
TOKEN = "0x0e09fabb73bd3ade0a17ecc321fd13a19e81ce82"

WALLET, OTHER, PROGRAM, POOL, TABLE, LOOKED_UP = (str(Pubkey.new_unique()) for _ in range(6))
MINT, STRAY_MINT = "MintOut", "MintStray"
ATA, IN_ATA, STRAY_ATA = "ata-out", "ata-in", "ata-stray"
RENT = 2_039_280


def evm_tx(to=ROUTER.lower(), value="0"):
    return {"to": to, "data": "0x", "value": value}


def test_evm_token_input_to_quoted_spender_passes():
    guard.check_evm_swap(evm_tx(), ROUTER, TOKEN, "1000")


def test_evm_native_input_may_send_up_to_the_input():
    guard.check_evm_swap(evm_tx(value="1000"), ROUTER, NATIVE, "1000")


@pytest.mark.parametrize("tx, spender, in_token", [
    (evm_tx(to="0x" + "11" * 20), ROUTER, TOKEN),
    (evm_tx(), "", TOKEN),
    (evm_tx(value="1"), ROUTER, TOKEN),
    (evm_tx(value="1001"), ROUTER, NATIVE),
])
def test_evm_refusals(tx, spender, in_token):
    with pytest.raises(GuardError):
        guard.check_evm_swap(tx, spender, in_token, "1000")


def message(payer=WALLET, extra_signer=None, tables=()):
    metas = [AccountMeta(Pubkey.from_string(POOL), False, True)]
    if extra_signer:
        metas.append(AccountMeta(Pubkey.from_string(extra_signer), True, False))
    if tables:
        metas.append(AccountMeta(Pubkey.from_string(LOOKED_UP), False, True))
    ix = Instruction(Pubkey.from_string(PROGRAM), b"", metas)
    return MessageV0.try_compile(Pubkey.from_string(payer), [ix], list(tables), Hash.default())


def test_solana_message_from_this_wallet_passes():
    msg = message()
    assert guard.decode_solana_message(base64.b64encode(b"\x80" + bytes(msg)).decode()) == msg
    guard.check_solana_message(msg, WALLET)


def test_solana_refuses_another_fee_payer():
    with pytest.raises(GuardError):
        guard.check_solana_message(message(payer=OTHER), WALLET)


def test_solana_refuses_a_second_signer():
    with pytest.raises(GuardError):
        guard.check_solana_message(message(extra_signer=OTHER), WALLET)


def system(lamports):
    return {"lamports": lamports, "owner": guard.SYSTEM_PROGRAM, "data": ["", "base64"]}


def token(mint, amount, owner=WALLET, delegate=None, lamports=RENT):
    info = {"mint": mint, "owner": owner, "tokenAmount": {"amount": str(amount)}}
    if delegate:
        info["delegate"] = delegate
    return {"lamports": lamports, "owner": "Tokenkeg", "data": {"program": "spl-token", "parsed": {"type": "account", "info": info}}}


def buy(post_wallet=989_000_000 - RENT, post_ata=None, **more):
    pre = {WALLET: system(1_000_000_000), ATA: None, STRAY_ATA: token(STRAY_MINT, 50)}
    post = {WALLET: system(post_wallet), ATA: post_ata or token(MINT, 500), STRAY_ATA: token(STRAY_MINT, 50)}
    post.update(more)
    return pre, post


def check_buy(pre, post, min_return="450"):
    guard.check_solana_changes(pre, post, WALLET, "sol", MINT, "10000000", "1000000", min_return)


def test_solana_buy_that_creates_the_token_account_passes():
    check_buy(*buy())


def test_solana_sell_passes():
    pre = {WALLET: system(1_000_000_000), IN_ATA: token(MINT, 900)}
    post = {WALLET: system(1_008_000_000), IN_ATA: token(MINT, 400)}
    guard.check_solana_changes(pre, post, WALLET, MINT, "sol", "500", "1000000", "8500000")


@pytest.mark.parametrize("pre_post", [
    buy(post_wallet=900_000_000),
    buy(post_ata=token(MINT, 449)),
    buy(post_ata=token(MINT, 500, owner=OTHER)),
    buy(post_ata=token(MINT, 500, delegate=OTHER)),
    buy(**{STRAY_ATA: token(STRAY_MINT, 49)}),
    buy(**{STRAY_ATA: token(STRAY_MINT, 50, owner=OTHER)}),
    buy(**{STRAY_ATA: token(STRAY_MINT, 50, delegate=OTHER)}),
    buy(**{WALLET: {"lamports": 989_000_000, "owner": PROGRAM, "data": ["", "base64"]}}),
])
def test_solana_buy_refusals(pre_post):
    with pytest.raises(GuardError):
        check_buy(*pre_post)


@pytest.mark.parametrize("min_return", ["0", "", None])
def test_solana_refuses_without_a_minimum_return(min_return):
    with pytest.raises(GuardError):
        check_buy(*buy(), min_return=min_return)


@pytest.mark.parametrize("post", [
    {WALLET: system(1_008_000_000), IN_ATA: token(MINT, 399)},
    {WALLET: system(1_000_000_000), IN_ATA: token(MINT, 400)},
])
def test_solana_sell_refusals(post):
    pre = {WALLET: system(1_000_000_000), IN_ATA: token(MINT, 900)}
    with pytest.raises(GuardError):
        guard.check_solana_changes(pre, post, WALLET, MINT, "sol", "500", "1000000", "8500000")


def fake_rpc(sim_err=None, table_ok=True):
    calls = []

    async def rpc_call(url, method, params):
        calls.append((method, params))
        if method == "getAccountInfo":
            info = {"addresses": [OTHER, LOOKED_UP]} if table_ok else None
            return {"value": {"data": {"parsed": {"info": info}}}}
        if method == "getMultipleAccounts":
            return {"value": [system(5) for _ in params[0]]}
        return {"value": {"err": sim_err, "accounts": [system(7) for _ in params[1]["accounts"]["addresses"]]}}

    return rpc_call, calls


def with_table():
    table = AddressLookupTableAccount(Pubkey.from_string(TABLE), [Pubkey.from_string(OTHER), Pubkey.from_string(LOOKED_UP)])
    return message(tables=[table])


def test_simulation_watches_static_and_looked_up_writable_accounts(monkeypatch):
    rpc_call, calls = fake_rpc()
    monkeypatch.setattr(guard, "rpc_call", rpc_call)
    pre, post = asyncio.run(guard.simulate_solana(with_table(), "http://rpc"))
    assert list(pre) == [WALLET, POOL, LOOKED_UP]
    assert pre[WALLET]["lamports"] == 5 and post[WALLET]["lamports"] == 7
    assert calls[-1][1][1]["sigVerify"] is False


def test_simulation_error_refuses(monkeypatch):
    monkeypatch.setattr(guard, "rpc_call", fake_rpc(sim_err={"InstructionError": [2, {"Custom": 17}]})[0])
    with pytest.raises(GuardError):
        asyncio.run(guard.simulate_solana(message(), "http://rpc"))


def test_unreadable_lookup_table_refuses(monkeypatch):
    monkeypatch.setattr(guard, "rpc_call", fake_rpc(table_ok=False)[0])
    with pytest.raises(GuardError):
        asyncio.run(guard.simulate_solana(with_table(), "http://rpc"))


def test_account_reads_are_batched(monkeypatch):
    rpc_call, calls = fake_rpc()
    monkeypatch.setattr(guard, "rpc_call", rpc_call)
    monkeypatch.setattr(guard, "ACCOUNTS_PER_CALL", 2)
    pre, _ = asyncio.run(guard.simulate_solana(with_table(), "http://rpc"))
    reads = [params[0] for method, params in calls if method == "getMultipleAccounts"]
    assert reads == [[WALLET, POOL], [LOOKED_UP]] and len(pre) == 3
