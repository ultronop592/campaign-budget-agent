"""Main entry point for the Campaign Budget Agent."""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
from typing import Any

from allocator import DatasetStore, allocate_case
from evaluation.main import generate_evaluation_report
from llm import GeminiClient
from parser import parse_requests
from tools import BriefIndex, build_case_facts
from usage import generate_usage_report
from verifier import verify_case
from writer import fallback_writer_output, write_case_retry, write_cases_batch

OUTPUT_COLUMNS = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]


def _compact_json(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def _build_baseline_evidence_refs(res: dict[str, Any], req: dict[str, Any]) -> list[dict[str, str]]:
    refs: list[dict[str, str]] = []
    seen: set[str] = set()

    def add(source_id: str, detail: str) -> None:
        if source_id and source_id not in seen:
            seen.add(source_id)
            refs.append({"source_id": source_id, "detail": detail})

    add(
        req["case_id"],
        f"Budget ${req['budget_usd']}, objective {req['objective']}, secondary {req['secondary_metric']} {req['secondary_operator']} {req['secondary_limit_pct']}% as of {req['as_of']}.",
    )
    for s in res["scopes"]:
        if s["eligible"] == 1:
            add(s["scope_id"], f"Eligible scope {s['country']}/{s.get('region') or ''} ({s['audience']}, {s['platform']}).")
    for lim in res["ad_limits_used"]:
        add(lim["limit_id"], lim["reason"])
    for a in res["allocations"]:
        sid = a["scope"]["scope_id"]
        aid = a["ad_variant_id"]
        entry = res["pooled"].get((sid, aid))
        if entry:
            for rid in entry["report_ids"]:
                add(rid, f"Report for {aid} in {sid} by {req['as_of']}.")
    return refs


def _build_baseline_rationale(res: dict[str, Any], req: dict[str, Any]) -> str:
    allocs = res["allocations"]
    unalloc = res["unallocated_budget_usd"]
    if not allocs:
        return (
            f"No eligible ads met {req['objective']} and {req['secondary_metric']} "
            f"{req['secondary_operator']} {req['secondary_limit_pct']}% by {req['as_of']}; "
            f"${unalloc} remains unallocated."
        )
    parts = [
        f"{a['ad_variant_id']} in {a['scope']['scope_id']} (${a['allocation_usd']})"
        for a in allocs
    ]
    return (
        f"Funded {', '.join(parts)} under {req['objective']} while meeting "
        f"{req['secondary_metric']} {req['secondary_operator']} {req['secondary_limit_pct']}% "
        f"as of {req['as_of']}; ${unalloc} unallocated."
    )


def validate_output_csv(csv_path: Path, requests_path: Path) -> tuple[bool, list[str]]:
    errors: list[str] = []
    with open(requests_path, encoding="utf-8") as f:
        expected_ids = [r["case_id"] for r in csv.DictReader(f)]

    with open(csv_path, encoding="utf-8", newline="") as f:
        reader = csv.reader(f)
        header = next(reader, None)
        if header != OUTPUT_COLUMNS:
            errors.append(f"Header mismatch: {header}")
            return False, errors
        rows = list(reader)

    if len(rows) != len(expected_ids):
        errors.append(f"Row count {len(rows)} != expected {len(expected_ids)}")

    seen_ids: list[str] = []
    json_cols = [1, 3, 4, 5, 6]
    for idx, row in enumerate(rows, start=1):
        if len(row) != len(OUTPUT_COLUMNS):
            errors.append(f"Row {idx} column count {len(row)} != {len(OUTPUT_COLUMNS)}")
            continue
        seen_ids.append(row[0])
        try:
            float(row[2])
        except ValueError:
            errors.append(f"Row {row[0]} invalid unallocated_budget_usd: {row[2]}")
        for col_idx in json_cols:
            try:
                parsed = json.loads(row[col_idx])
                if not isinstance(parsed, list):
                    errors.append(f"Row {row[0]} col {OUTPUT_COLUMNS[col_idx]} is not a JSON array")
            except json.JSONDecodeError as e:
                errors.append(f"Row {row[0]} col {OUTPUT_COLUMNS[col_idx]} invalid JSON: {e}")

    if seen_ids != expected_ids:
        errors.append("case_id sequence does not match marketing_requests.csv")

    raw_bytes = csv_path.read_bytes()
    if b"\r\n" in raw_bytes:
        errors.append("CRLF line endings detected; expected LF")

    return len(errors) == 0, errors


def _save_trace(traces_dir: Path, trace: dict[str, Any]) -> None:
    traces_dir.mkdir(parents=True, exist_ok=True)
    p = traces_dir / f"{trace['case_id']}.json"
    p.write_text(json.dumps(trace, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def run_pipeline(repo_root: Path, use_llm: bool = True, limit: int | None = None) -> None:
    dataset_dir = repo_root / "dataset"
    requests_path = dataset_dir / "marketing_requests.csv"
    output_path = repo_root / "output.csv"
    traces_dir = repo_root / "code" / "traces"

    store = DatasetStore(dataset_dir)
    briefs = BriefIndex(dataset_dir / "campaign_briefs")

    with open(requests_path, encoding="utf-8") as f:
        requests = list(csv.DictReader(f))
    if limit is not None:
        requests = requests[:limit]

    rows_out: list[list[Any]] = []

    if not use_llm:
        for req in requests:
            res = allocate_case(store, req)
            evidence_refs = _build_baseline_evidence_refs(res, req)
            rationale = _build_baseline_rationale(res, req)
            rows_out.append(
                [
                    req["case_id"],
                    _compact_json(res["allocations"]),
                    res["unallocated_budget_usd"],
                    _compact_json(res["decision_metrics"]),
                    "[]",
                    "[]",
                    _compact_json(evidence_refs),
                    rationale,
                ]
            )
    else:
        client = GeminiClient(repo_root)
        print(f"[main] Parsing {len(requests)} requests in batches of 10...")
        parsed_map = parse_requests(client, store, requests, batch_size=10)

        facts_list: list[dict[str, Any]] = []
        for req in requests:
            cid = req["case_id"]
            cond = parsed_map[cid]
            alloc_res = allocate_case(store, req, conditions=cond)
            facts = build_case_facts(store, briefs, req, cond, alloc_res)
            facts_list.append(facts)

        print(f"[main] Writing {len(facts_list)} cases in batches of 5...")
        written_map = write_cases_batch(client, facts_list, batch_size=5)

        pass_count = 0
        retry_count = 0
        for facts in facts_list:
            cid = facts["case_id"]
            wout = written_map[cid]
            steps = ["parse", "tools", "allocate", "write", "verify"]
            ok, errs = verify_case(facts, wout)
            retried = False
            if not ok:
                retried = True
                retry_count += 1
                steps.append("retry")
                wout = write_case_retry(client, facts, errs)
                ok, errs = verify_case(facts, wout)
                if not ok:
                    wout = fallback_writer_output(facts)
                    ok, errs = verify_case(facts, wout)
                    steps.append("fallback")

            if ok:
                pass_count += 1

            _save_trace(
                traces_dir,
                {
                    "case_id": cid,
                    "steps": steps,
                    "parsed_conditions": facts["parsed_conditions"],
                    "allocations": facts["allocations"],
                    "unallocated_budget_usd": facts["unallocated_budget_usd"],
                    "decision_metrics": facts["decision_metrics"],
                    "writer_output": wout,
                    "verifier_ok": ok,
                    "verifier_errors": errs,
                    "retried": retried,
                },
            )

            rows_out.append(
                [
                    cid,
                    _compact_json(facts["allocations"]),
                    facts["unallocated_budget_usd"],
                    _compact_json(facts["decision_metrics"]),
                    _compact_json(wout["creative_recommendations"]),
                    _compact_json(wout["comparisons"]),
                    _compact_json(wout["evidence_refs"]),
                    wout["rationale"],
                ]
            )

        client.close()
        print(f"[main] Verified: {pass_count}/{len(facts_list)} passed ({retry_count} retried)")

    store.close()

    with open(output_path, "w", encoding="utf-8", newline="\n") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(OUTPUT_COLUMNS)
        writer.writerows(rows_out)

    if use_llm:
        generate_evaluation_report(repo_root)
        generate_usage_report(repo_root, num_requests=len(requests))

    if limit is None:
        ok, errs = validate_output_csv(output_path, requests_path)
        if not ok:
            raise RuntimeError(f"Validation failed: {errs[:5]}")
        print(f"Wrote and validated {len(rows_out)} rows to {output_path}")
    else:
        print(f"Wrote {len(rows_out)} rows (limited run) to {output_path}")


def rerun_creative_cases(repo_root: Path) -> None:
    """Analyze client-ad media for wants_creative cases and rerun only those cases."""
    dataset_dir = repo_root / "dataset"
    requests_path = dataset_dir / "marketing_requests.csv"
    output_path = repo_root / "output.csv"
    traces_dir = repo_root / "code" / "traces"

    store = DatasetStore(dataset_dir)
    briefs = BriefIndex(dataset_dir / "campaign_briefs")
    client = GeminiClient(repo_root)
    # Use flash-lite for writer when rerunning creative cases to avoid 3.8-flash daily quota exhaustion
    client.model_writer = client.model_fast

    with open(requests_path, encoding="utf-8") as f:
        requests = list(csv.DictReader(f))
    req_by_id = {r["case_id"]: r for r in requests}

    traces: dict[str, dict[str, Any]] = {}
    affected_ids: list[str] = []
    unique_media: set[str] = set()

    for req in requests:
        cid = req["case_id"]
        tf = traces_dir / f"{cid}.json"
        tr = json.loads(tf.read_text(encoding="utf-8"))
        traces[cid] = tr
        if tr["parsed_conditions"].get("wants_creative"):
            camp_ads = store.conn("ads.sqlite").execute(
                "SELECT media_path FROM ads WHERE campaign_id = ? AND ad_source = 'campaign'",
                (req["campaign_id"],),
            ).fetchall()
            has_media = False
            for row in camp_ads:
                for mp in (row["media_path"] or "").splitlines():
                    mp = mp.strip()
                    if mp and (dataset_dir / mp).exists():
                        unique_media.add(mp)
                        has_media = True
            if has_media:
                affected_ids.append(cid)

    print(f"[media] Analyzing {len(unique_media)} unique client media files for {len(affected_ids)} cases...", flush=True)
    media_analyses: dict[str, str] = {}
    for idx, mp in enumerate(sorted(unique_media), start=1):
        media_analyses[mp] = client.analyze_media(mp, dataset_dir / mp)
        if idx % 15 == 0 or idx == len(unique_media):
            print(f"[media] {idx}/{len(unique_media)} files analyzed", flush=True)

    facts_list: list[dict[str, Any]] = []
    for cid in affected_ids:
        req = req_by_id[cid]
        tr = traces[cid]
        cond = tr["parsed_conditions"]
        alloc_res = allocate_case(store, req, conditions=cond)
        # Ensure allocations remain identical to original trace
        alloc_res["allocations"] = tr["allocations"]
        alloc_res["unallocated_budget_usd"] = tr["unallocated_budget_usd"]
        alloc_res["decision_metrics"] = tr["decision_metrics"]
        facts = build_case_facts(store, briefs, req, cond, alloc_res, media_analyses=media_analyses)
        facts_list.append(facts)

    print(f"[main] Re-writing {len(facts_list)} creative cases in batches of 5...", flush=True)
    written_map = write_cases_batch(client, facts_list, batch_size=5)

    pass_count = 0
    retry_count = 0
    for facts in facts_list:
        cid = facts["case_id"]
        wout = written_map[cid]
        steps = ["parse", "media", "tools", "allocate", "write", "verify"]
        ok, errs = verify_case(facts, wout)
        retried = False
        if not ok:
            retried = True
            retry_count += 1
            steps.append("retry")
            wout = write_case_retry(client, facts, errs)
            ok, errs = verify_case(facts, wout)
            if not ok:
                wout = fallback_writer_output(facts)
                ok, errs = verify_case(facts, wout)
                steps.append("fallback")
        if ok:
            pass_count += 1

        tr = {
            "case_id": cid,
            "steps": steps,
            "parsed_conditions": facts["parsed_conditions"],
            "allocations": facts["allocations"],
            "unallocated_budget_usd": facts["unallocated_budget_usd"],
            "decision_metrics": facts["decision_metrics"],
            "writer_output": wout,
            "verifier_ok": ok,
            "verifier_errors": errs,
            "retried": retried,
        }
        traces[cid] = tr
        _save_trace(traces_dir, tr)

    client.close()
    store.close()
    print(f"[main] Creative cases verified: {pass_count}/{len(facts_list)} passed ({retry_count} retried)", flush=True)

    rows_out: list[list[Any]] = []
    for req in requests:
        cid = req["case_id"]
        tr = traces[cid]
        wout = tr["writer_output"]
        rows_out.append(
            [
                cid,
                _compact_json(tr["allocations"]),
                tr["unallocated_budget_usd"],
                _compact_json(tr["decision_metrics"]),
                _compact_json(wout["creative_recommendations"]),
                _compact_json(wout["comparisons"]),
                _compact_json(wout["evidence_refs"]),
                wout["rationale"],
            ]
        )

    with open(output_path, "w", encoding="utf-8", newline="\n") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(OUTPUT_COLUMNS)
        writer.writerows(rows_out)

    generate_evaluation_report(repo_root)
    generate_usage_report(repo_root, num_requests=len(requests))
    ok, errs = validate_output_csv(output_path, requests_path)
    if not ok:
        raise RuntimeError(f"Validation failed: {errs[:5]}")
    print(f"Regenerated and validated {len(rows_out)} rows to {output_path}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Campaign Budget Agent")
    parser.add_argument("--no-llm", action="store_true", help="Run deterministic code-only baseline")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of cases")
    parser.add_argument("--rerun-creative", action="store_true", help="Analyze client media and rerun wants_creative cases")
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parent.parent
    if args.rerun_creative:
        rerun_creative_cases(repo_root)
    else:
        run_pipeline(repo_root, use_llm=not args.no_llm, limit=args.limit)


if __name__ == "__main__":
    main()
