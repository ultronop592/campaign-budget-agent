"""Evaluate all scored cases from code/traces/ and write evaluation/evaluation.md."""

from __future__ import annotations

import json
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from allocator import verify_samples


def generate_evaluation_report(repo_root: Path) -> Path:
    traces_dir = repo_root / "code" / "traces"
    out_path = repo_root / "code" / "evaluation" / "evaluation.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    trace_files = sorted(traces_dir.glob("*.json"))
    passed = 0
    failed = 0
    rows: list[str] = []

    for tf in trace_files:
        tr = json.loads(tf.read_text(encoding="utf-8"))
        cid = tr["case_id"]
        ok = bool(tr.get("verifier_ok", False))
        errs = tr.get("verifier_errors") or []
        steps = ", ".join(tr.get("steps") or ["parse", "allocate", "write", "verify"])
        if ok:
            passed += 1
            verdict = "PASS"
            reason = "All evidence, reasoning, and budget/limit checks passed."
        else:
            failed += 1
            verdict = "FAIL"
            reason = "; ".join(errs) if errs else "Verification failed."
        rows.append(f"{cid} | {verdict} | {reason} | {steps}")

    a_ok, a_tot, m_ok, m_tot = verify_samples(repo_root / "dataset")

    header = [
        "# Evaluation Report",
        "",
        f"- **Sample Allocations Match**: {a_ok}/{a_tot}",
        f"- **Sample Metric Rows Match**: {m_ok}/{m_tot}",
        f"- **Scored Cases Evaluated**: {len(trace_files)}",
        f"- **PASS**: {passed}",
        f"- **FAIL**: {failed}",
        "",
        "## Per-Case Verdicts",
        "",
        "case_id | verdict | reason | steps",
        "--- | --- | --- | ---",
    ]
    out_path.write_text("\n".join(header + rows) + "\n", encoding="utf-8")
    return out_path


if __name__ == "__main__":
    root = Path(__file__).resolve().parent.parent.parent
    p = generate_evaluation_report(root)
    print(f"Wrote evaluation report to {p}")
