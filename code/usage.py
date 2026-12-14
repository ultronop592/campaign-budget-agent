"""Generate evaluation/usage_report.md from code/.cache/token_usage.jsonl."""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

# List prices per 1M tokens (USD) per PRD.md
PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "gemini-3.8-flash": (0.75, 3.75),
    "gemini-3.5-flash-lite": (0.30, 2.50),
}


def _price_for(model: str) -> tuple[float, float]:
    for key, rates in PRICING_PER_1M.items():
        if key in model:
            return rates
    return (0.75, 3.75)


def generate_usage_report(repo_root: Path, num_requests: int = 500) -> Path:
    usage_path = repo_root / "code" / ".cache" / "token_usage.jsonl"
    out_path = repo_root / "code" / "evaluation" / "usage_report.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    by_model: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"calls": 0, "input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0}
    )

    if usage_path.exists():
        for line in usage_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            if rec.get("cached"):
                continue
            m = rec["model"]
            by_model[m]["calls"] += 1
            by_model[m]["input_tokens"] += int(rec.get("input_tokens", 0))
            by_model[m]["output_tokens"] += int(rec.get("output_tokens", 0))
            by_model[m]["thinking_tokens"] += int(rec.get("thinking_tokens", 0))

    total_calls = 0
    total_in = 0
    total_out = 0
    total_cost = 0.0

    lines = [
        "# Token Usage and Cost Report",
        "",
        f"- **Provider**: Google (`google-genai`)",
        f"- **Scored Requests**: {num_requests}",
        "",
        "## Per-Model Breakdown",
        "",
        "| Model | Calls | Input Tokens | Output Tokens (incl. thinking) | Thinking Tokens | Total Tokens | Est. Cost (USD) |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]

    for model in sorted(by_model):
        d = by_model[model]
        in_r, out_r = _price_for(model)
        cost = (d["input_tokens"] / 1_000_000.0) * in_r + (d["output_tokens"] / 1_000_000.0) * out_r
        tot = d["input_tokens"] + d["output_tokens"]
        total_calls += d["calls"]
        total_in += d["input_tokens"]
        total_out += d["output_tokens"]
        total_cost += cost
        lines.append(
            f"| `{model}` | {d['calls']} | {d['input_tokens']:,} | {d['output_tokens']:,} | {d['thinking_tokens']:,} | {tot:,} | ${cost:.4f} |"
        )

    grand_tokens = total_in + total_out
    avg_tokens = grand_tokens / max(1, num_requests)
    avg_cost = total_cost / max(1, num_requests)

    lines.extend(
        [
            "",
            "## Overall Totals",
            "",
            f"- **Total Model Calls**: {total_calls}",
            f"- **Total Input Tokens**: {total_in:,}",
            f"- **Total Output Tokens (incl. thinking)**: {total_out:,}",
            f"- **Total Tokens**: {grand_tokens:,}",
            f"- **Average Tokens per Request**: {avg_tokens:,.1f}",
            f"- **Estimated Total Cost**: ${total_cost:.4f}",
            f"- **Estimated Cost per Request**: ${avg_cost:.6f}",
            "",
        ]
    )

    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path


if __name__ == "__main__":
    root = Path(__file__).resolve().parent.parent
    p = generate_usage_report(root)
    print(f"Wrote usage report to {p}")
