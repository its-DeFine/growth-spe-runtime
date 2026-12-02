"""Value the selected wallet's Pendle yield tokens. Only eth_call and chain reads are used."""

import re
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal, DecimalException
from typing import Literal

import httpx
from pydantic import Field

from .contracts import Closed, NonNegDecimal, Time, is_none

CHAINS = {
    1: ("Ethereum", "https://ethereum-rpc.publicnode.com"),
    42161: ("Arbitrum", "https://arbitrum-one-rpc.publicnode.com"),
}
PENDLE = "https://api-v2.pendle.finance/core"
PAGE = 100
BATCH = 50
CENT = Decimal("0.01")
COVERAGE = (
    "Outstanding matured net SY interest and priced ERC20 rewards for the receiving wallet in all "
    "Pendle-listed Ethereum and Arbitrum markets. Each chain uses an observed block. The inventory includes "
    "zero-balance holders with retained interest history. Open earnings, principal, past payouts, sale marks, "
    "unpriced points and future renewals do not fund the baseline. USD values are indicative before gas."
)
WAD = Decimal(10**18)
OPTIONAL = {"default": None, "exclude_if": is_none}


class EarlyClaimScenario(Closed):
    status: Literal["verified", "unavailable", "no_open_positions"]
    accrued_open_usd: NonNegDecimal | None
    remaining_to_maturity_usd: NonNegDecimal | None
    fee_usd: NonNegDecimal | None = None
    single_transaction_verified: bool
    chain: Literal["Ethereum", "Arbitrum"] | None = None
    estimated_gas: int | None = None
    basis: str


class YTPosition(Closed):
    chain: Literal["Ethereum", "Arbitrum"]
    symbol: str
    maturity: Time
    quantity: NonNegDecimal
    unit_mark_usd: NonNegDecimal | None
    mark_usd: NonNegDecimal | None
    mark_as_of: Time | None = None
    replacement_kind: Literal["listed", "repeat_term", "unknown", "expired"] = "unknown"
    replacement_symbol: str | None = None
    replacement_maturity: Time | None = None
    replacement_estimate_usd: NonNegDecimal | None = None
    replacement_implied_apy: NonNegDecimal | None = None
    replacement_notional_usd: NonNegDecimal | None = None
    replacement_basis: str
    accrued_interest_usd: NonNegDecimal | None = Field(**OPTIONAL)
    accrued_reward_usd: NonNegDecimal | None = Field(**OPTIONAL)
    matured_reward_usd: NonNegDecimal | None = Field(**OPTIONAL)
    has_unvalued_matured_rewards: bool | None = Field(**OPTIONAL)
    matured_proceeds_usd: NonNegDecimal | None = Field(**OPTIONAL)
    verified_matured_usd: NonNegDecimal | None = Field(**OPTIONAL)
    remaining_yield_usd: NonNegDecimal | None = Field(**OPTIONAL)
    expected_maturity_usd: NonNegDecimal | None = Field(**OPTIONAL)
    replacement_underlying_apy: Decimal | None = Field(**OPTIONAL)


class WalletFunding(Closed):
    as_of: Time
    status: Literal["complete", "incomplete"]
    budget_usd: NonNegDecimal | None
    positions: tuple[YTPosition, ...]
    coverage: str
    issues: tuple[str, ...]
    basis: Literal["legacy_sale_marks", "matured_net_interest"] = Field(
        default="legacy_sale_marks", exclude_if=lambda v: v == "legacy_sale_marks"
    )
    verified_matured_usd: NonNegDecimal | None = Field(**OPTIONAL)
    early_claim: EarlyClaimScenario | None = Field(**OPTIONAL)

    def planning_cap(self, at: datetime) -> Decimal | None:
        """Return only a reconciled, recent observation of already matured net proceeds."""
        if (
            self.basis != "matured_net_interest"
            or self.status != "complete"
            or self.verified_matured_usd is None
            or self.budget_usd != self.verified_matured_usd.quantize(CENT, rounding=ROUND_DOWN)
            or at.tzinfo is None
            or not timedelta(0) <= at - self.as_of <= timedelta(days=1)
        ):
            return None
        return self.budget_usd


class ReadError(ValueError):
    """Only fixed diagnostic messages from this module may reach a snapshot."""


def _address(value):
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{40}", value):
        raise ReadError("Invalid address in funding input.")
    return value.lower()


def _date(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ReadError("Market data contains a timestamp without a timezone.")
    return stamp.astimezone(UTC)


def _fresh(stamp, now, window=timedelta(hours=24)):
    return -timedelta(minutes=5) <= now - stamp <= window


def _positive(value):
    number = Decimal(str(value))
    if not number.is_finite() or number <= 0:
        raise ValueError("A positive finite market observation is required.")
    return number


def _price(asset, now):
    try:
        stamp = _date(asset["priceUpdatedAt"])
        return (_positive(asset["price"]["usd"]), stamp) if _fresh(stamp, now) else (None, None)
    except (KeyError, TypeError, ValueError, DecimalException):
        return None, None


def _symbol(market):
    symbol = market["yt"].get("symbol")
    if isinstance(symbol, str) and re.fullmatch(r"YT-[a-zA-Z0-9_.+\-]{1,32}-\d{1,2}[A-Z]{3}\d{4}", symbol):
        return symbol
    return "Yield token"


def _asset_id(asset):
    chain, address = asset["chainId"], _address(asset["address"])
    if type(chain) is not int or asset["id"].lower() != f"{chain}-{address}":
        raise ReadError("A listed asset has inconsistent identifiers.")
    return chain, address


def _listed(client, chain):
    markets = {}
    seen_markets = set()
    total = None
    while total is None or len(markets) < total:
        skip = len(markets)
        r = client.get(f"{PENDLE}/v1/{chain}/markets", params={"limit": PAGE, "skip": skip})
        r.raise_for_status()
        page = r.json(parse_float=Decimal)
        count = page["total"]
        rows = page["results"]
        if (
            type(count) is not int
            or count < 1
            or total not in (None, count)
            or page["skip"] != skip
            or page["limit"] != PAGE
            or not isinstance(rows, list)
            or len(rows) != min(PAGE, count - skip)
        ):
            raise ReadError("The public market inventory was empty, incomplete or changed during pagination.")
        total = count
        for market in rows:
            _, market_address = _asset_id(market)
            yt_chain, token = _asset_id(market["yt"])
            if (
                yt_chain != chain
                or market["chainId"] != chain
                or market["yt"]["baseType"] != "YT"
                or token in markets
                or market_address in seen_markets
                or _date(market["yt"]["expiry"]) != _date(market["expiry"])
            ):
                raise ReadError("A listed YT has a duplicate or inconsistent identity.")
            seen_markets.add(market_address)
            markets[token] = market
    return markets


def _rpc(client, url, calls):
    payload = [
        {"jsonrpc": "2.0", "id": i, "method": method, "params": params}
        for i, (method, params) in enumerate(calls)
    ]
    r = client.post(url, json=payload)
    r.raise_for_status()
    rows = r.json()
    if not isinstance(rows, list) or len(rows) != len(calls):
        raise ReadError("Incomplete public chain response.")
    results = {row["id"]: row.get("result") for row in rows if row.get("jsonrpc") == "2.0"}
    if any(results.get(i) is None for i in range(len(calls))):
        raise ReadError("A required public chain read failed.")
    return [results[i] for i in range(len(calls))]


def _word(value):
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", value):
        raise ReadError("Invalid on-chain YT observation.")
    return int(value, 16)


def _call(contract, data, block):
    return "eth_call", [{"to": contract, "data": data}, block]


def _check_held(client, url, block, market):
    # readTokens(), YT expiry() and YT decimals(). Validate valuation inputs only for held series.
    yt = _address(market["yt"]["address"])
    links, expiry, decimals = _rpc(
        client,
        url,
        [
            _call(_address(market["address"]), "0x2c8ce6bc", block),
            _call(yt, "0xe184c9be", block),
            _call(yt, "0x313ce567", block),
        ],
    )
    expected = "0x" + "".join(_address(market[role]["address"])[2:].zfill(64) for role in ("sy", "pt", "yt"))
    places = _word(decimals)
    if (
        links.lower() != expected
        or _word(expiry) != int(_date(market["expiry"]).timestamp())
        or places != market["yt"]["decimals"]
        or places > 255
    ):
        raise ReadError("Chain and market service disagree on a held YT.")
    return places


def _family(market):
    return _asset_id(market["underlyingAsset"]), _asset_id(market["accountingAsset"])


def _liquid(market, now):
    try:
        return (
            market["isActive"] is True
            and _fresh(_date(market["dataUpdatedAt"]), now)
            and _positive(market["liquidity"]["usd"]) > 0
        )
    except (KeyError, TypeError, ValueError, DecimalException):
        return False


READ_FAILURES = (httpx.HTTPError, KeyError, TypeError, AttributeError, ValueError, ArithmeticError, OSError)


def _optional(fn, *args):
    try:
        return fn(*args)
    except READ_FAILURES:
        # Providers can echo private request data in error strings. Only return typed values.
        return None


def _words(raw):
    if not isinstance(raw, str) or not re.fullmatch(r"0x(?:[0-9a-fA-F]{64})+", raw):
        raise ReadError("Malformed Pendle ABI response.")
    return [int(raw[i : i + 64], 16) for i in range(2, len(raw), 64)]


def _claim(client, url, block, token, wallet, rewards):
    # The call simulates the actual payout and discards all state changes.
    data = "0x7d24da4d" + wallet[2:].zfill(64) + f"{1:064x}{int(rewards):064x}"
    (result,) = _rpc(client, url, [_call(token, data, block)])
    words = _words(result)
    if len(words) < 3 or words[1] != 64 or len(words) != 3 + words[2]:
        raise ReadError("Invalid simulated Pendle interest/rewards return.")
    return words[0], words[3:]


def _sy_dollars(client, url, block, market, raw, now):
    if not raw:
        return Decimal(0)
    sy = market["sy"]
    (decimals_raw,) = _rpc(client, url, [_call(_address(sy["address"]), "0x313ce567", block)])
    decimals = _word(decimals_raw)
    if decimals != sy["decimals"] or decimals > 255:
        raise ReadError("Inconsistent interest token precision.")
    usd, _ = _price(sy, now)
    if usd is None:
        accounting, _ = _price(market["accountingAsset"], now)
        if accounting is None:
            return None
        (rate,) = _rpc(client, url, [_call(_address(sy["address"]), "0x3ba0b9a9", block)])
        usd = accounting * _positive(_word(rate)) / WAD
    return Decimal(raw).scaleb(-decimals) * usd


def _reward_dollars(client, chain, url, block, yt, raw_rewards, now):
    if not any(raw_rewards):
        return Decimal(0), True
    (raw,) = _rpc(client, url, [_call(yt, "0xc4f59f9b", block)])
    words = _words(raw)
    if (
        len(words) < 2
        or words[:2] != [32, len(raw_rewards)]
        or len(words) != 2 + len(raw_rewards)
        or any(i >= 2**160 for i in words[2:])
    ):
        raise ReadError("Invalid Pendle reward token list.")
    known, complete = Decimal(0), True
    for token_number, amount in zip(words[2:], raw_rewards, strict=True):
        if not amount:
            continue
        token = f"0x{token_number:040x}"
        try:
            response = client.get(f"{PENDLE}/v1/{chain}/assets/{token}")
            response.raise_for_status()
            asset = response.json(parse_float=Decimal)
            usd, _ = _price(asset, now)
            (decimals_raw,) = _rpc(client, url, [_call(token, "0x313ce567", block)])
            places = _word(decimals_raw)
            if (
                _asset_id(asset) != (chain, token)
                or places != asset["decimals"]
                or places > 255
                or usd is None
            ):
                raise ReadError("Reward price or identity unavailable.")
            known += Decimal(amount).scaleb(-places) * usd
        except READ_FAILURES:
            complete = False
    return known, complete


def _earnings(client, chain, url, block, market, wallet, now):
    yt = _address(market["yt"]["address"])
    only_interest = _optional(_claim, client, url, block, yt, wallet, False)
    all_rewards = _optional(_claim, client, url, block, yt, wallet, True)
    if only_interest is not None and all_rewards is not None and only_interest[0] != all_rewards[0]:
        raise ReadError("Simulated interest amounts disagree at the same block.")
    result = only_interest if only_interest is not None else all_rewards
    sy_usd = (
        _optional(_sy_dollars, client, url, block, market, result[0], now) if result is not None else None
    )
    # With redeemRewards=false the array has one zero per reward token. An empty array proves no reward tokens.
    if all_rewards is None and only_interest is not None and not only_interest[1]:
        return sy_usd, Decimal(0), True
    values = (
        _optional(_reward_dollars, client, chain, url, block, yt, all_rewards[1], now)
        if all_rewards is not None
        else None
    )
    return (sy_usd, *values) if values is not None else (sy_usd, Decimal(0), False)


def _terms(client, url, block, market, now):
    if not _fresh(_date(market["dataUpdatedAt"]), now):
        return None
    apy = Decimal(str(market["underlyingInterestApy"]))
    accounting, _ = _price(market["accountingAsset"], now)
    if not apy.is_finite() or apy <= -1 or accounting is None:
        return None
    yt, sy = (_address(market[k]["address"]) for k in ("yt", "sy"))
    factory, index, rate = _rpc(
        client,
        url,
        [_call(yt, "0xc45a0155", block), _call(yt, "0x1d52edc4", block), _call(sy, "0x3ba0b9a9", block)],
    )
    if _word(factory) >= 2**160 or not _word(factory):
        return None
    (raw_fee,) = _rpc(client, url, [_call("0x" + factory[-40:], "0xdd86fea1", block)])
    fee = Decimal(_word(raw_fee)) / WAD
    if fee > 1:
        return None
    # Interest accrues only above Pendle's high-water PY index. Never double-count catch-up at the start.
    ratio = min(Decimal(1), _positive(_word(rate)) / _positive(_word(index)))
    return apy, accounting, ratio, fee


def _future(quantity, duration, terms):
    if terms is None:
        return None
    apy, accounting, ratio, fee = terms
    years = Decimal(str(duration.total_seconds())) / (365 * 86400)
    growth = max(Decimal(0), ratio * (1 + apy) ** years - 1)
    return quantity * accounting * growth * (1 - fee)


def _renewal(client, url, block, held, markets, quantity, now, held_terms):
    maturity = _date(held["expiry"])
    if maturity <= now or not quantity:
        return {
            "replacement_kind": "expired" if maturity <= now else "unknown",
            "replacement_basis": "No future principal rollover is modeled for this position.",
        }
    unknown = {"replacement_basis": "The replacement term's interest, fee or valuation is unavailable."}
    later = [
        m
        for m in markets
        if _date(m["expiry"]) > maturity and m["isActive"] is True and _family(m) == _family(held)
    ]
    if later:
        model = min(later, key=lambda m: (_date(m["expiry"]), m["address"]))
        end, kind, symbol = _date(model["expiry"]), "listed", _symbol(model)
        terms = _optional(_terms, client, url, block, model, now)
        basis = (
            "Assume the same principal is redeployed into this listed matching term at the first maturity."
        )
    else:
        opened = _optional(_date, held.get("timestamp"))
        if opened is None or opened >= now or opened >= maturity:
            return unknown
        end, kind, symbol, terms = maturity + (maturity - opened), "repeat_term", None, held_terms
        basis = "Assume a new market repeats the original deployment-to-expiry duration and receives the same principal."
    estimate = _optional(_future, quantity, end - maturity, terms)
    if estimate is None:
        return unknown
    return {
        "replacement_kind": kind,
        "replacement_symbol": symbol,
        "replacement_maturity": end,
        "replacement_underlying_apy": terms[0],
        "replacement_notional_usd": quantity * terms[1],
        "replacement_estimate_usd": estimate.quantize(CENT),
        "replacement_basis": basis
        + " Conditional net interest at the NEW maturity, using observed underlying "
        "interest APY, index ratio, protocol fee and accounting-asset USD. Future rewards and gas excluded. "
        "Track the next term as owned only when its YTs arrive in the receiving wallet.",
    }


def _position(client, chain, block, market, markets, wallet, balance, observed):
    name, url = CHAINS[chain]
    places = _check_held(client, url, block, market)
    quantity = Decimal(balance).scaleb(-places)
    expiry = _date(market["expiry"])
    matured = expiry <= observed
    interest, reward_known, rewards_complete = _earnings(client, chain, url, block, market, wallet, observed)
    if not quantity and interest == 0 and reward_known == 0 and rewards_complete:
        return None
    known_sum = (interest or Decimal(0)) + reward_known
    all_accrued = known_sum if interest is not None and rewards_complete else None
    terms = _optional(_terms, client, url, block, market, observed) if quantity and not matured else None
    remaining = (
        Decimal(0) if matured or not quantity else _optional(_future, quantity, expiry - observed, terms)
    )
    expected = all_accrued + remaining if all_accrued is not None and remaining is not None else None
    unit, stamp = (Decimal(0), None) if matured else _price(market["yt"], observed)
    renewal = _optional(_renewal, client, url, block, market, markets.values(), quantity, observed, terms)
    return YTPosition(
        chain=name,
        symbol=_symbol(market),
        maturity=expiry,
        quantity=quantity,
        unit_mark_usd=unit,
        mark_as_of=stamp,
        mark_usd=quantity * unit if unit is not None else None,
        accrued_interest_usd=interest,
        accrued_reward_usd=reward_known if rewards_complete else None,
        matured_reward_usd=reward_known if matured and rewards_complete else None,
        has_unvalued_matured_rewards=matured and not rewards_complete,
        matured_proceeds_usd=all_accrued if matured else Decimal(0),
        verified_matured_usd=known_sum if matured and (known_sum or all_accrued is not None) else None,
        remaining_yield_usd=remaining,
        expected_maturity_usd=expected,
        **(renewal or {"replacement_basis": "Replacement forecast inputs unavailable."}),
    )


def _chain_positions(client, chain, wallet, now, positions, issues, groups):
    name, url = CHAINS[chain]
    markets = _listed(client, chain)
    net, head = _rpc(client, url, [("eth_chainId", []), ("eth_getBlockByNumber", ["latest", False])])
    block = head["number"]
    stamp = datetime.fromtimestamp(int(head["timestamp"], 16), UTC)
    if (
        int(net, 16) != chain
        or not re.fullmatch(r"0x[0-9a-fA-F]+", block)
        or not _fresh(stamp, now, timedelta(minutes=15))
    ):
        raise ReadError("Public chain head is stale or has the wrong identity.")
    observed = min(now, stamp)
    tokens = list(markets)
    groups[chain] = (block, stamp, [])
    account = wallet[2:].zfill(64)
    for start in range(0, len(tokens), BATCH):
        chunk = tokens[start : start + BATCH]
        balances = _rpc(client, url, [_call(t, "0x70a08231" + account, block) for t in chunk])
        states = _rpc(client, url, [_call(t, "0xd68076c3" + account, block) for t in chunk])
        for token, b_raw, state in zip(chunk, balances, states, strict=True):
            balance = _word(b_raw)
            # InterestManagerYT records prior holders even after a transfer drains their YT balance.
            pair = _words(state)
            if not balance:
                # The verified PendleYieldTokenV2 getter adds uint256 pyIndex after
                # (uint128 index, uint128 accrued). Both implementations record transfers,
                # so a zero balance and untouched account have no yield or reward shares.
                if len(pair) in (2, 3) and not any(pair):
                    continue
                if len(pair) not in (2, 3) or any(v >= 2**128 for v in pair[:2]):
                    # For a different implementation, consult its actual payout instead.
                    interest, rewards = _claim(client, url, block, token, wallet, True)
                    if not interest and not any(rewards):
                        continue
            market = markets[token]
            row = _position(client, chain, block, market, markets, wallet, balance, observed)
            if row is not None:
                positions.append(row)
                if observed < row.maturity <= now:
                    raise ReadError("A held YT matured after the observed block. Refresh the chain head.")
                if row.maturity > observed:
                    groups[chain][2].append(token)
                elif row.matured_proceeds_usd is None:
                    issues.append(f"{name}: at least one matured interest or reward could not be valued.")


def _sum_known(values):
    return None if any(v is None for v in values) else sum(values, Decimal(0))


def _simulate(client, chain, block, wallet, tokens, stamp):
    from .yt_batch import simulate_yt_batch

    return simulate_yt_batch(client, chain, block, wallet, tokens, block_time=stamp)


def _early_claim(client, wallet, now, positions, groups, inventory_complete):
    active = [p for p in positions if p.maturity > now]
    accrued = _sum_known([v for p in active for v in (p.accrued_interest_usd, p.accrued_reward_usd)])
    remaining = _sum_known([p.remaining_yield_usd for p in active])
    occupied = [(chain, block, stamp, tokens) for chain, (block, stamp, tokens) in groups.items() if tokens]
    if not inventory_complete:
        return EarlyClaimScenario(
            status="unavailable",
            single_transaction_verified=False,
            accrued_open_usd=None,
            remaining_to_maturity_usd=None,
            basis="Open inventory could not be verified.",
        )
    if not occupied:
        return EarlyClaimScenario(
            status="no_open_positions",
            single_transaction_verified=False,
            accrued_open_usd=accrued,
            remaining_to_maturity_usd=remaining,
            basis="No open YTs or open-term claims were found.",
        )
    result = {}
    chain_name = None
    if len(occupied) == 1:
        chain, block, stamp, tokens = occupied[0]
        chain_name = CHAINS[chain][0]
        result = _optional(_simulate, client, chain, block, wallet, tokens, stamp) or {}
    verified = result.get("status") == "simulated"
    return EarlyClaimScenario(
        status="verified" if verified else "unavailable",
        chain=chain_name,
        single_transaction_verified=verified,
        estimated_gas=result.get("estimated_gas"),
        fee_usd=Decimal(str(result["fee_usd"])) if result.get("fee_usd") is not None else None,
        accrued_open_usd=accrued,
        remaining_to_maturity_usd=remaining,
        basis="What if all open-term accrued interest and rewards are claimed together now? YTs stay held. "
        "Remaining estimated yield excludes the amounts claimed early. "
        + (
            "One chain confirmed the batch by simulation."
            if verified
            else "One transaction cannot span chains."
            if len(occupied) > 1
            else "Batch simulation unavailable."
        )
        + " Any dollar gas fee is a separate estimate.",
    )


def _read(client, wallet, now):
    positions, issues, groups = [], [], {}
    inventory_complete = True
    try:
        wallet = _address(wallet)
    except ReadError:
        return WalletFunding(
            as_of=now,
            status="incomplete",
            budget_usd=None,
            positions=(),
            coverage=COVERAGE,
            issues=("Invalid receiving-wallet setting.",),
            basis="matured_net_interest",
        )
    for chain, (name, _) in CHAINS.items():
        try:
            _chain_positions(client, chain, wallet, now, positions, issues, groups)
        except READ_FAILURES as exc:
            inventory_complete = False
            issues.append(
                f"{name}: "
                + (
                    str(exc)
                    if isinstance(exc, ReadError)
                    else "The public inventory or chain observation could not be verified."
                )
            )
    subtotal = sum(
        (p.verified_matured_usd for p in positions if p.verified_matured_usd is not None), Decimal(0)
    )
    early = _early_claim(client, wallet, now, positions, groups, inventory_complete)
    return WalletFunding(
        as_of=now,
        status="incomplete" if issues else "complete",
        verified_matured_usd=subtotal if subtotal or not issues else None,
        budget_usd=None if issues else subtotal.quantize(CENT, rounding=ROUND_DOWN),
        positions=tuple(sorted(positions, key=lambda p: (p.maturity, p.chain, p.symbol))),
        coverage=COVERAGE,
        issues=tuple(dict.fromkeys(issues)),
        basis="matured_net_interest",
        early_claim=early,
    )


def read_wallet_funding(wallet: str, *, now: datetime | None = None) -> WalletFunding:
    """Observe unpaid matured claims, forecast hold-through-maturity earnings and simulate the optional batch."""
    with httpx.Client(timeout=20, trust_env=False, follow_redirects=False) as client:
        return _read(client, wallet, (now or datetime.now(UTC)).astimezone(UTC))
