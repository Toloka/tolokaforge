# rubric-calibrator

A rubric judge is **not trustworthy until it clears an agreement gate**
(`docs/RUBRIC_GRADING_DESIGN.md`). This tool runs the real
runner-side judge (`tolokaforge.core.grading.judge.LLMJudge`) over
human-labelled golden fixtures, measures per-criterion agreement, and applies a
trust gate that blocks shipping an under-agreeing rubric.

## What it does

1. Loads golden fixtures (rubric + agent transcript + optional final DB state +
   optional workspace + human per-criterion labels).
2. Runs the real judge on each fixture, using an in-memory jsonpath-evaluating
   `DBReader` (the live-judge-test pattern) so no runner / gRPC stack is needed.
3. Compares the judge's verdicts against the human labels and computes
   per-criterion **accuracy** and **Cohen's κ** (chance-corrected), aggregated
   across fixtures, plus a list of disagreements (with the judge's justification).
4. Surfaces total judge token usage / cost.
5. Applies the **trust gate**: exits non-zero ("not shippable") when overall
   agreement is below the threshold OR any fixture's judge run errored.

An ERRORED judge run is a calibration **failure**, never a silent score.

**Graded criteria are gated as binarised met/not-met** at the 0.5 threshold
(both the judge's `score` and the human's `score` are thresholded), so accuracy
and Cohen's κ measure label agreement rather than score magnitude. To surface
graded-magnitude drift (e.g. judge=0.6 vs human=0.9 both binarise to "met"), the
report also computes per-criterion **graded MAE** and paired numeric support
(`graded MAE (n)`) alongside binary agreement without adding a separate gate.

## Usage

```bash
# Via the bundled wrapper (loads .env for provider keys):
scripts/analysis/calibrate_rubric.sh tools/rubric-calibrator/fixtures \
    --threshold 0.6 --metric kappa

# Or directly:
scripts/with_env.sh uv run rubric-calibrator \
    tools/rubric-calibrator/fixtures --model-ref openrouter/openai/gpt-4.1-mini
```

Options: `--model-ref/-m` (judge model, default a cheap small model),
`--threshold/-t` (minimum agreement), `--metric` (`kappa` | `accuracy`),
`--max-turns`. Exit code 1 = trust gate failed; 2 = bad fixtures / args.

## Fixtures

Golden fixtures live under `fixtures/` as YAML (they ship as calibration assets
with the tool, not as test snapshots). See `fixtures/refund_partial_credit.yaml`
for the schema: `id`, `rubric`, `agent_system_prompt`, `transcript`,
`final_db_state` (optional), `workspace` (optional), `rag_url` (optional), and
`expected` (one human label per criterion — `met` for binary, `score` for graded).

`fixtures/note_duplicate_gate.yaml` is the **required-gate** fixture: its
transcript omits a mandatory policy step, so a `required` criterion is labelled
`met: false` and the judge run reports `gate_failed=True` (the deterministic,
no-agent-luck counterpart to the `add_note_duplicate_check_gated` example
testcase). The graded criteria are still met, so it is a mixed verdict.

## Layout

- `src/rubric_calibrator/fixture.py` — fixture schema + loader (Pydantic v2).
- `src/rubric_calibrator/runner.py` — drives the real judge, pairs verdicts.
- `src/rubric_calibrator/report.py` — rich report rendering.
- `src/rubric_calibrator/cli.py` — typer CLI + trust gate.

The agreement maths — `binarise`, `accuracy`, `cohen_kappa`, `graded_mae`,
`extract_disagreements`, `build_report`, `decide_gate` and their value types —
lives in the engine at
[`tolokaforge/core/grading/agreement.py`](../../tolokaforge/core/grading/agreement.py),
which is its only home. It is pure (no LLM, no IO) and named neutrally
(`reference` / `candidate` labels) because the maths does not care which side is
the judge; this tool supplies the human label as `reference` and the judge's
verdict as `candidate`. The met/not-met threshold for graded criteria is
`GRADED_MET_THRESHOLD`, imported from `tolokaforge.core.grading.rubric` so the
calibrator and the required-gate cannot disagree about it.

## Tests

```bash
cd tools/rubric-calibrator && uv run pytest tests/ -m unit          # fixtures + scripted harness
cd tools/rubric-calibrator && scripts/with_env.sh uv run pytest tests/ -m integration  # real LLM
```

The agreement maths is unit-tested in the engine's suite —
`uv run pytest tests/unit/grading/test_agreement.py`.
