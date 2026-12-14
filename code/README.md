# Campaign Budget Agent (`code/`)

Automated marketing budget allocation, comparison analysis, creative recommendation, and verification pipeline for the HackerRank Orchestrate December 2026 challenge.

## Setup

1. Python 3.10+ (tested on Python 3.14.0).
2. Install dependencies:
   ```bash
   pip install -r code/requirements.txt
   ```
3. Copy `.env.example` to `.env` at the repository root (or export environment variables) and set `GEMINI_API_KEY`:
   ```bash
   cp code/.env.example .env
   ```
   Configurable models:
   - `MODEL_FAST` (default: `gemini-3.5-flash-lite`)
   - `MODEL_WRITER` (default: `gemini-3.8-flash`)

## Reproduce `output.csv`

Run from the repository root (where `dataset/` lives):

```bash
python code/main.py
```

This single command:
1. Parses all 500 requests in batches of 10 (`parser.py` via `MODEL_FAST`).
2. Computes deterministic metrics and allocations (`allocator.py`), respecting `as_of` cutoffs, eligible/non-closed scopes, secondary metric limits, scope caps, and ad limits.
3. Retrieves campaign briefs, ads, video segment metrics, and completed A/B comparisons (`tools.py`).
4. Generates creative recommendations, comparison findings/proposals, evidence references, and rationales in batches of 5 (`writer.py` via `MODEL_WRITER`).
5. Verifies every case (`verifier.py`), retrying once on failure and falling back deterministically if needed.
6. Writes `output.csv` (UTF-8, LF, compact JSON), per-case traces in `code/traces/`, `code/evaluation/evaluation.md`, and `code/evaluation/usage_report.md`.

Deterministic code-only baseline (no LLM):
```bash
python code/main.py --no-llm
```

Self-tests:
```bash
python code/allocator.py
python code/verifier.py
```

## How Comparisons Are Used

`tools.get_comparisons` queries `ab_tests.sqlite` for any `comparison_id` linked to the case's deliveries with `reported_on <= as_of`, then pulls all arms of that comparison and pools spend, qualifying outcomes, and secondary metric counts per arm. The writer reports completed comparisons as `status: "analyzed"` with per-arm metrics and limit checks, and proposes follow-up A/B tests (`status: "proposed"`, `comparison_id: null`) with `arms`, `varied`, `held_fixed`, `decision_rule`, and test budget/deadline feasibility when requested.

## How the Evaluator Reviews Decisions

- `allocator.py` is verified against the 37 sample requests (`37/37` allocations, `270/270` metric rows).
- `verifier.py` checks every scored case across three axes:
  - **Evidence**: every `source_id` in `evidence_refs_json` exists in the case's verified source IDs at `as_of`.
  - **Reasoning**: `rationale`, `comparisons_json` (valid `analyzed` IDs or complete `proposed` designs), and `creative_recommendations_json` are well-formed.
  - **Decision**: `sum(allocations) + unallocated_budget_usd == budget_usd`, only eligible/non-closed scopes with passing secondary limits are funded, and scope caps are respected.
- `evaluation/main.py` aggregates all 500 per-case traces into `evaluation/evaluation.md`.

## Model Costs and Nondeterminism

- All Gemini calls use `temperature=0.0` and are cached on disk (`code/.cache/llm_cache.sqlite`) so re-runs are deterministic and crash-resumable.
- Token counts (including thinking tokens counted as output) and estimated costs are logged to `code/.cache/token_usage.jsonl` and summarized in `code/evaluation/usage_report.md`.
- Minor wording differences in `rationale`, `creative_recommendations_json`, and `comparisons_json` can occur across fresh uncached runs, while all numeric allocations and `decision_metrics_json` are 100% deterministic in Python.
