"""Read-only simulation of Pendle's claim-only RouterV4 entry point for a single chain."""

import re
from datetime import datetime
from decimal import Decimal, DecimalException

import httpx

from . import yt_funding as funding

# https://github.com/pendle-finance/pendle-core-v2-public/tree/main/deployments
ROUTER = "0x888888888889758F76e7103c6CbF23ABbF58F946"
MISC_FACET = "0x" + "1266261289d815650a6bcdb308766be36efa8149".zfill(64)
WRAPPED_ETH = {
    1: "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2",
    42161: "0x82af49447d8a07e3bd95bd0d56f35241523fbab1",
}
READ_ERRORS = (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError, AttributeError, DecimalException)
QUANTITY = re.compile(r"0x(?:0|[1-9a-fA-F][0-9a-fA-F]*)")


def _quantity(value):
    if not isinstance(value, str) or not QUANTITY.fullmatch(value):
        raise ValueError("Invalid RPC quantity.")
    return int(value, 16)


def _fee_usd(client, chain, block, block_time, gas):
    url = funding.CHAINS[chain][1]
    history, = funding._rpc(client, url, [("eth_feeHistory", ["0x1", block, [50]])])
    if _quantity(history["oldestBlock"]) != int(block, 16):
        return None
    price_wei = _quantity(history["baseFeePerGas"][0]) + _quantity(history["reward"][0][0])
    wrapped = WRAPPED_ETH[chain]
    response = client.get(f"{funding.PENDLE}/v1/{chain}/assets/{wrapped}")
    response.raise_for_status()
    asset = response.json(parse_float=Decimal)
    if funding._asset_id(asset) != (chain, wrapped):
        return None
    price, _ = funding._price(asset, block_time)
    return price * (gas * price_wei) / 10**18 if price is not None and price_wei > 0 else None


def simulate_yt_batch(
    client: httpx.Client, chain_id: int, block_number: str, wallet: str, yt_addresses: list[str],
    *, block_time: datetime | None = None,
) -> dict:
    """Given verified open YTs on one chain, simulate claiming all accrued SY and ERC20 rewards.

    No value, signer or transaction submission. The void batch result cannot report the amounts.
    Optional USD fee uses the pinned block's base fee and median tip plus the observed WETH price.
    """
    result = {"status": "unverified", "chain_id": chain_id, "position_count": len(yt_addresses),
              "estimated_gas": None, "fee_usd": None}
    try:
        url = funding.CHAINS[chain_id][1]
        _quantity(block_number)
        wallet = funding._address(wallet)
        tokens = [funding._address(t) for t in yt_addresses]
        if len(tokens) != len(set(tokens)):
            return result
        if not tokens:
            result["status"] = "no_open_positions"
            return result

        # selectorToFacet(bytes4). A void call against an absent contract could also return 0x.
        facet, = funding._rpc(client, url, [
            funding._call(ROUTER, "0xae7473ac" + "f7e375e8".ljust(64, "0"), block_number),
        ])
        if facet != MISC_FACET:
            return result

        # redeemDueInterestAndRewards(address,address[],address[],address[]) with empty SY and LP arrays.
        # Four head words, then empty SY, YT array (length + tokens), and empty LP.
        words = [int(wallet, 16), 4 * 32, 5 * 32, (6 + len(tokens)) * 32, 0, len(tokens)]
        words.extend(int(t, 16) for t in tokens)
        words.append(0)
        calldata = "0xf7e375e8" + "".join(f"{word:064x}" for word in words)
        params = [{"from": wallet, "to": ROUTER, "data": calldata}, block_number]
        response = client.post(url, json=[{"jsonrpc": "2.0", "id": 0, "method": "eth_call", "params": params}])
        response.raise_for_status()
        row, = response.json()
        if not isinstance(row, dict) or row.get("jsonrpc") != "2.0" or row.get("id") != 0:
            return result
        if "error" in row:
            error = row["error"]
            if isinstance(error, dict) and (
                error.get("code") == 3 or "execution reverted" in str(error.get("message", "")).lower()
            ):
                result["status"] = "reverted"
            return result
        if row.get("result") != "0x":
            return result
        result["status"] = "simulated"
        raw, = funding._rpc(client, url, [("eth_estimateGas", params)])
        gas = _quantity(raw)
        if gas > 0:
            result["estimated_gas"] = gas
            if block_time is not None and block_time.tzinfo is not None:
                result["fee_usd"] = _fee_usd(client, chain_id, block_number, block_time, gas)
    except READ_ERRORS:
        pass  # Keep the last verified result; raw provider messages can contain the private wallet.
    return result
