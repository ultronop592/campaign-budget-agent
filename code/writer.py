"""Writer module: generates creative recommendations, comparisons, evidence refs, and rationale."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from llm import GeminiClient


WRITER_INSTRUCTIONS = """You are writing the final JSON fields for marketing budget allocation cases from VERIFIED FACTS ONLY.
Strict rules:
1. NEVER invent or alter numbers, IDs, allocations, or metrics. Every number and ID you cite must appear in the case's facts.
2. creative_recommendations: array of {"ad_variant_id": str|null, "element": str, "proposed_change": str, "reference": str|null}. Include only if the question asks for creative advice/edits or video segments/creatives suggest a concrete test; otherwise []. When citing visual/audio details from facts.creatives[].media_notes, cite ONLY details actually observed in media_notes.
3. comparisons: array of objects.
   - For each completed comparison in facts.comparisons, output:
     {"status":"analyzed","comparison_id":..., "arms":[...], "varied":[...], "held_fixed":[...], "finding": "..."}
   - If facts.parsed_conditions.wants_test is true (or a follow-up test is clearly requested), also include a proposed test:
     {"status":"proposed","comparison_id":null,"arms":[...],"varied":[...],"held_fixed":[...],"decision_rule":"..."}
     If facts.test_feasibility is non-null, include its exact estimated_cost_usd, available_for_test_usd, fits_budget (and fits_deadline if a test_deadline is given and you can assess it from facts).
4. evidence_refs: REQUIRED non-empty array (at least 1-4 items) of {"source_id": str, "detail": str} using ONLY exact IDs from facts.valid_source_ids (such as scope_id, limit_id, comparison_id, ad_id, or case_id).
5. rationale: concise 2-4 sentence explanation of the allocations, unallocated budget, secondary limit checks, and any requested answer.
Return a JSON array of objects, one per case_id:
[{"case_id":"...","creative_recommendations":[...],"comparisons":[...],"evidence_refs":[...],"rationale":"..."}]
"""


def _write_one_batch(
    client: GeminiClient, batch: list[dict[str, Any]], idx: int
) -> dict[str, dict[str, Any]]:
    prompt = (
        f"{WRITER_INSTRUCTIONS}\n\nCASES:\n"
        f"{json.dumps(batch, separators=(',', ':'), ensure_ascii=False)}"
    )
    try:
        out = client.generate_json(
            prompt=prompt,
            model=client.model_writer,
            stage="writer",
            temperature=0.0,
            thinking_budget=0,
        )
        if isinstance(out, list):
            by_id = {str(x.get("case_id")): x for x in out if isinstance(x, dict)}
        else:
            by_id = {}
    except Exception as e:
        print(f"[writer] batch {idx} failed: {e}")
        by_id = {}

    res: dict[str, dict[str, Any]] = {}
    for f in batch:
        cid = f["case_id"]
        if cid in by_id:
            res[cid] = _normalize_writer_output(by_id[cid])
        else:
            res[cid] = fallback_writer_output(f)
    return res


def write_cases_batch(
    client: GeminiClient,
    facts_list: list[dict[str, Any]],
    batch_size: int = 5,
    max_workers: int = 2,
) -> dict[str, dict[str, Any]]:
    """Generate writer outputs in batches of 5 using MODEL_WRITER."""
    batches = [facts_list[i : i + batch_size] for i in range(0, len(facts_list), batch_size)]
    results: dict[str, dict[str, Any]] = {}
    done = 0
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [pool.submit(_write_one_batch, client, b, i) for i, b in enumerate(batches)]
        for fut in as_completed(futs):
            results.update(fut.result())
            done += 1
            if done % 10 == 0 or done == len(batches):
                print(f"[writer] {done}/{len(batches)} batches complete", flush=True)
    return results


def write_case_retry(
    client: GeminiClient,
    facts: dict[str, Any],
    errors: list[str],
) -> dict[str, Any]:
    """Retry a single case with verifier feedback."""
    prompt = (
        f"{WRITER_INSTRUCTIONS}\n\n"
        f"Your previous output failed verification with these errors: {errors}\n"
        f"Fix ONLY those issues and return a 1-element JSON array for {facts['case_id']}.\n\n"
        f"CASE:\n{json.dumps([facts], separators=(',', ':'), ensure_ascii=False)}"
    )
    try:
        out = client.generate_json(
            prompt=prompt,
            model=client.model_writer,
            stage="writer_retry",
            temperature=0.0,
            thinking_budget=0,
        )
        if isinstance(out, list) and out and isinstance(out[0], dict):
            return _normalize_writer_output(out[0])
    except Exception as e:
        print(f"[writer_retry] {facts['case_id']} failed: {e}")
    return fallback_writer_output(facts)


def _normalize_writer_output(obj: dict[str, Any]) -> dict[str, Any]:
    return {
        "creative_recommendations": obj.get("creative_recommendations") if isinstance(obj.get("creative_recommendations"), list) else [],
        "comparisons": obj.get("comparisons") if isinstance(obj.get("comparisons"), list) else [],
        "evidence_refs": obj.get("evidence_refs") if isinstance(obj.get("evidence_refs"), list) else [],
        "rationale": str(obj.get("rationale") or "").strip(),
    }


def fallback_writer_output(facts: dict[str, Any]) -> dict[str, Any]:
    """Deterministic fallback if Gemini fails."""
    refs = [
        {"source_id": facts["case_id"], "detail": f"Budget ${facts['budget_usd']}, objective {facts['objective']} as of {facts['as_of']}."}
    ]
    for a in facts["allocations"]:
        refs.append({"source_id": a["scope"]["scope_id"], "detail": f"Funded {a['ad_variant_id']} (${a['allocation_usd']})."})
    for l in facts["ad_limits_used"]:
        refs.append({"source_id": l["limit_id"], "detail": l["reason"]})

    if facts["allocations"]:
        parts = [f"{a['ad_variant_id']} in {a['scope']['scope_id']} (${a['allocation_usd']})" for a in facts["allocations"]]
        rat = f"Funded {', '.join(parts)} under {facts['objective']} meeting {facts['secondary_metric']} {facts['secondary_operator']} {facts['secondary_limit_pct']}%; ${facts['unallocated_budget_usd']} unallocated."
    else:
        rat = f"No eligible ads met {facts['objective']} and {facts['secondary_metric']} {facts['secondary_operator']} {facts['secondary_limit_pct']}% by {facts['as_of']}; ${facts['unallocated_budget_usd']} unallocated."

    return {
        "creative_recommendations": [],
        "comparisons": [],
        "evidence_refs": refs,
        "rationale": rat,
    }
