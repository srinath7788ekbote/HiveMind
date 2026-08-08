# Strict Copilot Benchmark Guide

This workflow measures HiveMind retrieval and answer accuracy with 40 source-pinned questions for each configured client. It uses local Python, local Git objects, HiveMind tools, and enterprise GitHub Copilot in VS Code. It does not call paid external APIs. Enterprise Copilot model use may consume premium requests under your organization's policy.

## Rules

- Run from the HiveMind repository root on Windows.
- Use `.\.venv\Scripts\python` for every command.
- Do not open either gold YAML file in answering chats.
- Use a fresh Copilot chat for every five-question batch.
- Use a different fresh Copilot chat for judging.
- Do not substitute branches or read the repositories' working trees.
- Keep credentials and secret values out of every artifact.
- Preserve exact repository, branch, file path, line range, tool trace, model, session ID, timestamp, and duration fields.
- Never edit completed candidate or judgment content to improve a result. Correct only schema-invalid metadata without changing the answer, evidence, trace, or judgment meaning, and record the correction.

## One-Time Verification

1. Verify the first client's gold:

   ```powershell
   .\.venv\Scripts\python benchmarks\run_strict_benchmark.py verify-gold --client acme
   ```

2. Verify the second client's gold:

   ```powershell
   .\.venv\Scripts\python benchmarks\run_strict_benchmark.py verify-gold --client acme_ai
   ```

3. Continue only when each result reports:

   ```text
   question_count: 40
   coverage_valid: true
   valid_count: 40
   stale_count: 0
   blocked_count: 0
   ```

A stale or blocked question invalidates that run. Refresh the gold from exact Git objects; never replace its branch with a nearby branch.

## Run One Client

Set a unique run ID and client. Repeat the full procedure separately for `acme` and `acme_ai`.

```powershell
$Client = "acme"
$RunId = "acme-20260715-run01"
$RunDir = "benchmarks/strict/runs/$RunId"
```

### 1. Export Blind Batches

```powershell
.\.venv\Scripts\python benchmarks\run_strict_benchmark.py export-blind --client $Client --run-id $RunId
```

The command writes eight `blind-batch-*.md` prompts and eight candidate templates to `$RunDir`.

### 2. Answer Each Batch

For each batch from `01` through `08`:

1. Start a fresh Copilot chat.
2. Open only that batch's `blind-batch-NN.md` prompt.
3. Paste the whole prompt into the chat.
4. Let Copilot use only the required HiveMind tools and exact branch evidence.
5. Save the returned JSON array as `candidate-batch-NN.json` in `$RunDir`.
6. Validate that all five question IDs are present and every factual claim has evidence.
7. Close that chat before starting the next batch.

Use this wrapper prompt when needed:

```text
Execute the attached strict benchmark batch exactly as written. This is a blind run.
Do not inspect benchmarks/strict/data, earlier benchmark chats, generated judge prompts,
or repository working trees. Use only the required HiveMind tools and branch-specific
source evidence. Return only the requested JSON array. Include exact repo, branch, path,
line range when known, full tool trace, model name, fresh session ID, UTC timestamp,
and duration. Never include raw credentials or secret values.
```

### 3. Combine Candidate Artifacts

```powershell
$candidates = 1..8 | ForEach-Object {
    $batch = $_.ToString("00")
    Get-Content "$RunDir/candidate-batch-$batch.json" -Raw | ConvertFrom-Json
}
$candidates | ConvertTo-Json -Depth 20 | Set-Content "$RunDir/candidates.json" -Encoding utf8
```

Confirm there are exactly 40 unique question IDs:

```powershell
$candidates.Count
($candidates.question_id | Sort-Object -Unique).Count
```

Both values must be `40`.

### 4. Export Judge Batches

```powershell
.\.venv\Scripts\python benchmarks\run_strict_benchmark.py export-judge --client $Client --run-id $RunId --candidates "$RunDir/candidates.json"
```

This writes eight source-backed `judge-batch-*.md` prompts and judgment templates.

### 5. Judge Independently

For each judge batch from `01` through `08`:

1. Start a fresh Copilot chat that did not answer any benchmark question.
2. Paste only `judge-batch-NN.md`.
3. Require fact-by-fact, set, citation, contradiction, unsupported-claim, and routing judgments.
4. Save the JSON array as `judgment-batch-NN.json`.
5. Close the chat before judging the next batch.

Use this wrapper prompt when needed:

```text
Act as an independent strict benchmark judge. Do not rely on earlier chats or infer credit
from style. Compare each candidate only with the supplied source-pinned rubric. Grade every
fact ID and required set, verify branch-specific citations, list contradictions and unsupported
claims, and evaluate required-tool routing. Return only the requested JSON array. Use
not_verifiable when the supplied evidence cannot support a defensible judgment.
```

The generated judge prompt defines the v1.1 grading contract. Fact status grades answer content. Citation, branch, evidence, and routing defects are scored in their own fields. `not_verifiable` means the pinned source cannot support a determination after reopening it; it does not replace `fail` when the candidate omitted a required fact.

**Deterministic reconciliation (evaluation v1.2.0):** during `validate-judgments`, facts with match mode `exact` or `case_insensitive` are reconciled by a whitespace-insensitive string-containment check against the candidate's answer text before dispute comparison and scoring: an accepted literal found verbatim raises the fact to `pass` regardless of the judge's status, and a judge `pass` without the literal is capped at `partial`. The `partial` vs `fail` boundary (paraphrase vs omission/contradiction) and all `numeric`/`semantic` facts remain judge-graded. Judges should still grade every fact normally — the reconciliation removes formatting-level disagreement (quote style, receiver prefixes, key syntax) from the pipeline, not the judge's role.

**Evidence granularity (evaluation v1.2.0):** gold evidence is matched at repo+branch+file granularity. A correct file citation earns full evidence credit even without a line range; a line range that overlaps the gold-pinned span also earns full credit; a provided range that misses the pinned span earns half credit. Line ranges refine credit — they never gate it — because candidate tooling may legitimately cite at file level (`hivemind_read_file --numbered` prints line numbers for candidates that want to cite ranges).

### 6. Combine Judgments

```powershell
$judgments = 1..8 | ForEach-Object {
    $batch = $_.ToString("00")
    Get-Content "$RunDir/judgment-batch-$batch.json" -Raw | ConvertFrom-Json
}
$judgments | ConvertTo-Json -Depth 20 | Set-Content "$RunDir/judgments.json" -Encoding utf8
```

Confirm both counts are `40` as with candidate artifacts.

### 7. Run Required Second Judgments

Run a second independent judge for any question with `LOW` confidence, `not_verifiable`, a non-pass critical fact, a wrong-branch finding, or zero branch evidence. Save only those complete judgment objects in `second-judgments.json`. Do not ask the original answerer or first judge to adjudicate itself.

### 8. Export Manual Adjudication

After combining second judgments, export unresolved cases:

```powershell
.\.venv\Scripts\python benchmarks\run_strict_benchmark.py export-adjudication --client $Client --run-id $RunId --candidates "$RunDir/candidates.json" --judgments "$RunDir/judgments.json" --second-judgments "$RunDir/second-judgments.json"
```

This writes `adjudication-prompt.md` and `adjudication-template.json` only when material disputes or rejudge-required questions remain. A human adjudicator reviews pinned source and prior judgments, then saves a complete authoritative array as `adjudications.json`. Adjudication does not vote or average; it supplies the final structured judgment while preserving all earlier artifacts.

### 9. Validate and Score

Without disputes:

```powershell
.\.venv\Scripts\python benchmarks\run_strict_benchmark.py validate-judgments --client $Client --run-id $RunId --candidates "$RunDir/candidates.json" --judgments "$RunDir/judgments.json" --judge-model "GitHub Copilot"
```

With second judgments:

```powershell
.\.venv\Scripts\python benchmarks\run_strict_benchmark.py validate-judgments --client $Client --run-id $RunId --candidates "$RunDir/candidates.json" --judgments "$RunDir/judgments.json" --second-judgments "$RunDir/second-judgments.json" --judge-model "GitHub Copilot"
```

With manual adjudications:

```powershell
.\.venv\Scripts\python benchmarks\run_strict_benchmark.py validate-judgments --client $Client --run-id $RunId --candidates "$RunDir/candidates.json" --judgments "$RunDir/judgments.json" --second-judgments "$RunDir/second-judgments.json" --adjudications "$RunDir/adjudications.json" --judge-model "GitHub Copilot"
```

This writes `$RunDir/scores.json`. Python validates IDs and schemas, applies exact `Decimal` scoring, enforces critical caps, and records disputed or rejudge-required items.

### 10. Generate Reports

```powershell
.\.venv\Scripts\python benchmarks\run_strict_benchmark.py report --scores "$RunDir/scores.json" --run-id $RunId
```

Retain both JSON and Markdown reports. Review overall retrieval, answer, combined, exact-value, set, citation, branch, routing, integrity, category, and per-question results.

Reports label headline status as:

- `FINAL`: at least 80% resolved and every category has a resolved question.
- `PROVISIONAL`: 50% to 79.99% resolved, or any category has no resolved questions.
- `INSUFFICIENT`: below 50% resolved; headline aggregate metrics are suppressed.

`SCORED` and `ADJUDICATED` questions count as resolved. `DISPUTED` and `REJUDGE_REQUIRED` questions remain visible and are never silently averaged into headline metrics.

## Run Both Clients

Complete every step above for `acme`, then repeat with:

```powershell
$Client = "acme_ai"
$RunId = "acme-ai-20260715-run01"
$RunDir = "benchmarks/strict/runs/$RunId"
```

Do not mix candidate or judgment files between clients.

## Reproducibility Checklist

Record these with every published result:

- Client and run ID.
- Suite version and gold revision.
- Source commit matrix from `scores.json`.
- Candidate and judge model labels.
- Fresh Copilot session IDs and UTC timestamps.
- All candidate, judgment, optional second-judgment, adjudication, score, and report files.
- Verification output showing 40 valid, zero stale, and zero blocked.
- Any unavailable tools or retrieval errors.

Repeatability requires the same gold revision and source commits. A different model policy, source tip, or gold revision is a separate run.

## Preflight Tests

Before publishing benchmark results, run:

```powershell
.\.venv\Scripts\python -m pytest tests\test_strict_models.py tests\test_strict_coverage.py tests\test_strict_source_verify.py tests\test_strict_prompts.py tests\test_strict_scoring.py tests\test_strict_report.py tests\test_strict_cli.py -q
.\.venv\Scripts\python -m ruff check benchmarks\strict benchmarks\run_strict_benchmark.py scripts\generate_strict_gold.py tests\test_strict_*.py
```

Then rerun both `verify-gold` commands. Do not publish a score if any check fails.

## Gold Maintenance

Regenerate gold only after confirming configured branches and exact remote Git objects:

```powershell
.\.venv\Scripts\python scripts\generate_strict_gold.py
```

After regeneration, run both verifiers and obtain an independent semantic review. Do not weaken coverage, uniqueness, witness, branch, lifecycle, dependency, or secret-safety checks to make a dataset pass.
