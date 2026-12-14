"""Deterministic evidence aggregation, metric calculation, and budget allocation."""

from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path
from typing import Any


def _round_num(val: float) -> int | float:
    r = round(float(val), 2)
    if abs(r - round(r)) < 1e-9:
        return int(round(r))
    return r


def _round_2(val: float) -> float:
    return round(float(val), 2)


class DatasetStore:
    """Loads and caches read-only SQLite tables from dataset/."""

    def __init__(self, dataset_dir: str | Path):
        self.dataset_dir = Path(dataset_dir)
        self._conns: dict[str, sqlite3.Connection] = {}

    def conn(self, db_name: str) -> sqlite3.Connection:
        if db_name not in self._conns:
            path = self.dataset_dir / db_name
            c = sqlite3.connect(str(path))
            c.row_factory = sqlite3.Row
            self._conns[db_name] = c
        return self._conns[db_name]

    def close(self) -> None:
        for c in self._conns.values():
            c.close()
        self._conns.clear()

    def get_case_scopes(self, case_id: str) -> list[dict[str, Any]]:
        rows = self.conn("case_scopes.sqlite").execute(
            "SELECT * FROM case_scopes WHERE case_id = ? ORDER BY scope_id",
            (case_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_deliveries_for_scopes(
        self, scope_ids: list[str], as_of: str
    ) -> list[dict[str, Any]]:
        if not scope_ids:
            return []
        placeholders = ",".join("?" for _ in scope_ids)
        sql = f"""
            SELECT * FROM delivery_report
            WHERE scope_id IN ({placeholders}) AND delivery_date <= ?
            ORDER BY delivery_date, delivery_id
        """
        rows = self.conn("delivery_report.sqlite").execute(
            sql, (*scope_ids, as_of)
        ).fetchall()
        return [dict(r) for r in rows]

    def get_ads_map(self, ad_ids: list[str]) -> dict[str, dict[str, Any]]:
        if not ad_ids:
            return {}
        placeholders = ",".join("?" for _ in ad_ids)
        rows = self.conn("ads.sqlite").execute(
            f"SELECT * FROM ads WHERE ad_id IN ({placeholders})", ad_ids
        ).fetchall()
        return {r["ad_id"]: dict(r) for r in rows}

    def get_latest_outcome_reports(
        self, delivery_ids: list[str], event: str, as_of: str
    ) -> dict[str, dict[str, Any]]:
        if not delivery_ids:
            return {}
        placeholders = ",".join("?" for _ in delivery_ids)
        sql = f"""
            SELECT * FROM outcome_reports
            WHERE delivery_id IN ({placeholders})
              AND event = ?
              AND reported_on <= ?
            ORDER BY delivery_id, reported_on DESC, report_id DESC
        """
        rows = self.conn("outcome_reports.sqlite").execute(
            sql, (*delivery_ids, event, as_of)
        ).fetchall()
        latest: dict[str, dict[str, Any]] = {}
        for r in rows:
            did = r["delivery_id"]
            if did not in latest:
                latest[did] = dict(r)
        return latest

    def get_latest_secondary_reports(
        self, delivery_ids: list[str], metric: str, as_of: str
    ) -> dict[str, dict[str, Any]]:
        if not delivery_ids:
            return {}
        placeholders = ",".join("?" for _ in delivery_ids)
        sql = f"""
            SELECT * FROM secondary_reports
            WHERE delivery_id IN ({placeholders})
              AND metric = ?
              AND reported_on <= ?
            ORDER BY delivery_id, reported_on DESC, report_id DESC
        """
        rows = self.conn("secondary_reports.sqlite").execute(
            sql, (*delivery_ids, metric, as_of)
        ).fetchall()
        latest: dict[str, dict[str, Any]] = {}
        for r in rows:
            did = r["delivery_id"]
            if did not in latest:
                latest[did] = dict(r)
        return latest

    def get_latest_ad_limits(
        self, scope_ids: list[str], as_of: str
    ) -> dict[tuple[str, str], dict[str, Any]]:
        if not scope_ids:
            return {}
        placeholders = ",".join("?" for _ in scope_ids)
        sql = f"""
            SELECT * FROM ad_limits
            WHERE scope_id IN ({placeholders})
              AND effective_on <= ?
              AND reported_on <= ?
            ORDER BY scope_id, ad_id, reported_on DESC, effective_on DESC, limit_id DESC
        """
        rows = self.conn("ad_limits.sqlite").execute(
            sql, (*scope_ids, as_of, as_of)
        ).fetchall()
        latest: dict[tuple[str, str], dict[str, Any]] = {}
        for r in rows:
            key = (r["scope_id"], r["ad_id"])
            if key not in latest:
                latest[key] = dict(r)
        return latest


def _check_secondary_limit(
    value_pct: float | None, operator: str, limit_pct: float
) -> bool | None:
    if value_pct is None:
        return None
    if operator == "<=":
        return value_pct <= limit_pct + 1e-9
    if operator == ">=":
        return value_pct >= limit_pct - 1e-9
    if operator == "<":
        return value_pct < limit_pct
    if operator == ">":
        return value_pct > limit_pct
    return None


def allocate_case(
    store: DatasetStore,
    request: dict[str, Any],
    conditions: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute decision metrics and budget allocations for one marketing request."""
    conditions = conditions or {}
    case_id = request["case_id"]
    as_of = request["as_of"]
    budget_usd = float(request["budget_usd"])
    objective = request["objective"]
    success_event = request["success_event"]
    outcome_value_usd = (
        float(request["outcome_value_usd"])
        if request.get("outcome_value_usd") not in (None, "")
        else 0.0
    )
    incentive_cost_usd = (
        float(request["incentive_cost_usd"])
        if request.get("incentive_cost_usd") not in (None, "")
        else 0.0
    )
    secondary_metric = request["secondary_metric"]
    secondary_operator = request["secondary_operator"]
    secondary_limit_pct = float(request["secondary_limit_pct"])

    closed_scopes = set(conditions.get("closed_scopes") or [])
    min_outcomes = conditions.get("min_outcomes")
    unit_values = conditions.get("unit_values") or {}
    exclude_non_campaign = conditions.get("exclude_non_campaign", True)

    all_scopes = store.get_case_scopes(case_id)
    scope_by_id = {s["scope_id"]: s for s in all_scopes}
    eligible_scopes = [
        s
        for s in all_scopes
        if s["eligible"] == 1 and s["scope_id"] not in closed_scopes
    ]
    eligible_scope_ids = [s["scope_id"] for s in eligible_scopes]
    all_scope_ids = [s["scope_id"] for s in all_scopes]

    # Fetch deliveries across all case scopes (or eligible scopes)
    # Note: decision_metrics_json in samples covers eligible scopes with deliveries,
    # or does it cover ineligible scopes too? Let's check with eligible_scope_ids vs all_scope_ids.
    deliveries = store.get_deliveries_for_scopes(all_scope_ids, as_of)
    ad_ids = sorted({d["ad_id"] for d in deliveries})
    ads_map = store.get_ads_map(ad_ids)

    if exclude_non_campaign:
        deliveries = [
            d
            for d in deliveries
            if ads_map.get(d["ad_id"], {}).get("ad_source", "campaign") == "campaign"
        ]

    delivery_ids = [d["delivery_id"] for d in deliveries]
    outcome_reports = store.get_latest_outcome_reports(
        delivery_ids, success_event, as_of
    )
    secondary_reports = store.get_latest_secondary_reports(
        delivery_ids, secondary_metric, as_of
    )
    ad_limits = store.get_latest_ad_limits(all_scope_ids, as_of)

    # Pool per (scope_id, ad_id)
    pooled: dict[tuple[str, str], dict[str, Any]] = {}
    for d in deliveries:
        sid = d["scope_id"]
        aid = d["ad_id"]
        key = (sid, aid)
        if key not in pooled:
            pooled[key] = {
                "scope_id": sid,
                "ad_id": aid,
                "spend_usd": 0.0,
                "deliveries": [],
                "outcomes": 0,
                "outcome_missing": False,
                "outcome_pending": False,
                "sec_num": 0,
                "sec_den": 0,
                "sec_missing": False,
                "sec_pending": False,
                "report_ids": [],
            }
        entry = pooled[key]
        entry["spend_usd"] += float(d["spend_usd"])
        entry["deliveries"].append(d["delivery_id"])

        orec = outcome_reports.get(d["delivery_id"])
        if orec is None:
            entry["outcome_missing"] = True
        elif orec["count"] is None:
            entry["outcome_pending"] = True
        else:
            entry["outcomes"] += int(orec["count"])
            entry["report_ids"].append(orec["report_id"])

        srec = secondary_reports.get(d["delivery_id"])
        if srec is None:
            entry["sec_missing"] = True
        elif srec["numerator"] is None or srec["denominator"] is None:
            entry["sec_pending"] = True
            entry["report_ids"].append(srec["report_id"])
        else:
            entry["sec_num"] += int(srec["numerator"])
            entry["sec_den"] += int(srec["denominator"])
            entry["report_ids"].append(srec["report_id"])

    decision_metrics: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []

    for (sid, aid), entry in sorted(pooled.items()):
        scope = scope_by_id[sid]
        spend = entry["spend_usd"]
        outcomes = entry["outcomes"]

        # Determine primary status & value
        if entry["outcome_pending"]:
            p_status = "pending"
            p_val = None
        elif entry["outcome_missing"]:
            p_status = "unavailable"
            p_val = None
        else:
            p_status = "confirmed"
            if objective == "cost_per_outcome":
                if outcomes > 0:
                    p_val = _round_2(spend / outcomes)
                else:
                    p_status = "unavailable"
                    p_val = None
            elif objective == "max_confirmed_outcomes":
                p_val = int(outcomes)
            elif objective == "net_value":
                uv = float(unit_values.get(aid, outcome_value_usd))
                net_v = outcomes * (uv - incentive_cost_usd) - spend
                p_val = _round_2(net_v)
            else:
                p_val = _round_2(spend / outcomes) if outcomes > 0 else None

        p_unit = "count" if objective == "max_confirmed_outcomes" else "USD"

        # Determine secondary status & value
        if entry["sec_pending"]:
            s_status = "pending"
            s_val = None
            meets_limit = None
        elif entry["sec_missing"] or entry["sec_den"] == 0:
            s_status = "unavailable" if entry["sec_missing"] or entry["sec_den"] == 0 else "pending"
            s_val = None
            meets_limit = None
        else:
            s_status = "confirmed"
            s_val = _round_2(100.0 * entry["sec_num"] / entry["sec_den"])
            meets_limit = _check_secondary_limit(
                s_val, secondary_operator, secondary_limit_pct
            )

        metric_row = {
            "ad_variant_id": aid,
            "scope": {"scope_id": sid},
            "spend_usd": _round_num(spend),
            "qualifying_outcomes": outcomes if not (entry["outcome_pending"] or entry["outcome_missing"]) else None,
            "primary": {
                "name": objective,
                "value": p_val,
                "unit": p_unit,
                "status": p_status,
            },
            "secondary": {
                "name": secondary_metric,
                "value": s_val,
                "unit": "percent",
                "status": s_status,
                "operator": secondary_operator,
                "limit": _round_num(secondary_limit_pct),
                "meets_limit": meets_limit,
            },
        }

        # Only include eligible scopes or all scopes? Let's check!
        if scope["eligible"] == 1:
            decision_metrics.append(metric_row)

        # Check funding eligibility
        if scope["eligible"] != 1 or sid in closed_scopes:
            continue
        if p_status != "confirmed" or s_status != "confirmed" or meets_limit is not True:
            continue
        if min_outcomes is not None and outcomes < int(min_outcomes):
            continue
        if outcomes <= 0:
            continue

        cpo = spend / outcomes
        if objective == "cost_per_outcome":
            rank_key = (cpo, -outcomes, sid, aid)
        elif objective == "max_confirmed_outcomes":
            rank_key = (cpo, -outcomes, sid, aid)
        elif objective == "net_value":
            uv = float(unit_values.get(aid, outcome_value_usd))
            net_v = outcomes * (uv - incentive_cost_usd) - spend
            if net_v <= 0 or spend <= 0:
                continue
            net_per_dollar = net_v / spend
            rank_key = (-net_per_dollar, cpo, sid, aid)
        else:
            rank_key = (cpo, sid, aid)

        candidates.append(
            {
                "scope_id": sid,
                "ad_id": aid,
                "cpo": cpo,
                "spend": spend,
                "outcomes": outcomes,
                "rank_key": rank_key,
                "limit": ad_limits.get((sid, aid)),
                "report_ids": entry["report_ids"],
                "deliveries": entry["deliveries"],
            }
        )

    candidates.sort(key=lambda x: x["rank_key"])

    budget_left = budget_usd
    scope_cap_left: dict[str, float] = {}
    for s in eligible_scopes:
        cap = s["max_spend_usd"]
        scope_cap_left[s["scope_id"]] = float(cap) if cap is not None else float("inf")

    allocations: list[dict[str, Any]] = []
    limits_used: list[dict[str, Any]] = []

    for c in candidates:
        if budget_left <= 1e-9:
            break
        sid = c["scope_id"]
        aid = c["ad_id"]
        cap_rem = scope_cap_left.get(sid, 0.0)
        if cap_rem <= 1e-9:
            continue

        ad_cap = float("inf")
        lim = c["limit"]
        if lim is not None:
            limits_used.append(lim)
            if lim["max_spend_usd"] is not None:
                ad_cap = min(ad_cap, float(lim["max_spend_usd"]))
            if lim["remaining_capacity"] is not None:
                ad_cap = min(ad_cap, float(lim["remaining_capacity"]) * c["cpo"])

        amount = min(budget_left, cap_rem, ad_cap)
        amount = _round_num(amount)
        if amount <= 0:
            continue

        allocations.append(
            {
                "ad_variant_id": aid,
                "scope": {"scope_id": sid},
                "allocation_usd": amount,
            }
        )
        budget_left -= float(amount)
        scope_cap_left[sid] = cap_rem - float(amount)

    unallocated = _round_num(max(0.0, budget_left))
    return {
        "case_id": case_id,
        "allocations": allocations,
        "unallocated_budget_usd": unallocated,
        "decision_metrics": decision_metrics,
        "scopes": all_scopes,
        "ad_limits_used": limits_used,
        "pooled": pooled,
    }


def verify_samples(dataset_dir: str | Path) -> tuple[int, int, int, int]:
    ds = Path(dataset_dir)
    store = DatasetStore(ds)
    with open(ds / "sample_marketing_requests.csv", encoding="utf-8") as f:
        reqs = list(csv.DictReader(f))
    with open(ds / "sample_output.csv", encoding="utf-8") as f:
        expected = {r["case_id"]: r for r in csv.DictReader(f)}

    alloc_ok = 0
    metric_ok = 0
    metric_total = 0

    for req in reqs:
        cid = req["case_id"]
        exp = expected[cid]
        res = allocate_case(store, req)

        exp_alloc = json.loads(exp["allocations_json"])
        got_alloc = res["allocations"]
        exp_unalloc = float(exp["unallocated_budget_usd"])
        got_unalloc = float(res["unallocated_budget_usd"])

        # Compare allocations as sets/maps of (ad_variant_id, scope_id) -> rounded amount
        exp_map = {
            (a["ad_variant_id"], a["scope"]["scope_id"]): round(float(a["allocation_usd"]), 2)
            for a in exp_alloc
        }
        got_map = {
            (a["ad_variant_id"], a["scope"]["scope_id"]): round(float(a["allocation_usd"]), 2)
            for a in got_alloc
        }
        if exp_map == got_map and abs(exp_unalloc - got_unalloc) < 0.05:
            alloc_ok += 1
        else:
            print(f"[ALLOC MISMATCH] {cid}: got={got_map} unalloc={got_unalloc} | exp={exp_map} unalloc={exp_unalloc}")

        exp_metrics = json.loads(exp["decision_metrics_json"])
        metric_total += len(exp_metrics)
        got_m_map = {
            (m["ad_variant_id"], m["scope"]["scope_id"]): m
            for m in res["decision_metrics"]
        }
        for em in exp_metrics:
            k = (em["ad_variant_id"], em["scope"]["scope_id"])
            gm = got_m_map.get(k)
            if gm is None:
                print(f"[METRIC MISSING] {cid} {k}")
                continue
            p_match = (
                gm["primary"]["status"] == em["primary"]["status"]
                and gm["primary"]["value"] == em["primary"]["value"]
            )
            s_match = (
                gm["secondary"]["status"] == em["secondary"]["status"]
                and gm["secondary"]["value"] == em["secondary"]["value"]
                and gm["secondary"]["meets_limit"] == em["secondary"]["meets_limit"]
            )
            if p_match and s_match:
                metric_ok += 1
            else:
                print(f"[METRIC MISMATCH] {cid} {k}: got={gm} | exp={em}")

    store.close()
    return alloc_ok, len(reqs), metric_ok, metric_total


if __name__ == "__main__":
    root = Path(__file__).resolve().parent.parent
    a_ok, a_tot, m_ok, m_tot = verify_samples(root / "dataset")
    print(f"Sample allocations: {a_ok}/{a_tot}")
    print(f"Sample metric rows: {m_ok}/{m_tot}")
