"""Tool functions for retrieving briefs, ads, comparisons, video segments, and creatives."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from allocator import DatasetStore, _check_secondary_limit, _round_2, _round_num


def _ms_to_mmss(ms: int) -> str:
    sec = ms // 1000
    m, s = divmod(sec, 60)
    return f"{m:02d}:{s:02d}"


class BriefIndex:
    """Indexes dataset/campaign_briefs/*.md by campaign_id."""

    def __init__(self, briefs_dir: str | Path):
        self.briefs: dict[str, str] = {}
        for p in sorted(Path(briefs_dir).glob("*.md")):
            text = p.read_text(encoding="utf-8")
            m = re.search(r"Campaign ID\*\*\s+`([^`]+)`", text)
            if m:
                self.briefs[m.group(1)] = text

    def get_brief(self, campaign_id: str) -> str:
        return self.briefs.get(campaign_id, "")


def get_ads(store: DatasetStore, campaign_id: str) -> list[dict[str, Any]]:
    rows = store.conn("ads.sqlite").execute(
        "SELECT * FROM ads WHERE campaign_id = ? ORDER BY ad_source, ad_id",
        (campaign_id,),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        mp = d.get("media_path") or ""
        d["media_files"] = [x.strip() for x in mp.splitlines() if x.strip()]
        out.append(d)
    return out


def inspect_creative(
    ad: dict[str, Any], media_analyses: dict[str, str] | None = None
) -> dict[str, Any]:
    media_analyses = media_analyses or {}
    files = ad.get("media_files") or []
    media_notes = {f: media_analyses[f] for f in files if f in media_analyses}
    return {
        "ad_id": ad["ad_id"],
        "ad_source": ad["ad_source"],
        "brand": ad["brand"],
        "ad_copy": ad.get("ad_copy") or "",
        "cta": ad.get("cta") or "",
        "media_files": files,
        "media_notes": media_notes,
    }


def get_video_segments(
    store: DatasetStore, delivery_ids: list[str], as_of: str
) -> list[dict[str, Any]]:
    if not delivery_ids:
        return []
    placeholders = ",".join("?" for _ in delivery_ids)
    sql = f"""
        SELECT * FROM video_segment_metrics
        WHERE delivery_id IN ({placeholders}) AND reported_on <= ?
        ORDER BY delivery_id, segment_start_ms
    """
    rows = store.conn("video_segment_metrics.sqlite").execute(
        sql, (*delivery_ids, as_of)
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["timestamp"] = f"{_ms_to_mmss(d['segment_start_ms'])}–{_ms_to_mmss(d['segment_end_ms'])}"
        out.append(d)
    return out


def get_comparisons(
    store: DatasetStore,
    delivery_ids: list[str],
    request: dict[str, Any],
) -> list[dict[str, Any]]:
    if not delivery_ids:
        return []
    as_of = request["as_of"]
    placeholders = ",".join("?" for _ in delivery_ids)
    comp_rows = store.conn("ab_tests.sqlite").execute(
        f"""
        SELECT DISTINCT comparison_id FROM ab_tests
        WHERE delivery_id IN ({placeholders}) AND reported_on <= ?
        ORDER BY comparison_id
        """,
        (*delivery_ids, as_of),
    ).fetchall()
    comp_ids = [r["comparison_id"] for r in comp_rows]
    if not comp_ids:
        return []

    c_ph = ",".join("?" for _ in comp_ids)
    all_arms = store.conn("ab_tests.sqlite").execute(
        f"""
        SELECT * FROM ab_tests
        WHERE comparison_id IN ({c_ph}) AND reported_on <= ?
        ORDER BY comparison_id, arm_id, delivery_id
        """,
        (*comp_ids, as_of),
    ).fetchall()

    arm_dids = sorted({r["delivery_id"] for r in all_arms})
    d_ph = ",".join("?" for _ in arm_dids)
    deliv_map = {
        r["delivery_id"]: dict(r)
        for r in store.conn("delivery_report.sqlite").execute(
            f"SELECT * FROM delivery_report WHERE delivery_id IN ({d_ph})", arm_dids
        ).fetchall()
    }
    outcome_map = store.get_latest_outcome_reports(
        arm_dids, request["success_event"], as_of
    )
    sec_map = store.get_latest_secondary_reports(
        arm_dids, request["secondary_metric"], as_of
    )

    by_comp: dict[str, dict[str, Any]] = {}
    for r in all_arms:
        cid = r["comparison_id"]
        aid = r["arm_id"]
        did = r["delivery_id"]
        if cid not in by_comp:
            by_comp[cid] = {
                "comparison_id": cid,
                "reported_on": r["reported_on"],
                "changed_element": r["changed_element"],
                "held_fixed": r["held_fixed"],
                "arms": {},
            }
        arms = by_comp[cid]["arms"]
        if aid not in arms:
            arms[aid] = {
                "arm_id": aid,
                "delivery_ids": [],
                "ad_ids": [],
                "spend_usd": 0.0,
                "outcomes": 0,
                "outcome_pending": False,
                "sec_num": 0,
                "sec_den": 0,
                "sec_pending": False,
                "report_ids": [],
            }
        arm = arms[aid]
        arm["delivery_ids"].append(did)
        drec = deliv_map.get(did)
        if drec:
            arm["spend_usd"] += float(drec["spend_usd"])
            if drec["ad_id"] not in arm["ad_ids"]:
                arm["ad_ids"].append(drec["ad_id"])
        orec = outcome_map.get(did)
        if orec is None or orec["count"] is None:
            arm["outcome_pending"] = True
        else:
            arm["outcomes"] += int(orec["count"])
            arm["report_ids"].append(orec["report_id"])
        srec = sec_map.get(did)
        if srec is None or srec["numerator"] is None or srec["denominator"] is None:
            arm["sec_pending"] = True
            if srec:
                arm["report_ids"].append(srec["report_id"])
        else:
            arm["sec_num"] += int(srec["numerator"])
            arm["sec_den"] += int(srec["denominator"])
            arm["report_ids"].append(srec["report_id"])

    objective = request["objective"]
    sec_op = request["secondary_operator"]
    sec_lim = float(request["secondary_limit_pct"])
    out_list: list[dict[str, Any]] = []
    for cid, comp in by_comp.items():
        arm_summaries = []
        for aid, arm in sorted(comp["arms"].items()):
            spend = _round_num(arm["spend_usd"])
            outcomes = None if arm["outcome_pending"] else arm["outcomes"]
            cpo = (
                _round_2(arm["spend_usd"] / arm["outcomes"])
                if (outcomes and outcomes > 0)
                else None
            )
            sec_pct = (
                _round_2(100.0 * arm["sec_num"] / arm["sec_den"])
                if (not arm["sec_pending"] and arm["sec_den"] > 0)
                else None
            )
            meets = _check_secondary_limit(sec_pct, sec_op, sec_lim)
            arm_summaries.append(
                {
                    "arm_id": aid,
                    "delivery_ids": arm["delivery_ids"],
                    "ad_ids": arm["ad_ids"],
                    "spend_usd": spend,
                    "outcomes": outcomes,
                    "cost_per_outcome_usd": cpo,
                    "secondary_pct": sec_pct,
                    "secondary_counts": f"{arm['sec_num']}/{arm['sec_den']}" if arm["sec_den"] > 0 else None,
                    "meets_limit": meets,
                    "report_ids": arm["report_ids"],
                }
            )
        out_list.append(
            {
                "comparison_id": cid,
                "reported_on": comp["reported_on"],
                "changed_element": comp["changed_element"],
                "held_fixed": comp["held_fixed"],
                "arms": arm_summaries,
            }
        )
    return out_list


def compute_test_feasibility(
    parsed_cond: dict[str, Any], unallocated_usd: float
) -> dict[str, Any] | None:
    cost_per_arm = parsed_cond.get("test_cost_per_arm")
    fee = parsed_cond.get("test_fee") or 0.0
    if cost_per_arm is None:
        return None
    est_cost = _round_num(2.0 * float(cost_per_arm) + float(fee))
    avail = _round_num(float(unallocated_usd))
    res: dict[str, Any] = {
        "estimated_cost_usd": est_cost,
        "available_for_test_usd": avail,
        "fits_budget": float(est_cost) <= float(avail) + 1e-9,
    }
    if parsed_cond.get("test_deadline"):
        res["test_deadline"] = parsed_cond["test_deadline"]
    return res


def build_case_facts(
    store: DatasetStore,
    briefs: BriefIndex,
    req: dict[str, Any],
    parsed_cond: dict[str, Any],
    alloc_res: dict[str, Any],
    media_analyses: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Assemble verified, compact case facts for the writer LLM."""
    all_deliveries = store.get_deliveries_for_scopes(
        [s["scope_id"] for s in alloc_res["scopes"]], req["as_of"]
    )
    delivery_ids = [d["delivery_id"] for d in all_deliveries]
    comparisons = get_comparisons(store, delivery_ids, req)
    video_segments = get_video_segments(store, delivery_ids, req["as_of"])
    ads = get_ads(store, req["campaign_id"])
    creatives = [inspect_creative(a, media_analyses) for a in ads]

    # Collect all valid source IDs for this case
    valid_ids = {req["case_id"], req["campaign_id"]}
    for s in alloc_res["scopes"]:
        valid_ids.add(s["scope_id"])
    for a in ads:
        valid_ids.add(a["ad_id"])
    for d in all_deliveries:
        valid_ids.add(d["delivery_id"])
    for lim in alloc_res["ad_limits_used"]:
        valid_ids.add(lim["limit_id"])
    for entry in alloc_res["pooled"].values():
        valid_ids.update(entry["report_ids"])
    for c in comparisons:
        valid_ids.add(c["comparison_id"])
        for arm in c["arms"]:
            valid_ids.update(arm["arm_id"])
            valid_ids.update(arm["delivery_ids"])
            valid_ids.update(arm["report_ids"])
    for vs in video_segments:
        valid_ids.add(vs["segment_report_id"])

    test_feasibility = compute_test_feasibility(
        parsed_cond, float(alloc_res["unallocated_budget_usd"])
    )

    return {
        "case_id": req["case_id"],
        "campaign_id": req["campaign_id"],
        "as_of": req["as_of"],
        "question": req["question"],
        "budget_usd": _round_num(float(req["budget_usd"])),
        "objective": req["objective"],
        "secondary_metric": req["secondary_metric"],
        "secondary_operator": req["secondary_operator"],
        "secondary_limit_pct": _round_num(float(req["secondary_limit_pct"])),
        "brief": briefs.get_brief(req["campaign_id"]),
        "parsed_conditions": parsed_cond,
        "scopes": [
            {
                "scope_id": s["scope_id"],
                "country": s["country"],
                "region": s["region"],
                "audience": s["audience"],
                "platform": s["platform"],
                "channel": s["channel"],
                "eligible": s["eligible"],
                "max_spend_usd": s["max_spend_usd"],
            }
            for s in alloc_res["scopes"]
        ],
        "allocations": alloc_res["allocations"],
        "unallocated_budget_usd": alloc_res["unallocated_budget_usd"],
        "decision_metrics": alloc_res["decision_metrics"],
        "ad_limits_used": [
            {
                "limit_id": l["limit_id"],
                "scope_id": l["scope_id"],
                "ad_id": l["ad_id"],
                "max_spend_usd": l["max_spend_usd"],
                "remaining_capacity": l["remaining_capacity"],
                "reason": l["reason"],
            }
            for l in alloc_res["ad_limits_used"]
        ],
        "comparisons": comparisons,
        "video_segments": video_segments,
        "creatives": creatives,
        "test_feasibility": test_feasibility,
        "valid_source_ids": sorted(valid_ids),
    }
