"""Replay the observed Pendle pagination/market fields and JSON-RPC response shape with synthetic identities."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from spe_runtime.v2 import yt_funding as funding

NOW = datetime(2040, 1, 1, tzinfo=UTC)
WALLET = "0x" + "ba" * 19 + "ad"


@pytest.fixture(autouse=True)
def batch_helper(monkeypatch):
    # The router helper has its own provider/ABI tests. Test how its result enters the funding snapshot.
    def simulate(client, chain, block, wallet, tokens, stamp):
        assert block == "0x1234" and stamp == NOW and wallet == WALLET and tokens
        return {"status": "simulated", "estimated_gas": 235000, "fee_usd": Decimal("0.01")}

    monkeypatch.setattr(funding, "_simulate", simulate)


def addr(number):
    return f"0x{number:040x}"


def word(number):
    return f"0x{number:064x}"


def market(chain, index, days, *, family=2, mark=0.04):
    maturity = NOW + timedelta(days=days)

    def asset(n):
        return {
            "address": addr(n),
            "id": f"{chain}-{addr(n)}",
            "chainId": chain,
            "price": {"usd": 1},
            "decimals": 6,
            "priceUpdatedAt": NOW.isoformat(),
        }

    yt = {
        **asset(10 * index + 1),
        "decimals": 6,
        "baseType": "YT",
        "expiry": maturity.isoformat(),
        "symbol": f"YT-TEST-{maturity:%d%b%Y}".upper(),
        "price": {"usd": mark},
    }
    return {
        **asset(10 * index),
        "isActive": days > 0,
        "liquidity": {"usd": 1000},
        "yt": yt,
        "sy": asset(10 * index + 2),
        "pt": asset(10 * index + 3),
        "expiry": maturity.isoformat(),
        "underlyingAsset": asset(family),
        "accountingAsset": asset(1),
        "impliedApy": 0.21,
        "underlyingInterestApy": 0.10,
        "timestamp": (maturity - timedelta(days=365)).isoformat(),
        "dataUpdatedAt": NOW.isoformat(),
    }


class Network:
    def __init__(self):
        self.held = market(1, 10, 180)
        self.other = market(1, 11, 270, family=3)
        self.successor = market(1, 12, 545, mark=0.25)
        self.expired = market(42161, 30, -20)
        self.rows = {1: [self.held, self.other, self.successor], 42161: [self.expired]}
        self.balances = {self.held["yt"]["address"]: 100_000_000, self.expired["yt"]["address"]: 1_000_000}
        self.claims = {self.expired["yt"]["address"]: 2_123_456, self.held["yt"]["address"]: 500_000}
        self.rewards = {}
        self.three_word_history = set()
        self.fee = 5 * 10**16
        self.sy_rate = 10**18
        self.broken = False
        self.pages = []

    def __call__(self, request):
        if request.method == "GET":
            if "/assets/" in request.url.path:
                chain = int(request.url.path.split("/")[-3])
                assert request.url.path.endswith(addr(71))
                reward = {
                    **self.rows[chain][0]["accountingAsset"],
                    "address": addr(71),
                    "id": f"{chain}-{addr(71)}",
                    "price": {"usd": 2},
                    "priceUpdatedAt": self.reward_stamp,
                }
                return httpx.Response(200, json=reward)
            chain = int(request.url.path.split("/")[-2])
            limit, skip = (int(request.url.params[k]) for k in ("limit", "skip"))
            self.pages.append((chain, skip))
            rows = self.rows[chain]
            return httpx.Response(
                200,
                json={"total": len(rows), "limit": limit, "skip": skip, "results": rows[skip : skip + limit]},
            )
        chain = next(k for k, (_, url) in funding.CHAINS.items() if str(request.url).rstrip("/") == url)
        results = []
        for call in json.loads(request.content):
            method, params = call["method"], call["params"]
            if method == "eth_chainId":
                value = hex(chain)
            elif method == "eth_getBlockByNumber":
                assert params == ["latest", False]
                value = {"number": "0x1234", "timestamp": hex(int(NOW.timestamp()))}
            else:
                assert method == "eth_call" and params[1] == "0x1234"
                to, data = params[0]["to"], params[0]["data"]
                if data.startswith("0x70a08231"):
                    assert data == "0x70a08231" + WALLET[2:].zfill(64)
                    if self.broken and chain == 42161:
                        return httpx.Response(200, json=[{"id": call["id"], "jsonrpc": "2.0", "error": {}}])
                    value = word(self.balances.get(to, 0))
                elif data.startswith("0xd68076c3"):
                    assert data == "0xd68076c3" + WALLET[2:].zfill(64)
                    touched = self.claims.get(to, 0) or self.rewards.get(to, 0) or self.balances.get(to, 0)
                    value = word(10**18 if touched else 0) + word(self.claims.get(to, 0))[2:]
                    if to in self.three_word_history:
                        value += word(10**18 if touched else 0)[2:]
                elif data.startswith("0x7d24da4d"):
                    if (
                        to in self.three_word_history
                        and not self.claims.get(to)
                        and not self.balances.get(to)
                    ):
                        return httpx.Response(
                            200,
                            json=[
                                {
                                    "id": call["id"],
                                    "jsonrpc": "2.0",
                                    "error": {
                                        "code": 3,
                                        "message": "execution reverted: ERC20: transfer amount exceeds balance",
                                    },
                                }
                            ],
                        )
                    assert data[len("0x7d24da4d") : -128] == WALLET[2:].zfill(64)
                    assert int(data[-128:-64], 16) == 1 and int(data[-64:], 16) in (0, 1)
                    amount = self.rewards.get(to, 0)
                    value = word(self.claims.get(to, 0)) + word(64)[2:] + word(int(amount != 0))[2:]
                    if amount:
                        value += word(amount if int(data[-64:], 16) else 0)[2:]
                elif data == "0xc4f59f9b":
                    value = word(32) + word(1)[2:] + word(71)[2:]
                elif data == "0xc45a0155":
                    value = word(9999)
                elif data == "0xdd86fea1":
                    value = word(self.fee)
                elif data == "0x1d52edc4":
                    value = word(10**18)
                elif data == "0x3ba0b9a9":
                    value = word(self.sy_rate)
                elif data == "0x2c8ce6bc":
                    m = next(m for m in self.rows[chain] if m["address"] == to)
                    value = "0x" + "".join(m[k]["address"][2:].zfill(64) for k in ["sy", "pt", "yt"])
                elif data == "0xe184c9be":
                    m = next(m for m in self.rows[chain] if m["yt"]["address"] == to)
                    value = word(int(datetime.fromisoformat(m["expiry"]).timestamp()))
                else:
                    assert data == "0x313ce567"
                    value = word(6)
            results.append({"id": call["id"], "jsonrpc": "2.0", "result": value})
        return httpx.Response(200, json=results[::-1])

    def read(self):
        with httpx.Client(transport=httpx.MockTransport(self)) as c:
            return funding._read(c, WALLET, NOW)


def test_only_observed_matured_claims_fund_the_cap_and_active_yield_waits(monkeypatch):
    monkeypatch.setattr(funding, "PAGE", 2)
    tape = Network()
    # Transfer away the expired YT. Net interest can stay at the old holder with zero YT.
    tape.balances[tape.expired["yt"]["address"]] = 0
    snapshot = tape.read()
    assert snapshot.status == "complete" and snapshot.budget_usd == Decimal("2.12")
    assert tape.pages == [(1, 0), (1, 2), (42161, 0)]
    expired, held = snapshot.positions
    assert expired.quantity == 0 and expired.matured_proceeds_usd == Decimal("2.123456")
    assert held.mark_usd == 4 and held.accrued_interest_usd == Decimal("0.5")
    assert held.matured_proceeds_usd == 0 and held.quantity == 100
    assert snapshot.early_claim.single_transaction_verified and snapshot.early_claim.chain == "Ethereum"
    assert snapshot.early_claim.accrued_open_usd == Decimal("0.5")
    assert snapshot.early_claim.remaining_to_maturity_usd == held.remaining_yield_usd
    assert snapshot.early_claim.fee_usd == Decimal(".01")
    assert held.remaining_yield_usd.quantize(Decimal(".01")) == Decimal("4.57")
    assert held.expected_maturity_usd == held.remaining_yield_usd + held.accrued_interest_usd
    # Same notional, one year after renewal, 10% underlying yield and 5% protocol interest fee.
    assert held.replacement_kind == "listed" and held.replacement_estimate_usd == Decimal("9.50")
    assert held.replacement_underlying_apy == Decimal("0.10") and held.replacement_implied_apy is None
    assert "0x" not in snapshot.model_dump_json()
    assert snapshot.planning_cap(NOW) == Decimal("2.12")
    tape.claims[tape.expired["yt"]["address"]] = 0  # Matured interest paid out since the last observation.
    moved = market(42161, 40, 300, family=4, mark=0.2)
    tape.rows[42161].append(moved)
    tape.balances = {moved["yt"]["address"]: 25_000_000}
    refreshed = tape.read()
    assert refreshed.budget_usd == 0
    renewed = next(p for p in refreshed.positions if p.quantity)
    assert renewed.replacement_kind == "repeat_term" and renewed.replacement_estimate_usd == Decimal("2.38")


def test_unknown_due_claim_is_separate_from_verified_subtotal_and_real_zero():
    tape = Network()
    tape.expired["sy"]["priceUpdatedAt"] = tape.expired["accountingAsset"]["priceUpdatedAt"] = (
        NOW - timedelta(days=4)
    ).isoformat()
    tape.held["yt"]["priceUpdatedAt"] = (NOW - timedelta(days=4)).isoformat()
    snap = tape.read()
    assert snap.budget_usd is None and snap.verified_matured_usd is None
    assert snap.positions[0].matured_proceeds_usd is None and snap.positions[1].mark_usd is None
    tape.claims, tape.balances = {}, {}
    assert tape.read().budget_usd == 0
    tape.broken = True
    assert tape.read().budget_usd is None


def test_valued_and_unpriced_actual_rewards_preserve_verified_interest():
    tape = Network()
    tape.rewards[tape.expired["yt"]["address"]] = 1_500_000
    tape.reward_stamp = NOW.isoformat()
    snap = tape.read()
    assert snap.budget_usd == Decimal("5.12") and snap.positions[0].matured_reward_usd == 3
    tape.reward_stamp = (NOW - timedelta(days=2)).isoformat()
    snap = tape.read()
    assert snap.status == "incomplete" and snap.budget_usd is None
    assert snap.verified_matured_usd == Decimal("2.123456")
    assert snap.positions[0].has_unvalued_matured_rewards


def test_negative_yield_watermark_and_stale_forecast_do_not_touch_the_cap():
    tape = Network()
    tape.sy_rate = 5 * 10**17
    held = tape.read().positions[1]
    assert held.remaining_yield_usd == 0 and held.expected_maturity_usd == Decimal("0.5")
    tape.held["dataUpdatedAt"] = (NOW - timedelta(days=2)).isoformat()
    snap = tape.read()
    assert snap.planning_cap(NOW) == Decimal("2.12")
    assert snap.positions[1].remaining_yield_usd is None and snap.positions[1].expected_maturity_usd is None


def test_partial_provider_failure_cannot_erase_known_matured_claim_or_become_zero():
    tape = Network()
    held = tape.held
    held["expiry"] = held["yt"]["expiry"] = (NOW - timedelta(days=1)).isoformat()
    tape.broken = True
    snap = tape.read()
    assert snap.budget_usd is None and snap.planning_cap(NOW) is None
    assert snap.verified_matured_usd == Decimal("0.5")


def test_old_snapshot_wire_unchanged_and_old_sale_marks_never_fund_planning():
    import hashlib

    old = '{"as_of":"2040-01-01T00:00:00Z","status":"complete","budget_usd":"4.00","positions":[],"coverage":"Old sale marks.","issues":[]}'
    snap = funding.WalletFunding.model_validate_json(old)
    assert hashlib.sha256(snap.model_dump_json().encode()).digest() == hashlib.sha256(old.encode()).digest()
    assert snap.planning_cap(NOW) is None
    tape = Network()
    tape.held["expiry"] = tape.held["yt"]["expiry"] = (NOW + timedelta(hours=3)).isoformat()
    snap = tape.read()
    assert snap.planning_cap(NOW + timedelta(hours=3)) == Decimal("2.12")
    assert snap.planning_cap(NOW + timedelta(hours=24)) == Decimal("2.12")
    assert snap.planning_cap(NOW + timedelta(hours=24, seconds=1)) is None


@pytest.mark.parametrize("field", ["chain", "total", "duplicate"])
def test_inconsistent_market_inventory_fails_closed(monkeypatch, field):
    monkeypatch.setattr(funding, "PAGE", 2)
    tape = Network()
    if field == "chain":
        tape.held["yt"]["chainId"] = 42161
    elif field == "duplicate":
        tape.rows[1][1] = tape.held
    else:
        tape.rows[1] = []
    result = tape.read()
    assert result.budget_usd is None and result.issues and "0x" not in result.model_dump_json()


def test_historical_three_word_state_uses_payout_abi_even_with_zero_units():
    tape = Network()
    token = tape.expired["yt"]["address"]
    tape.three_word_history.add(token)
    tape.balances[token] = 0
    assert tape.read().planning_cap(NOW) == Decimal("2.12")
    tape.claims[token] = 0
    assert tape.read().planning_cap(NOW) == 0


def test_optional_batch_outage_or_multiple_chains_preserves_matured_principal_exclusion(monkeypatch):
    tape = Network()
    monkeypatch.setattr(funding, "_simulate", lambda *args: {"status": "reverted"})
    result = tape.read()
    assert result.early_claim.status == "unavailable" and not result.early_claim.single_transaction_verified
    assert result.early_claim.accrued_open_usd == Decimal("0.5") and result.planning_cap(NOW) == Decimal(
        "2.12"
    )
    other = market(42161, 40, 300, family=4, mark=0.1)
    tape.rows[42161].append(other)
    tape.balances[other["yt"]["address"]] = 100_000_000
    tape.claims[other["yt"]["address"]] = 230_000

    def never_call(*args):
        pytest.fail("One transaction cannot span two chains")

    monkeypatch.setattr(funding, "_simulate", never_call)
    result = tape.read()
    assert result.early_claim.status == "unavailable" and "span chains" in result.early_claim.basis
    assert result.early_claim.accrued_open_usd == Decimal("0.73")
    assert result.planning_cap(NOW) == Decimal("2.12")
