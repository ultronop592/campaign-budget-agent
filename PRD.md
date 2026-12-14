PRD: Campaign Budget Agent (HackerRank Orchestrate, December 2026)

problem_statement.md, AGENTS.md, SUBMISSION.md and dataset/output_json.md are authoritative. If this file disagrees with them, follow them.

1. Goal

For each of the 500 rows in dataset/marketing_requests.csv, decide which ads to fund, in which scope, and with how much, using only evidence reported by as_of. Leave unsupported money unallocated. Evaluate every plan.

2. Deliverables
output.csv (repo root): case_id,allocations_json,unallocated_budget_usd,decision_metrics_json,creative_recommendations_json,comparisons_json,evidence_refs_json,rationale
code.zip: agent, evaluator, prompts, requirements, .env.example, README, scored traces, evaluation/evaluation.md, evaluation/usage_report.md
chat_transcript.zip: log.txt + agent-trace.zip
3. MVP (must ship)
500 valid rows with correct allocations and metrics (code only).
Gemini reads each question and extracts its conditions.
Gemini writes rationale, creative advice and test proposals from verified facts.
Code verifier plus one verdict per case.
Usage report, README, traces.

Stretch, only after MVP: image/video analysis, LLM judge, rules-only vs hybrid comparison.

4. Architecture
request -> parser (Gemini) -> tools (brief, performance, comparisons, creative)
        -> allocator (code) -> writer (Gemini) -> verifier (code) -> output.csv
                                     ^------------ retry once ------|

The model never calculates money or metrics, and never creates IDs.

5. Modules in code/
File	Job
allocator.py	PROVIDED and tested. Evidence, metrics, allocation
tools.py	get_brief, get_ads, get_comparisons, get_video_segments, inspect_creative
llm.py	Gemini client, JSON schema output, disk cache, rate limit, retry, token logging
parser.py	Question -> conditions
writer.py	Facts -> creative, comparisons, rationale
verifier.py	Hard checks
main.py	Run all cases, resume from cache, write CSV and traces
evaluation/main.py	Write evaluation.md
usage.py	Write usage_report.md from logged tokens
6. Allocation rules (implemented in allocator.py)
Use deliveries dated, and reports published, on or before as_of; latest snapshot per delivery.
Eligible scopes only. Pool spend, outcomes and rate counts per (scope, ad).
The secondary limit must be shown to pass. Pending or missing means no funding.
cost_per_outcome: lowest first. max_confirmed_outcomes: cheapest outcome first. net_value: outcomes x (unit value - incentive) - spend, ranked per dollar, positive only.
Amount = min(budget left, scope cap remaining, ad limit, capacity x cost per outcome). A scope cap is shared by its ads.

Status: matches 37/37 sample allocations and 270/270 sample metric rows. Rules were tuned on those samples, so this does not prove accuracy on the 500.

Not covered yet: conditions stated only in the question, forecasts, test budget reserve, excluding non-campaign ads (check ads.ad_source).

7. Parser output (JSON)

closed_scopes[], min_outcomes, unit_values{ad_id: usd} (only terms published by as_of), wants_creative, wants_test, test_cost_per_arm, test_fee, test_deadline, wants_forecast, reference_delivery_ids[], other_conditions[]. Give the parser the case's scope list so it can map "Boston" to scope IDs.

8. Output rules
allocations_json: {"ad_variant_id","scope":{"scope_id"},"allocation_usd"}
decision_metrics_json: one object per (ad, scope) with data: spend_usd, qualifying_outcomes, primary{name=objective,value,unit,status} (unit is USD, or count for max_confirmed_outcomes), secondary{name,value,unit:"percent",status,operator,limit,meets_limit}. Round to 2 decimals. Missing report = pending, null.
comparisons_json: completed tests from ab_tests.sqlite with reported_on <= as_of (status: analyzed), or a design (status: proposed, comparison_id: null) with arms, varied, held_fixed as string lists and decision_rule.
Test feasibility: estimated_cost_usd = both arms + fees; available_for_test_usd = unallocated; fits_budget; fits_deadline only if a deadline is given (delivery + reporting time).
evidence_refs_json: {"source_id","detail"} for case, scope, report, limit, comparison, segment and ad IDs used.
UTF-8, LF, compact single-line JSON, [] for empty.
9. Creative rules
ads.media_path may hold several files separated by newlines (carousels).
Analyze each media file once and cache it.
Video segments join on delivery_id; times are in milliseconds. Cite as 00:03–00:04.
Credit one element only if the test changed only that element. Segment engagement suggests tests; it does not justify funding.
Peer ads are ideas, not benchmarks, unless goal, audience and window match.
10. Verifier and evaluator

Per case check: (a) evidence: every ID exists, belongs to the case, visible at as_of; (b) reasoning: every number in the text appears in the facts, test design complete; (c) decision: totals equal budget, caps and limits respected, eligible only. Verdict in evaluation.md: case_id | PASS/FAIL | reason | steps. Report failures honestly. Add unit tests for traps: future report, pending rate, zero cap, closed scope. Code checks share logic with the allocator, so they cannot prove the rules are right. Also compare against samples and hand-review 10 scored cases.

11. Gemini
SDK: google-genai. Key from env GEMINI_API_KEY; never in code, logs or chat.
MODEL_WRITER=gemini-3.8-flash, MODEL_FAST=gemini-3.5-flash-lite (env-configurable).
List price per 1M tokens (input/output): 3.8 Flash $0.75/$3.75 through 31 Dec 2026; 3.5 Flash-Lite $0.30/$2.50. Count thinking tokens as output.
Batch 10 questions per parser call and 5 cases per writer call: about 150 text calls plus media. Check your rate limits in AI Studio first.
Cache every response so a crash resumes. If a call fails for good, keep the code-only row and flag it in the evaluation.
12. Non-negotiables

No hardcoded case IDs or answers. Never hand-edit output.csv.