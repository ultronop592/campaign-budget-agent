"""Question parser: extracts structured conditions from marketing_requests in batches of 10."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from allocator import DatasetStore
from llm import GeminiClient

DEFAULT_PARSED = {
    "closed_scopes": [],
    "min_outcomes": None,
    "unit_values": {},
    "wants_creative": False,
    "wants_test": False,
    "test_cost_per_arm": None,
    "test_fee": None,
    "test_deadline": None,
    "wants_forecast": False,
    "reference_delivery_ids": [],
    "other_conditions": [],
}


def _default_for(case_id: str) -> dict[str, Any]:
    d = dict(DEFAULT_PARSED)
    d["case_id"] = case_id
    return d


def _normalize_parsed(item: dict[str, Any], valid_scope_ids: set[str]) -> dict[str, Any]:
    cid = str(item.get("case_id", ""))
    closed = [
        str(s) for s in (item.get("closed_scopes") or []) if str(s) in valid_scope_ids
    ]
    min_out = item.get("min_outcomes")
    try:
        min_out = int(min_out) if min_out is not None else None
    except (TypeError, ValueError):
        min_out = None

    uv_raw = item.get("unit_values") or {}
    unit_values: dict[str, float] = {}
    if isinstance(uv_raw, dict):
        for k, v in uv_raw.items():
            try:
                unit_values[str(k)] = float(v)
            except (TypeError, ValueError):
                pass

    def _to_float(val: Any) -> float | None:
        if val is None or val == "":
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    return {
        "case_id": cid,
        "closed_scopes": closed,
        "min_outcomes": min_out,
        "unit_values": unit_values,
        "wants_creative": bool(item.get("wants_creative", False)),
        "wants_test": bool(item.get("wants_test", False)),
        "test_cost_per_arm": _to_float(item.get("test_cost_per_arm")),
        "test_fee": _to_float(item.get("test_fee")),
        "test_deadline": item.get("test_deadline") or None,
        "wants_forecast": bool(item.get("wants_forecast", False)),
        "reference_delivery_ids": [str(x) for x in (item.get("reference_delivery_ids") or [])],
        "other_conditions": [str(x) for x in (item.get("other_conditions") or [])],
    }


def _parse_one_batch(
    client: GeminiClient,
    payload: list[dict[str, Any]],
    valid_scopes_by_case: dict[str, set[str]],
    idx: int,
) -> dict[str, dict[str, Any]]:
    prompt = (
        "Extract structured constraints from each marketing request below.\n"
        "Rules:\n"
        "- Only put a scope_id in closed_scopes if the question explicitly states that market/scope/slot is closed, paused, unavailable, or cannot be booked.\n"
        "- Only populate unit_values if the question states a specific USD unit value per ad_id published on or before as_of.\n"
        "- Extract wants_creative (true if asking for creative advice, edit, or new creative), wants_test (true if asking to propose/design an A/B test), test_cost_per_arm, test_fee, test_deadline (YYYY-MM-DD), wants_forecast, min_outcomes, reference_delivery_ids, other_conditions.\n"
        "- Return a JSON array of objects, one per case_id, in the same order.\n\n"
        f"INPUT:\n{json.dumps(payload, separators=(',', ':'), ensure_ascii=False)}"
    )

    try:
        parsed_list = client.generate_json(
            prompt=prompt,
            model=client.model_fast,
            stage="parser",
            temperature=0.0,
            thinking_budget=None,
        )
        if isinstance(parsed_list, list):
            by_id = {str(x.get("case_id")): x for x in parsed_list if isinstance(x, dict)}
        else:
            by_id = {}
    except Exception as e:
        print(f"[parser] batch {idx} failed: {e}")
        by_id = {}

    out: dict[str, dict[str, Any]] = {}
    for item in payload:
        cid = item["case_id"]
        if cid in by_id:
            out[cid] = _normalize_parsed(by_id[cid], valid_scopes_by_case[cid])
        else:
            out[cid] = _default_for(cid)
    return out


def parse_requests(
    client: GeminiClient,
    store: DatasetStore,
    requests: list[dict[str, Any]],
    batch_size: int = 10,
    max_workers: int = 4,
) -> dict[str, dict[str, Any]]:
    """Parse all requests in batches of 10 using MODEL_FAST. Returns {case_id: conditions}."""
    batches: list[tuple[list[dict[str, Any]], dict[str, set[str]]]] = []
    for i in range(0, len(requests), batch_size):
        batch = requests[i : i + batch_size]
        payload = []
        valid_scopes_by_case: dict[str, set[str]] = {}
        for req in batch:
            cid = req["case_id"]
            scopes = store.get_case_scopes(cid)
            valid_scopes_by_case[cid] = {s["scope_id"] for s in scopes}
            compact_scopes = [
                {
                    "scope_id": s["scope_id"],
                    "country": s["country"],
                    "region": s["region"],
                    "audience": s["audience"],
                    "platform": s["platform"],
                    "channel": s["channel"],
                    "eligible": s["eligible"],
                }
                for s in scopes
            ]
            payload.append(
                {
                    "case_id": cid,
                    "as_of": req["as_of"],
                    "objective": req["objective"],
                    "question": req["question"],
                    "scopes": compact_scopes,
                }
            )
        batches.append((payload, valid_scopes_by_case))

    results: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [
            pool.submit(_parse_one_batch, client, p, v, i)
            for i, (p, v) in enumerate(batches)
        ]
        for fut in as_completed(futs):
            results.update(fut.result())

    return results
