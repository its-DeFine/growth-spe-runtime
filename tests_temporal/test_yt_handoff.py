"""The opted-in receiving wallet is sampled once at the Opportunity handoff."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import test_qualified_worker

from spe_runtime.v2 import live_cycle

WALLET = "0x" + "1" * 40
authority = test_qualified_worker.authority


def test_historical_sale_mark_gives_no_opportunity_budget_or_spending_offer(tmp_path, authority, monkeypatch):
    import test_goals_budget
    from test_live_cycle import test_isolated_temporal_cycle_waits_for_three_signatures as drive_cycle

    # Reuse the existing full native cycle and review form driver. It already checks
    # that the missing offer leaves the proposed action in research after review.
    configure = test_goals_budget.configure_first_cycle

    def configure_wallet(*args):
        config = configure(*args)
        config.with_name("yt-receiving-wallet.txt").write_text(WALLET)
        return config

    monkeypatch.setattr(test_goals_budget, "configure_first_cycle", configure_wallet)
    from spe_runtime.v2 import yt_funding
    monkeypatch.setattr(yt_funding, "read_wallet_funding", lambda wallet: legacy_mark())

    handoff = []
    opportunity = live_cycle.opportunity

    def remember_inputs(*args, **kwargs):
        handoff.append(args)
        return opportunity(*args, **kwargs)

    monkeypatch.setattr(live_cycle, "opportunity", remember_inputs)
    admit = live_cycle.admit

    def check_admission(root, config, current, manifest):
        if manifest.kind == "opportunity":
            assert manifest.edition.budget is None, "Old sale marks do not verify available matured proceeds"
            assert manifest.edition.budget_ref == manifest.yt_funding
            assert WALLET not in manifest.model_dump_json()
        return admit(root, config, current, manifest)

    monkeypatch.setattr(live_cycle, "admit", check_admission)
    drive_cycle(tmp_path, authority, monkeypatch, draft_terms=True, with_offer=False)

    # Rebuild only the actual W1 -> W2 boundary with the same signed Knowledge result.
    # A retained observation may expire between collecting it and first admitting W2.
    (inputs,) = handoff
    content = inputs[0]
    observed = mixed_funding("12.50")
    stale = observed.model_copy(update={"as_of": observed.as_of - timedelta(hours=25)})
    incomplete = observed.model_copy(update={"status": "incomplete", "budget_usd": None})
    for unusable in (stale, incomplete):
        ref = content.put("yt-funding", unusable)
        rebuilt = opportunity(*inputs, yt_funding=ref)
        assert rebuilt.edition.budget is None and rebuilt.edition.budget_ref == ref
    active_only = observed.model_copy(update={"budget_usd": Decimal("0.00"), "verified_matured_usd": Decimal(0),
                                               "positions": (observed.positions[1],)})
    active_only_pin = content.put("yt-funding", active_only)
    assert opportunity(*inputs, yt_funding=active_only_pin).edition.budget == 0

    # An unavailable batch simulation affects the comparison alone. Exercise the real prompt
    # builder with the same signed Knowledge checkpoint and only its final model call intercepted.
    from unittest.mock import Mock

    from spe_runtime.v2.live_prompts import LivePrompts
    unverified_batch = mixed_funding("12.50", batch_verified=False)
    ref = content.put("yt-funding", unverified_batch)
    admitted = opportunity(*inputs, yt_funding=ref)
    capture = Mock()
    LivePrompts(capture, admitted, content).call("buyer_scout", {"bundle": admitted.bundle.model_dump(mode="json")})
    data = capture.call.call_args.args[1]["yt_funding_as_data"]
    assert admitted.edition.budget == Decimal("12.50") and data["budget_usd"] == "12.50"
    assert data["early_claim"]["status"] == "unavailable" and not data["early_claim"]["single_transaction_verified"]
    legacy = opportunity(*inputs)
    assert legacy.edition.budget == 0 and "yt_funding" not in legacy.model_dump()

    # A saved admission from the old release may still carry its historical sale-mark cap.
    # Keep its stored bytes readable and reject executing the next activity with that cap.
    import pytest

    from spe_runtime.v2.qualified_worker import Runtime
    historical = legacy_mark()
    ref = content.put("yt-funding", historical)
    unknown = opportunity(*inputs, yt_funding=ref)
    old = unknown.model_copy(update={"edition": unknown.edition.model_copy(update={"budget": historical.budget_usd})})
    runtime = Runtime(tmp_path / "external-runtime" / "active.json")
    with pytest.raises(ValueError, match="saved matured YT proceeds"):
        runtime.workload(old, runtime.workflow_id(old))


def legacy_mark():
    from spe_runtime.v2.yt_funding import WalletFunding, YTPosition

    now = datetime.now(UTC)
    position = YTPosition(chain="Ethereum", symbol="YT-fixture", maturity=now + timedelta(hours=4),
                          quantity=Decimal(1), unit_mark_usd=Decimal("37.25"), mark_usd=Decimal("37.25"),
                          replacement_symbol="YT-next", replacement_maturity=now + timedelta(days=12),
                          replacement_estimate_usd=Decimal(99), replacement_basis="Conditional fixture projection")
    return WalletFunding(as_of=now, status="complete", budget_usd=Decimal("37.25"), positions=(position,),
                         coverage="Historical sale marks", issues=())


def mixed_funding(matured, *, batch_verified=True):
    from spe_runtime.v2.yt_funding import EarlyClaimScenario, WalletFunding

    old = legacy_mark()
    active = old.positions[0].model_copy(update={"matured_proceeds_usd": Decimal(0),
                                                  "accrued_interest_usd": Decimal(2),
                                                  "remaining_yield_usd": Decimal(15),
                                                  "expected_maturity_usd": Decimal(17)})
    paid = active.model_copy(update={"symbol": "YT-matured", "maturity": old.as_of - timedelta(hours=2),
                                     "mark_usd": Decimal(0), "unit_mark_usd": Decimal(0),
                                     "matured_proceeds_usd": Decimal(matured), "accrued_interest_usd": Decimal(matured),
                                     "remaining_yield_usd": Decimal(0), "expected_maturity_usd": None,
                                     "replacement_kind": "expired", "replacement_symbol": None,
                                     "replacement_maturity": None, "replacement_estimate_usd": None,
                                     "replacement_basis": "No future renewal modeled for the expired term."})
    batch = EarlyClaimScenario(
        status="verified" if batch_verified else "unavailable",
        chain="Ethereum" if batch_verified else None, single_transaction_verified=batch_verified,
        accrued_open_usd=Decimal(2), remaining_to_maturity_usd=Decimal(15),
        estimated_gas=86000 if batch_verified else None, fee_usd=None,
        basis="Fixture simulation; USD fee unknown." if batch_verified else "Simulation unavailable.",
    )
    return WalletFunding(as_of=old.as_of, status="complete", basis="matured_net_interest", early_claim=batch,
                         budget_usd=Decimal(matured), verified_matured_usd=Decimal(matured),
                         positions=(paid, active), coverage="Synthetic wallet inventory", issues=())


def test_artifact_cycle_hands_one_frozen_wallet_budget_to_opportunity_and_plan(tmp_path, authority, monkeypatch):
    import json
    from pathlib import Path

    import test_notebook_premise

    from spe_runtime.v2 import yt_funding
    from spe_runtime.v2.qualified_worker import edition_content, load_admission

    # Drive the normal private artifact-click UI and its three existing disposable signing gates.
    # The child process replaces the public wallet reader and records what the real prompt
    # adapter delivers to the fixture model at each stage.
    drive = test_notebook_premise.drive_artifacts
    observations = tmp_path / "funding-observations"
    marked = mixed_funding("12.50")
    instrument = f"""
import json, runpy, sys
from pathlib import Path
from spe_runtime.v2 import yt_funding
from spe_runtime.v2.provider_ledger import StagePort
def read_wallet(wallet):
    assert wallet == {WALLET!r}
    with open({str(observations)!r}, "a") as log:
        print(json.dumps({{"read_wallet": True}}), file=log)
    return yt_funding.WalletFunding.model_validate_json({marked.model_dump_json()!r})
yt_funding.read_wallet_funding = read_wallet
original = StagePort.call
def capture(self, role, request, **kwargs):
    with open({str(observations)!r}, "a") as log:
        print(json.dumps({{"role": role, "funding": request.get("yt_funding_as_data")}}), file=log)
    return original(self, role, request, **kwargs)
StagePort.call = capture
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name="__main__")
"""

    async def instrument_cycle(command, *args):
        config = Path(command[command.index("--signing-config") + 1])
        config.with_name("yt-receiving-wallet.txt").write_text(WALLET)
        return await drive([command[0], "-c", instrument, *command[1:]], *args)

    monkeypatch.setattr(test_notebook_premise, "drive_artifacts", instrument_cycle)
    test_notebook_premise.test_continue_signs_saved_knowledge_and_reaches_opportunity(tmp_path, authority, "artifact")
    rows = [json.loads(line) for line in observations.read_text().splitlines()]
    assert rows.count({"read_wallet": True}) == 1
    seen = {r["role"] for r in rows if r.get("funding")}
    assert {"buyer_scout", "market_transfer_scout", "capability_scout", "challenger", "synthesis_editor",
            "plan_writer", "reviewer"} <= seen
    assert all(r["funding"] is None for r in rows if r.get("role") == "desk_analyst")
    for r in rows:
        if not (data := r.get("funding")):
            continue
        assert data["budget_usd"] == data["verified_matured_usd"] == "12.50"
        matured, position = data["positions"]
        assert matured["matured_proceeds_usd"] == "12.50"
        assert position["matured_proceeds_usd"] == "0" and position["expected_maturity_usd"] == "17"
        assert position["mark_usd"] == "37.25"
        assert position["replacement_estimate_usd"] == "99"
        assert position["replacement_basis"] and position["maturity"]
        batch = data["early_claim"]
        assert batch["status"] == "verified" and batch["single_transaction_verified"] and batch["chain"] == "Ethereum"
        assert (batch["accrued_open_usd"], batch["remaining_to_maturity_usd"]) == ("2", "15")
        assert batch.get("fee_usd") is None and "estimated_gas" not in batch
        assert not ({"quantity", "unit_mark_usd", "replacement_notional_usd"} & position.keys())
        assert WALLET not in json.dumps(data)

    root = tmp_path / "external-runtime"
    state = root / "state"
    content = edition_content(state)
    current = live_cycle.read(state / "current.json")
    w2 = load_admission(state, current["stages"]["opportunity"])
    w3 = load_admission(state, current["stages"]["plan"])
    assert w2.yt_funding == w3.yt_funding == w2.edition.budget_ref
    assert current["finished"] == "approved"
    assert w3.source.cases[0].budget == w2.edition.budget == Decimal("12.50")
    assert w2.edition.budget_until is None
    # A different term's maturity does not consume the already available proceeds or add a forecast.
    assert marked.planning_cap(marked.as_of + timedelta(hours=5)) == Decimal("12.50")
    assert content.get(w3.yt_funding, yt_funding.WalletFunding) == marked
    report, = state.glob("reports/*/report.html")
    assert "$12.50" in report.read_text() and "$99.00" in report.read_text()

    # Two explicit individual proposals can each fit the cap and jointly exceed it.
    import pytest

    from spe_runtime.v2.item_review import check_proposed_selection
    case = w3.source.cases[0].model_dump(mode="json")
    together = {"cases": [{**case, "idea_id": k, "cost": "10"} for k in ("first", "second")]}
    with pytest.raises(ValueError, match="exceed the planning budget"):
        check_proposed_selection(w2, together, {"first", "second"})
    check_proposed_selection(w2, together, {"first"})

    calls = []
    def updated(wallet):
        calls.append(wallet)
        return mixed_funding("18.25", batch_verified=False)

    monkeypatch.setattr(yt_funding, "read_wallet_funding", updated)
    assert live_cycle.freeze_yt_funding(root, state, current, content) == w2.yt_funding
    assert calls == []
    later = live_cycle.load_cycle(state, new=True)
    fresh_pin = live_cycle.freeze_yt_funding(root, state, later, content)
    assert fresh_pin != w2.yt_funding and calls == [WALLET]
    later_funding = content.get(fresh_pin, yt_funding.WalletFunding)
    assert later_funding.planning_cap(later_funding.as_of) == Decimal("18.25")
    assert later_funding.early_claim.status == "unavailable" and not later_funding.early_claim.single_transaction_verified
    assert content.get(w3.yt_funding, yt_funding.WalletFunding) == marked
