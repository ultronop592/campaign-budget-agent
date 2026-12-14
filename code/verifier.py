"""Hard verification checks for evidence, reasoning, and allocation decisions."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def verify_case(
    facts: dict[str, Any],
    writer_out: dict[str, Any],
) -> tuple[bool, list[str]]:
    """Verify one case against evidence, reasoning, and decision rules."""
    errors: list[str] = []

    # (a) Evidence checks
    valid_ids = set(facts.get("valid_source_ids") or [])
    ev_refs = writer_out.get("evidence_refs") or []
    if not isinstance(ev_refs, list) or len(ev_refs) == 0:
        errors.append("evidence_refs is empty")
    else:
        for ref in ev_refs:
            if not isinstance(ref, dict) or not ref.get("source_id") or not ref.get("detail"):
                errors.append("evidence_ref missing source_id or detail")
                continue
            if ref["source_id"] not in valid_ids:
                errors.append(f"invalid evidence source_id: {ref['source_id']}")

    # (b) Reasoning checks
    rationale = writer_out.get("rationale") or ""
    if not isinstance(rationale, str) or len(rationale.strip()) < 10:
        errors.append("rationale is empty or too short")

    known_comp_ids = {c["comparison_id"] for c in (facts.get("comparisons") or [])}
    comps = writer_out.get("comparisons") or []
    if not isinstance(comps, list):
        errors.append("comparisons is not a list")
    else:
        for c in comps:
            if not isinstance(c, dict):
                errors.append("comparison entry is not an object")
                continue
            status = c.get("status")
            for k in ("arms", "varied", "held_fixed"):
                val = c.get(k)
                if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                    errors.append(f"comparison {k} must be list of strings")
            if status == "analyzed":
                if c.get("comparison_id") not in known_comp_ids:
                    errors.append(f"unknown analyzed comparison_id: {c.get('comparison_id')}")
                if not c.get("finding"):
                    errors.append("analyzed comparison missing finding")
            elif status == "proposed":
                if c.get("comparison_id") is not None:
                    errors.append("proposed comparison must have comparison_id=null")
                if not c.get("decision_rule"):
                    errors.append("proposed comparison missing decision_rule")
            else:
                errors.append(f"invalid comparison status: {status}")

    creatives = writer_out.get("creative_recommendations") or []
    if not isinstance(creatives, list):
        errors.append("creative_recommendations is not a list")
    else:
        for cr in creatives:
            if not isinstance(cr, dict) or "element" not in cr or "proposed_change" not in cr:
                errors.append("creative_recommendation missing element or proposed_change")

    # (c) Decision checks
    budget = float(facts["budget_usd"])
    allocs = facts.get("allocations") or []
    unalloc = float(facts["unallocated_budget_usd"])
    total_alloc = sum(float(a["allocation_usd"]) for a in allocs)
    if abs((total_alloc + unalloc) - budget) > 0.05:
        errors.append(f"budget mismatch: alloc {total_alloc} + unalloc {unalloc} != {budget}")

    scope_map = {s["scope_id"]: s for s in (facts.get("scopes") or [])}
    closed_scopes = set((facts.get("parsed_conditions") or {}).get("closed_scopes") or [])
    metrics_map = {
        (m["ad_variant_id"], m["scope"]["scope_id"]): m
        for m in (facts.get("decision_metrics") or [])
    }

    scope_spend: dict[str, float] = {}
    for a in allocs:
        sid = a["scope"]["scope_id"]
        aid = a["ad_variant_id"]
        amt = float(a["allocation_usd"])
        scope_spend[sid] = scope_spend.get(sid, 0.0) + amt

        sc = scope_map.get(sid)
        if sc is None or sc["eligible"] != 1 or sid in closed_scopes:
            errors.append(f"funded ineligible or closed scope {sid}")
        m = metrics_map.get((aid, sid))
        if m is None or m["secondary"]["meets_limit"] is not True:
            errors.append(f"funded ({aid}, {sid}) without passing secondary limit")

    for sid, spent in scope_spend.items():
        cap = scope_map.get(sid, {}).get("max_spend_usd")
        if cap is not None and spent > float(cap) + 0.05:
            errors.append(f"scope {sid} spend {spent} exceeds cap {cap}")

    return len(errors) == 0, errors


def _run_trap_tests() -> None:
    """Unit tests for traps: future report, pending rate, zero cap, closed scope."""
    from allocator import DatasetStore, allocate_case

    repo = Path(__file__).resolve().parent.parent
    store = DatasetStore(repo / "dataset")

    # 1. Closed scope trap: force all eligible scopes closed -> allocation must be []
    req = {
        "case_id": "case_01",
        "campaign_id": "campaign_03",
        "as_of": "2026-06-05",
        "budget_usd": "180.0",
        "objective": "cost_per_outcome",
        "success_event": "first_fulfilled_attributed_app_order",
        "outcome_value_usd": "",
        "incentive_cost_usd": "",
        "secondary_metric": "seven_day_uninstall_rate",
        "secondary_operator": "<=",
        "secondary_limit_pct": "10",
    }
    scopes = store.get_case_scopes("case_01")
    all_sids = [s["scope_id"] for s in scopes]
    res_closed = allocate_case(store, req, conditions={"closed_scopes": all_sids})
    assert res_closed["allocations"] == [], f"Closed scope trap failed: {res_closed['allocations']}"
    assert float(res_closed["unallocated_budget_usd"]) == 180.0

    # 2. Future report trap: set as_of before any deliveries/reports -> allocation must be []
    req_early = dict(req, as_of="2025-01-01")
    res_early = allocate_case(store, req_early)
    assert res_early["allocations"] == [], f"Future report trap failed: {res_early['allocations']}"

    # 3. Pending rate trap: case_01 has pending secondary in scope_29 for ad_12 -> must not fund ad_12 in scope_29
    res_c1 = allocate_case(store, req)
    funded_pairs = {(a["ad_variant_id"], a["scope"]["scope_id"]) for a in res_c1["allocations"]}
    assert ("ad_12", "scope_29") not in funded_pairs, "Pending rate trap failed: funded pending ad_12 in scope_29"

    # 4. Zero cap trap: verifier must catch a scope with max_spend_usd=0 if funded
    fake_facts = {
        "case_id": "test_case",
        "budget_usd": 100.0,
        "unallocated_budget_usd": 50.0,
        "allocations": [{"ad_variant_id": "ad_1", "scope": {"scope_id": "s_1"}, "allocation_usd": 50.0}],
        "scopes": [{"scope_id": "s_1", "eligible": 1, "max_spend_usd": 0.0}],
        "decision_metrics": [{"ad_variant_id": "ad_1", "scope": {"scope_id": "s_1"}, "secondary": {"meets_limit": True}}],
        "parsed_conditions": {"closed_scopes": []},
        "comparisons": [],
        "valid_source_ids": ["test_case"],
    }
    fake_out = {
        "evidence_refs": [{"source_id": "test_case", "detail": "test"}],
        "rationale": "Test rationale with enough characters.",
        "comparisons": [],
        "creative_recommendations": [],
    }
    ok, errs = verify_case(fake_facts, fake_out)
    assert not ok and any("exceeds cap" in e for e in errs), f"Zero cap trap failed: {errs}"

    store.close()
    print("All 4 verifier trap tests passed (closed_scope, future_report, pending_rate, zero_cap).")


if __name__ == "__main__":
    _run_trap_tests()
