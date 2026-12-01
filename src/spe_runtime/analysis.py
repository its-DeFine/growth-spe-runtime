"""Deterministic baseline: evidence extracts and hypotheses, never asserted model insight."""

from decimal import Decimal

from .contracts import VERSION, amount, digest, instant, safe_url


def report(records, now, max_age_hours=72):
    items = []
    for row in records:
        if row["deleted"]:
            continue
        age = (instant(now) - instant(row["observed_at"])).total_seconds() / 3600
        items.append(
            {
                "source_id": row["source_id"],
                "record_id": row["record_id"],
                "citation": row["url"],
                "source_revision": row["cursor"],
                "observed_at": row["observed_at"],
                "excerpt": row["text"][:1200],
                "stale": age > max_age_hours,
                "confidence": "unverified_source_statement",
                "policy_revision": row["policy_revision"],
            }
        )
    return {
        "kind": "report",
        "version": VERSION,
        "as_of": now,
        "items": items,
        "status": "draft",
        "mode": "deterministic_extracts",
        "model_tokens": 0,
        "limitations": [
            "Statements are attributed excerpts, not independently verified facts.",
            "Pattern redaction is incomplete; human publication review required.",
        ],
    }


def opportunities(report_artifact, protocol, now):
    if report_artifact.get("kind") != "report":
        raise ValueError("report artifact required")
    observed_at = protocol["observed_at"]
    age = (instant(now) - instant(observed_at)).total_seconds() / 3600
    if age < 0 or age > 72:
        raise ValueError("protocol snapshot absent, future or stale")
    if (instant(now) - instant(report_artifact["as_of"])).total_seconds() > 72 * 3600:
        raise ValueError("report too old")
    citation = safe_url(protocol["citation"])
    candidates = []
    for capability in protocol["capabilities"]:
        workload = capability["workload"]
        # Input fields are approved structured protocol facts, not arbitrary source instructions.
        if workload not in {"video-transcoding", "text-to-image", "image-to-video", "audio-to-text", "llm"}:
            continue
        price = capability.get("price_wei_per_unit")
        if price is not None:
            price = str(amount(price))
        candidates.append(
            {
                "workload": workload,
                "hypothesis": f"Validate paying demand and capacity fit for {workload}",
                "capability_citation": citation,
                "observed_at": observed_at,
                "quoted_price_wei_per_unit": price,
                "unit": capability.get("unit", "unknown"),
                "price_status": "observed_quote_not_recommendation" if price else "unknown",
                "next_action": "Benchmark quality, p95 latency, throughput and unit cost; interview a buyer.",
                "success_metric": "retained paid workload fees net of subsidy",
                "confidence": "hypothesis_requires_validation",
            }
        )
    return {
        "kind": "opportunities",
        "version": VERSION,
        "as_of": now,
        "report_digest": digest(report_artifact),
        "protocol_digest": digest(protocol),
        "fixture": protocol.get("fixture", False),
        "candidates": candidates,
        "ecosystem_updates": [
            {"citation": i["citation"], "observed_at": i["observed_at"], "stale": i["stale"]}
            for i in report_artifact["items"]
        ],
        "ranking": "unranked_pending_demand_cost_and_capacity_evidence",
        "model_tokens": 0,
    }


def scenarios(opportunity_artifact, fund, now):
    if opportunity_artifact.get("kind") != "opportunities":
        raise ValueError("opportunity artifact required")
    if (instant(now) - instant(opportunity_artifact["as_of"])).total_seconds() > 72 * 3600:
        raise ValueError("opportunities too old")
    names = ("spend_none", "partial_yield", "yield_only", "partial_principal", "full_allocation")
    methods = [
        {"name": "milestone_bounty", "type": "conventional", "risk": "paying for work without repeat demand"},
        {
            "name": "matched_compute_credits",
            "type": "conventional",
            "risk": "wash traffic and subsidy dependence",
        },
        {
            "name": "retroactive_fee_growth_prize",
            "type": "creative",
            "risk": "attribution and sybil manipulation",
        },
        {
            "name": "buyer_backed_demand_challenge",
            "type": "creative",
            "risk": "buyer concentration and weak commitments",
        },
    ]
    identified = all(fund.get(k) is not None for k in ("currency", "as_of", "fund_id"))
    known = identified and fund.get("realized_yield_available") is not None
    caps = dict.fromkeys(names, None)
    caps["spend_none"] = "0"
    if identified:
        age = (instant(now) - instant(fund["as_of"])).total_seconds() / 3600
        if age < 0 or age > 24:
            raise ValueError("incentive fund snapshot stale or future")
        if fund.get("kind") != "incentive_fund":
            raise ValueError("treasury valuation is not an incentive budget")
    if known:
        realized_yield = amount(fund["realized_yield_available"])
        caps["yield_only"] = str(realized_yield)
        if fund.get("yield_fraction") is not None:
            fraction = amount(fund["yield_fraction"])
            if fraction > 1:
                raise ValueError("yield fraction exceeds one")
            caps["partial_yield"] = str(realized_yield * fraction)
        if fund.get("principal_available") is not None:
            principal = amount(fund["principal_available"])
            caps["full_allocation"] = str(realized_yield + principal)
            if fund.get("partial_fraction") is not None:
                fraction = amount(fund["partial_fraction"])
                if fraction > 1:
                    raise ValueError("fraction exceeds one")
                caps["partial_principal"] = str(realized_yield + principal * fraction)
    return {
        "kind": "scenarios",
        "version": VERSION,
        "as_of": now,
        "opportunity_digest": digest(opportunity_artifact),
        "fund_digest": digest(fund),
        "fund_status": "parameterized_unverified" if not known else "provided_snapshot_not_spend_authority",
        "potential_source": "micro_endowment_distributable_realized_yield",
        "pool_label": "Weave SPE (tentative owner clarification)",
        "projected_yield_included": False,
        "committed_funding": False,
        "currency": fund.get("currency"),
        "scenarios": [
            {
                "name": name,
                "maximum_hypothetical_allocation": caps[name],
                "expected_return": None,
                "execution_authorized": False,
                "principal_at_risk": name in ("partial_principal", "full_allocation"),
            }
            for name in names
        ],
        "methods": methods,
        "baseline": "spend_none",
        "methodology": "Pre-register hypothesis and matched control; stage small milestones; compare incremental net fees.",
        "metrics": [
            "incremental_fees_net_subsidy",
            "30_60_90_day_retained_buyers",
            "cost_per_retained_buyer",
            "concentration",
            "fraud_adjusted_paid_workload",
            "principal_drawdown",
        ],
        "assumptions": [
            "Available realized yield is net of reserves, commitments, fees and taxes.",
            "Principal is only hypothetically allocable; governance approval remains separate.",
            "No forecast yield, budget identity, causal lift or returns are inferred.",
        ],
        "measured_outcomes": None,
        "model_tokens": 0,
    }


def compare_outcome(*, treatment_fees, control_fees, subsidy, treatment_baseline, control_baseline):
    """Difference-in-differences diagnostic; matching/causality must be reviewed separately."""
    values = [
        Decimal(str(v)) for v in (treatment_fees, control_fees, subsidy, treatment_baseline, control_baseline)
    ]
    if any(not v.is_finite() or v < 0 for v in values):
        raise ValueError("nonnegative measured values required")
    t, c, s, tb, cb = values
    return {"incremental_net_fees": str((t - tb) - (c - cb) - s), "causal_claim": False}
