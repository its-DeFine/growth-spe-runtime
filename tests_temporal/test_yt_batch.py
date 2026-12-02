"""Exercise Pendle's claim-only RouterV4 ABI and RPC response shapes with synthetic values."""

import json
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest

from spe_runtime.v2.yt_batch import simulate_yt_batch

WALLET = "0x" + "1234".zfill(40)
YTS = ["0x" + x.zfill(40) for x in ("a", "b")]
BLOCK = "0xabc123"
TIME = datetime(2025, 4, 7, 14, 0, 30, tzinfo=UTC)
ROUTER = "0x888888888889758f76e7103c6cbf23abbf58f946"
FACET = "0x" + "1266261289d815650a6bcdb308766be36efa8149".zfill(64)
# Independent Foundry cast calldata output for (WALLET, [], YTS, []).
EXPECTED = "0xf7e375e8" + "".join(s.zfill(64) for s in ("1234", "80", "a0", "100", "0", "2", "a", "b", "0"))


class Network:
    def __init__(self, chain, claim):
        self.host = {1: "ethereum-rpc.publicnode.com", 42161: "arbitrum-one-rpc.publicnode.com"}[chain]
        self.claim = claim
        self.facet = FACET
        self.gas = "0x30d40"
        self.methods = []

    def __call__(self, request):
        if request.method == "GET":
            assert str(request.url) == (
                "https://api-v2.pendle.finance/core/v1/1/assets/0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
            )
            addr = request.url.path.rsplit("/", 1)[1]
            return httpx.Response(200, json={"id": "1-" + addr, "chainId": 1, "address": addr,
                                             "price": {"usd": "1750.50"},
                                             "priceUpdatedAt": "2025-04-07T14:00:00.125Z"})
        assert request.url.host == self.host
        rows = []
        for item in json.loads(request.content):
            method, params = item["method"], item["params"]
            self.methods.append(method)
            if method == "eth_feeHistory":
                assert params == ["0x1", BLOCK, [50]]
                body = {"result": {"oldestBlock": BLOCK, "baseFeePerGas": ["0x77359400", "0x7d2b7500"],
                                   "reward": [["0x3b9aca00"]]}}
            else:
                call, block = params
                assert block == BLOCK and call["to"].lower() == ROUTER
                if call["data"].startswith("0xae7473ac"):
                    assert call["data"] == "0xae7473acf7e375e8" + "0" * 56
                    body = {"result": self.facet}
                else:
                    assert call == {"to": call["to"], "from": WALLET, "data": EXPECTED}
                    if method == "eth_estimateGas":
                        body = {"result": self.gas}
                    else:
                        assert method == "eth_call"
                        body = self.claim
            rows.append({"jsonrpc": "2.0", "id": item["id"], **body})
        return httpx.Response(200, json=rows[::-1])


@pytest.mark.parametrize("chain", [1, 42161])
def test_one_chain_claim_has_no_output_amount_or_principal_operation(chain):
    # The entry point returns no amount; its empty payload alone cannot establish earnings.
    network = Network(chain, {"result": "0x"})
    with httpx.Client(transport=httpx.MockTransport(network)) as c:
        result = simulate_yt_batch(c, chain, BLOCK, WALLET, YTS)
    assert result == {"status": "simulated", "chain_id": chain, "position_count": 2,
                      "estimated_gas": int(network.gas, 16), "fee_usd": None}
    assert network.methods.count("eth_call") == 2


def test_cost_uses_the_same_block_and_an_observed_native_asset_price():
    network = Network(1, {"result": "0x"})
    with httpx.Client(transport=httpx.MockTransport(network)) as c:
        result = simulate_yt_batch(c, 1, BLOCK, WALLET, YTS, block_time=TIME)
    expected_price_wei = int("77359400", 16) + int("3b9aca00", 16)
    assert result["fee_usd"] == (
        Decimal(int(network.gas, 16) * expected_price_wei) * Decimal("1750.50") / 10**18
    )


@pytest.mark.parametrize(("claim", "status"), [
    ({"error": {"code": 3, "message": "execution reverted", "data": "0x"}}, "reverted"),
    ({"error": {"code": -32602, "message": "Archive requests require a personal token"}}, "unverified"),
    ({"result": "0x" + "0" * 64}, "unverified"),
])
def test_incomplete_or_reverted_batch_is_not_verified(claim, status):
    network = Network(1, claim)
    with httpx.Client(transport=httpx.MockTransport(network)) as c:
        result = simulate_yt_batch(c, 1, BLOCK, WALLET, YTS)
    assert (result["status"], result["estimated_gas"], result["fee_usd"]) == (status, None, None)
    assert WALLET not in str(result) and "eth_estimateGas" not in network.methods


def test_empty_inventory_changed_facet_and_missing_optional_estimate():
    network = Network(1, {"result": "0x"})
    with httpx.Client(transport=httpx.MockTransport(network)) as c:
        assert simulate_yt_batch(c, 1, BLOCK, WALLET, [])["status"] == "no_open_positions"
        assert simulate_yt_batch(c, 1, "latest", WALLET, YTS)["status"] == "unverified"
        assert not network.methods
        network.facet = "0x" + "0" * 64
        assert simulate_yt_batch(c, 1, BLOCK, WALLET, YTS)["status"] == "unverified"
        network.facet, network.gas = FACET, None
        result = simulate_yt_batch(c, 1, BLOCK, WALLET, YTS)
        assert result["status"] == "simulated" and result["estimated_gas"] is None
