"""Pre-sign checks: refuse a transaction that does more than the request."""

from __future__ import annotations

import base64

from ave.config import NATIVE_COIN
from ave.http import rpc_call

SYSTEM_PROGRAM = "11111111111111111111111111111111"
WSOL_MINT = "So11111111111111111111111111111111111111112"
TOKEN_PROGRAMS = ("spl-token", "spl-token-2022")
SOL_OVERHEAD_LAMPORTS = 3_000_000
ACCOUNTS_PER_CALL = 10


class GuardError(RuntimeError):
    pass


def check_evm_swap(tx_content: dict, spender: str, in_token: str, in_amount: str) -> None:
    to = str(tx_content.get("to", ""))
    if not spender or to.lower() != spender.lower():
        raise GuardError(f"refusing to sign: tx target {to} is not the quoted spender {spender}")
    value = int(tx_content.get("value") or "0")
    cap = int(in_amount) if in_token.lower() == NATIVE_COIN else 0
    if value > cap:
        raise GuardError(f"refusing to sign: tx value {value} exceeds the requested input {cap}")


def decode_solana_message(tx_content_b64: str):
    from solders.message import MessageV0
    return MessageV0.from_bytes(base64.b64decode(tx_content_b64)[1:])


def check_solana_message(msg, wallet: str) -> None:
    if msg.header.num_required_signatures != 1:
        raise GuardError("refusing to sign: transaction needs signatures other than this wallet's")
    if str(msg.account_keys[0]) != wallet:
        raise GuardError("refusing to sign: this wallet is not the fee payer")


def _static_writable(msg) -> list[str]:
    h = msg.header
    keys = [str(k) for k in msg.account_keys]
    signed = keys[: h.num_required_signatures - h.num_readonly_signed_accounts]
    unsigned = keys[h.num_required_signatures: len(keys) - h.num_readonly_unsigned_accounts]
    return signed + unsigned


async def _writable_accounts(msg, rpc_url: str) -> list[str]:
    accounts = _static_writable(msg)
    for lookup in msg.address_table_lookups:
        table = await rpc_call(rpc_url, "getAccountInfo", [str(lookup.account_key), {"encoding": "jsonParsed"}])
        try:
            addresses = table["value"]["data"]["parsed"]["info"]["addresses"]
            accounts += [addresses[i] for i in bytes(lookup.writable_indexes)]
        except (TypeError, KeyError, IndexError):
            raise GuardError(f"refusing to sign: cannot read lookup table {lookup.account_key}")
    return list(dict.fromkeys(accounts))


async def simulate_solana(msg, rpc_url: str) -> tuple[dict, dict]:
    from solders.signature import Signature
    from solders.transaction import VersionedTransaction
    addresses = await _writable_accounts(msg, rpc_url)
    pre: list = []
    for i in range(0, len(addresses), ACCOUNTS_PER_CALL):
        got = await rpc_call(rpc_url, "getMultipleAccounts", [addresses[i:i + ACCOUNTS_PER_CALL], {"encoding": "jsonParsed"}])
        pre += got["value"]
    unsigned = VersionedTransaction.populate(msg, [Signature.default()])
    sim = await rpc_call(rpc_url, "simulateTransaction", [
        base64.b64encode(bytes(unsigned)).decode(),
        {"encoding": "base64", "sigVerify": False, "accounts": {"encoding": "jsonParsed", "addresses": addresses}},
    ])
    result = sim["value"]
    if result.get("err") is not None:
        raise GuardError(f"refusing to sign: simulation failed: {result['err']}")
    return dict(zip(addresses, pre)), dict(zip(addresses, result["accounts"]))


def _token_info(account: dict | None) -> dict | None:
    data = (account or {}).get("data")
    if not isinstance(data, dict) or data.get("program") not in TOKEN_PROGRAMS:
        return None
    parsed = data.get("parsed") or {}
    return parsed.get("info") if parsed.get("type") == "account" else None


def _lamports(account: dict | None) -> int:
    return int((account or {}).get("lamports", 0))


def wallet_changes(pre: dict, post: dict, wallet: str) -> tuple[int, dict[str, int]]:
    """SOL the wallet controls and its token balances, as post minus pre."""
    sol = _lamports(post.get(wallet)) - _lamports(pre.get(wallet))
    tokens: dict[str, int] = {}
    for address in pre:
        before, after = _token_info(pre[address]), _token_info(post[address])
        _check_authority(address, before, after, wallet)
        delta = 0
        mint = None
        for info, sign, account in ((before, -1, pre[address]), (after, 1, post[address])):
            if info and info["owner"] == wallet:
                mint = info["mint"]
                delta += sign * int(info["tokenAmount"]["amount"])
                sol += sign * _lamports(account)
        if mint and mint != WSOL_MINT:
            tokens[mint] = tokens.get(mint, 0) + delta
    return sol, tokens


def _check_authority(address: str, before: dict | None, after: dict | None, wallet: str) -> None:
    if not after:
        return
    was_ours = bool(before) and before["owner"] == wallet
    if was_ours and after["owner"] != wallet:
        raise GuardError(f"refusing to sign: token account {address} would change owner")
    had_delegate = bool(before) and before.get("delegate") is not None
    if after["owner"] == wallet and after.get("delegate") is not None and not had_delegate:
        raise GuardError(f"refusing to sign: token account {address} would gain a delegate")


def check_solana_changes(
    pre: dict, post: dict, wallet: str,
    in_token: str, out_token: str, in_amount: str, fee: str, min_return: str,
) -> None:
    if (post.get(wallet) or {}).get("owner") != SYSTEM_PROGRAM:
        raise GuardError("refusing to sign: the wallet account would change owner")
    sol, tokens = wallet_changes(pre, post, wallet)
    spend, floor = int(in_amount), int(min_return or "0")
    if floor <= 0:
        raise GuardError("refusing to sign: the API gave no minimum return")
    sol_floor = -int(fee) - SOL_OVERHEAD_LAMPORTS
    if _is_sol(in_token):
        sol_floor -= spend
    if _is_sol(out_token):
        sol_floor += floor
    if sol < sol_floor:
        raise GuardError(f"refusing to sign: wallet SOL would change by {sol}, allowed {sol_floor}")
    for mint, delta in tokens.items():
        allowed = -spend if mint == in_token else 0
        if delta < allowed:
            raise GuardError(f"refusing to sign: token {mint} would change by {delta}, allowed {allowed}")
    if not _is_sol(out_token) and tokens.get(out_token, 0) < floor:
        raise GuardError(
            f"refusing to sign: wallet would receive {tokens.get(out_token, 0)} of {out_token}, minimum {floor}"
        )


def _is_sol(token: str) -> bool:
    return token.lower() == "sol" or token == WSOL_MINT


async def guard_solana_swap(
    tx_content_b64: str, wallet: str, rpc_url: str,
    in_token: str, out_token: str, in_amount: str, fee: str, min_return: str,
) -> None:
    msg = decode_solana_message(tx_content_b64)
    check_solana_message(msg, wallet)
    pre, post = await simulate_solana(msg, rpc_url)
    check_solana_changes(pre, post, wallet, in_token, out_token, in_amount, fee, min_return)
