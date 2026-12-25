---
name: translation-quality-loop
description: Manual-only workflow for the Lux Renata CK3 translation quality loop (baseline audit -> local high-suspicion screening -> Gemini 1-5 judging -> gated quality-fix write-back -> re-verify error rate). Run only when a human explicitly invokes this skill.
disable-model-invocation: true
---

# Translation Quality Loop

> **MANUAL ONLY — do not run automatically.** This skill spends real money on the Gemini API and writes to the translation database and output YAML. An agent must NOT invoke it on its own initiative; execute it only when a human explicitly asks for it by name or explicit instruction. Do not run any paid step (any `quality-audit --judge-*`, `retranslate-unresolved-shared` without `--dry-run`, or any non-dry-run write command) without that explicit human request.

Core idea: **measure first, fix, measure again.**

1. Baseline: random sample review -> record `error_rate` (`score<=3`) and `severe_rate` (`score<=2`).
2. Fix: deterministic rules, key-level contextual retranslation, and/or `quality-fix` write-back of high-confidence corrections.
3. Re-verify: fresh random sample with a different seed -> confirm the error rate went down.

All commands run from the repository root (`uv run python cli.py ...`). `GEMINI_API_KEY` is only needed for judge/retranslate steps; never print or commit it.

## Scoring reminder

5 = accurate/complete, 4 = mostly fine, 3 = minor real issue (often terminology/style nitpick), 2 = significant issue, 1 = wrong/untranslated. Higher is better.
`quality-fix` auto-applies only `score <= 2` by default; score 3/4 suggestions go to `.scratch/quality_fix/pending_review.csv` and must not be auto-applied without asking the user.

## Step 0 - Sanity and status

```powershell
uv run pytest
uv run python cli.py quality-status
```

If `.scratch/quality_audit/high_suspicion_rows.csv` is missing or older than the latest fixes, regenerate offline outputs (no API cost):

```powershell
uv run python cli.py quality-audit
```

## Step 1 - Baseline error rate (random sample)

```powershell
uv run python cli.py quality-audit --judge-sample 200 --seed 42
```

- Read the bottom `AUDIT STATS` table: `error_rate (score<=3)`, `severe_rate (score<=2)`, `flagged_rate`, `tokens`, `cost`.
- Re-running an existing label resumes: `reused=N`, `requests=0`, no new cost.
- For a fresh measurement use a new `--seed`.
- Cost reference (gemini-2.5-flash-lite): 200 rows ≈ $0.005; 1,000 rows ≈ $0.022; remaining ~6,500 high-suspicion rows ≈ $0.16.

## Step 2 - Fix

Deterministic rules first (offline, idempotent):

```powershell
uv run python cli.py apply-rules --dry-run
uv run python cli.py apply-rules
```

Shared-source leftovers (only if `triage-shared` shows remaining high-priority rows):

```powershell
uv run python cli.py triage-shared
uv run python cli.py retranslate-unresolved-shared --dry-run
uv run python cli.py retranslate-unresolved-shared --limit 40
```

Quality fixes from the local high-suspicion list (whole CSV; resume is automatic; use `--judge-offset N --judge-limit M` only to continue after an earlier partial run):

```powershell
uv run python cli.py quality-audit --judge-csv .scratch/quality_audit/high_suspicion_rows.csv --concurrency 8
uv run python cli.py quality-fix
```

- `quality-fix` only writes rows with `score <= 2`, non-empty valid `corrected`, unchanged source; logs old/new in `quality_fix_log` (rollback possible) and patches output YAML.
- Do not pass `--max-score 3` unless the user explicitly approves.
- The judge is read-only; it never modifies translations.

## Step 3 - Re-verify

```powershell
uv run python cli.py quality-audit --judge-sample 200 --seed 43
uv run python cli.py quality-status
```

Compare the new `error_rate` / `severe_rate` with the baseline. Report before/after side by side.

## Step 4 - Report to the user

Give a short table: baseline error rate, fixes applied (by stage, from `quality-status`), new error rate, tokens/cost of this run, and any remaining work (e.g. `pending_review.csv` count, unjudged rows).

## Guardrails

- `quality-audit` is read-only; only `apply-rules`, `retranslate-unresolved-shared`, `retranslate-context`, `quality-fix` write DB/YAML - prefer `--dry-run` first when unsure.
- Never manually edit `translations` rows; use the commands so `quality_fix_log` / `retranslation_log` / YAML stay consistent.
- `judge_*.journal.jsonl` files are internal checkpoints; never feed them to `quality-fix` or edit them.
- Full-database judging (~159k rows, ~$4, ~1.6h at 4 concurrency) is expensive and slow: only run with explicit user approval; default to the high-suspicion CSV.
- Model default: `gemini-2.5-flash-lite` (requires `v1beta`; already handled in code). Budget guard defaults to `--max-cost-usd 0.50`.
- Details, file formats and log locations: `docs/quality-audit.md`, `docs/database-schema.md`, `docs/adr/004-quality-audit-rubric-and-fix-gate.md`.
