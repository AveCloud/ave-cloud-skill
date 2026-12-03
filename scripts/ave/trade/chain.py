"""Chain wallet commands: quote, create/send/swap for EVM and Solana."""

import argparse
import json
import os

from ave.config import CHAIN_ID, NATIVE_COIN, RPC_ENV, SOLANA_RPC_ENV
from ave.http import rpc_call, trade_post
from ave.output import handle_response, response_ok
from ave.trade.guard import check_evm_swap, guard_solana_swap
from ave.trade.signing import checksum_address, get_evm_account, get_solana_keypair, sign_evm_tx, sign_solana_tx


def _validate_fee_recipient_args(args: argparse.Namespace) -> None:
    has_recipient = bool(getattr(args, "fee_recipient", None))
    has_rate = bool(getattr(args, "fee_recipient_rate", None))
    if has_recipient != has_rate:
        raise ValueError("feeRecipient and feeRecipientRate must be provided together.")


async def _quoted_spender(chain: str, in_token: str, out_token: str, in_amount: str, swap_type: str) -> str:
    resp = await trade_post("/v1/thirdParty/chainWallet/getAmountOut", {
        "chain": chain, "inAmount": in_amount,
        "inTokenAddress": in_token, "outTokenAddress": out_token, "swapType": swap_type,
    })
    resp_json = resp.json()
    if resp.status_code >= 400 or not response_ok(resp_json):
        raise RuntimeError(f"quote failed: {resp.text}")
    return resp_json["data"]["spender"]


async def cmd_quote(args: argparse.Namespace) -> None:
    payload = {
        "chain": args.chain, "inAmount": args.in_amount,
        "inTokenAddress": args.in_token, "outTokenAddress": args.out_token, "swapType": args.swap_type,
    }
    handle_response(await trade_post("/v1/thirdParty/chainWallet/getAmountOut", payload))


async def cmd_auto_slippage(args: argparse.Namespace) -> None:
    payload = {"chain": args.chain, "tokenAddress": args.token, "useMev": args.use_mev}
    handle_response(await trade_post("/v1/thirdParty/chainWallet/getAutoSlippage", payload))


async def cmd_gas_tip(args: argparse.Namespace) -> None:
    from ave.http import trade_get
    handle_response(await trade_get("/v1/thirdParty/chainWallet/getGasTip"))


async def cmd_approve_chain(args: argparse.Namespace) -> None:
    account = get_evm_account()
    rpc_url = args.rpc_url or os.environ.get(RPC_ENV[args.chain])
    if not rpc_url:
        raise EnvironmentError(f"approve-chain requires RPC. Pass --rpc-url or set {RPC_ENV[args.chain]}.")
    amount = int(args.in_amount)
    if amount <= 0:
        raise ValueError("--in-amount must be a positive integer in the token's smallest unit.")
    spender = await _quoted_spender(args.chain, args.token, NATIVE_COIN, args.in_amount, "sell")
    if not spender:
        raise RuntimeError("quote returned no spender to approve.")
    # ERC-20 approve(spender, amount)
    calldata = "0x095ea7b3" + spender[2:].lower().zfill(64) + format(amount, "064x")
    nonce = int(await rpc_call(rpc_url, "eth_getTransactionCount", [account.address, "latest"]), 16)
    gas_price = int(await rpc_call(rpc_url, "eth_gasPrice", []), 16)
    tx_dict = {
        "to": checksum_address(args.token), "data": calldata, "gas": 60000,
        "value": 0, "nonce": nonce, "gasPrice": gas_price, "chainId": CHAIN_ID[args.chain],
    }
    signed_tx = sign_evm_tx(tx_dict, account.key)
    tx_hash = await rpc_call(rpc_url, "eth_sendRawTransaction", [signed_tx])
    print(json.dumps({"status": "approved", "spender": spender, "token": args.token, "amount": str(amount), "chain": args.chain, "txHash": tx_hash}, indent=2))


async def cmd_create_evm_tx(args: argparse.Namespace) -> None:
    _validate_fee_recipient_args(args)
    payload: dict = {
        "chain": args.chain, "creatorAddress": args.creator_address,
        "inAmount": args.in_amount, "inTokenAddress": args.in_token,
        "outTokenAddress": args.out_token, "swapType": args.swap_type, "slippage": args.slippage,
    }
    if args.fee_recipient:
        payload["feeRecipient"] = args.fee_recipient
    if args.fee_recipient_rate:
        payload["feeRecipientRate"] = args.fee_recipient_rate
    if args.auto_slippage:
        payload["autoSlippage"] = True
    handle_response(await trade_post("/v1/thirdParty/chainWallet/createEvmTx", payload))


async def cmd_send_evm_tx(args: argparse.Namespace) -> None:
    payload: dict = {"chain": args.chain, "requestTxId": args.request_tx_id, "signedTx": args.signed_tx}
    if args.use_mev:
        payload["useMev"] = True
    handle_response(await trade_post("/v1/thirdParty/chainWallet/sendSignedEvmTx", payload))


async def cmd_create_solana_tx(args: argparse.Namespace) -> None:
    _validate_fee_recipient_args(args)
    payload: dict = {
        "creatorAddress": args.creator_address, "inAmount": args.in_amount,
        "inTokenAddress": args.in_token, "outTokenAddress": args.out_token,
        "swapType": args.swap_type, "slippage": args.slippage, "fee": args.fee,
    }
    if args.use_mev:
        payload["useMev"] = True
    if args.fee_recipient:
        payload["feeRecipient"] = args.fee_recipient
    if args.fee_recipient_rate:
        payload["feeRecipientRate"] = args.fee_recipient_rate
    if args.auto_slippage:
        payload["autoSlippage"] = True
    handle_response(await trade_post("/v1/thirdParty/chainWallet/createSolanaTx", payload))


async def cmd_send_solana_tx(args: argparse.Namespace) -> None:
    payload: dict = {"requestTxId": args.request_tx_id, "signedTx": args.signed_tx}
    if args.use_mev:
        payload["useMev"] = True
    handle_response(await trade_post("/v1/thirdParty/chainWallet/sendSignedSolanaTx", payload))


async def cmd_swap_evm(args: argparse.Namespace) -> None:
    _validate_fee_recipient_args(args)
    account = get_evm_account()
    rpc_url = args.rpc_url or os.environ.get(RPC_ENV[args.chain])
    if not rpc_url:
        raise EnvironmentError(f"swap-evm requires RPC. Pass --rpc-url or set {RPC_ENV[args.chain]}.")
    create_payload: dict = {
        "chain": args.chain, "creatorAddress": account.address,
        "inAmount": args.in_amount, "inTokenAddress": args.in_token,
        "outTokenAddress": args.out_token, "swapType": args.swap_type, "slippage": args.slippage,
    }
    if args.fee_recipient:
        create_payload["feeRecipient"] = args.fee_recipient
    if args.fee_recipient_rate:
        create_payload["feeRecipientRate"] = args.fee_recipient_rate
    if args.auto_slippage:
        create_payload["autoSlippage"] = True
    resp = await trade_post("/v1/thirdParty/chainWallet/createEvmTx", create_payload)
    resp_json = resp.json()
    if resp.status_code >= 400 or not response_ok(resp_json):
        raise RuntimeError(f"create-evm-tx failed: {resp.text}")
    create_data = resp_json["data"]
    tx_content = create_data["txContent"]
    if args.in_token.lower() == NATIVE_COIN:
        spender = await _quoted_spender(args.chain, args.out_token, NATIVE_COIN, "1000000000000000000", "sell")
    else:
        spender = await _quoted_spender(args.chain, args.in_token, args.out_token, args.in_amount, args.swap_type)
    check_evm_swap(tx_content, spender, args.in_token, args.in_amount)
    tx_data = tx_content["data"]
    if not tx_data.startswith("0x"):
        tx_data = "0x" + tx_data
    nonce = int(await rpc_call(rpc_url, "eth_getTransactionCount", [account.address, "latest"]), 16)
    gas_price = int(await rpc_call(rpc_url, "eth_gasPrice", []), 16)
    gas_limit = int(create_data["gasLimit"])
    if gas_limit == 0:
        est = await rpc_call(rpc_url, "eth_estimateGas", [{
            "from": account.address, "to": tx_content["to"],
            "data": tx_data, "value": hex(int(tx_content.get("value", "0"))),
        }])
        gas_limit = int(int(est, 16) * 1.3)
    tx_dict = {
        "to": tx_content["to"], "data": tx_data, "gas": gas_limit,
        "value": int(tx_content.get("value", "0")), "nonce": nonce,
        "gasPrice": gas_price, "chainId": CHAIN_ID[args.chain],
    }
    signed_tx = sign_evm_tx(tx_dict, account.key)
    send_payload: dict = {"chain": args.chain, "requestTxId": create_data["requestTxId"], "signedTx": signed_tx}
    if args.use_mev:
        send_payload["useMev"] = True
    handle_response(await trade_post("/v1/thirdParty/chainWallet/sendSignedEvmTx", send_payload))


async def cmd_swap_solana(args: argparse.Namespace) -> None:
    _validate_fee_recipient_args(args)
    keypair = get_solana_keypair()
    rpc_url = args.rpc_url or os.environ.get(SOLANA_RPC_ENV)
    if not rpc_url:
        raise EnvironmentError(f"swap-solana requires RPC. Pass --rpc-url or set {SOLANA_RPC_ENV}.")
    create_payload: dict = {
        "creatorAddress": str(keypair.pubkey()), "inAmount": args.in_amount,
        "inTokenAddress": args.in_token, "outTokenAddress": args.out_token,
        "swapType": args.swap_type, "slippage": args.slippage, "fee": args.fee,
    }
    if args.use_mev:
        create_payload["useMev"] = True
    if args.fee_recipient:
        create_payload["feeRecipient"] = args.fee_recipient
    if args.fee_recipient_rate:
        create_payload["feeRecipientRate"] = args.fee_recipient_rate
    if args.auto_slippage:
        create_payload["autoSlippage"] = True
    resp = await trade_post("/v1/thirdParty/chainWallet/createSolanaTx", create_payload)
    resp_json = resp.json()
    if resp.status_code >= 400 or not response_ok(resp_json):
        raise RuntimeError(f"create-solana-tx failed: {resp.text}")
    create_data = resp_json["data"]
    tx_content = create_data.get("txContent") or create_data.get("txContext")
    if not tx_content:
        raise RuntimeError(f"create-solana-tx missing txContent/txContext: {resp.text}")
    await guard_solana_swap(
        tx_content, str(keypair.pubkey()), rpc_url,
        args.in_token, args.out_token, args.in_amount, args.fee, create_data.get("minReturn"),
    )
    signed_tx = sign_solana_tx(tx_content, keypair)
    send_payload: dict = {"requestTxId": create_data["requestTxId"], "signedTx": signed_tx}
    if args.use_mev:
        send_payload["useMev"] = True
    handle_response(await trade_post("/v1/thirdParty/chainWallet/sendSignedSolanaTx", send_payload))
