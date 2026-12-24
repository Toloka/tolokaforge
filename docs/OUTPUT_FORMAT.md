# Output Format — Authoritative Contract

This document enumerates every file, every field, and every schema version
that lands on disk for a TolokaForge run. Analytics consumers
([`tools/eval-orchestrator`](../tools/eval-orchestrator),
[`tools/benchmark-analyzer`](../tools/benchmark-analyzer), downstream
dashboards, PR reviewers) MUST read only these fields. Fields not listed
here are implementation details and may change without notice.

When we revise a contract, the schema version in the relevant file is
bumped and this document is updated in the same commit.

## Directory Layout

```
{output_dir}/
├── LIMIT_HIT.json                          ← only when a budget hit cut the run short
├── services/                              ← run-level per-service compose logs (shared-stack materialise failure only)
│   ├── {service}.log
│   └── _capture.yaml                      ← manifest (capture_reason: materialise_error)
└── trials/
    └── {task_id}/
        └── {trial_index}/
            ├── task.yaml                   ← frozen task snapshot (through the redaction policy)
            ├── trajectory.yaml             ← message trace + status + metrics
            ├── tool_log.yaml               ← the trial's ordered tool-call record
            ├── env.yaml                    ← final env state (through the redaction policy)
            ├── final_state.json            ← final DB state, only under compute.trial_data_delivery: mount (withheld under a redacting policy)
            ├── metrics.yaml
            ├── grade.yaml                  ← only when the trial produced a grade (through the redaction policy)
            ├── judge_trajectory.yaml       ← rubric-judge transcript (when an LLM judge ran; withheld under a redacting policy)
            ├── judge_inputs.yaml           ← rubric-judge structured inputs for replay (when an LLM judge ran; withheld under a redacting policy)
            ├── logs.yaml                   ← structured trial logs (through the redaction policy)
            ├── prompts.yaml                ← agent + user-sim + judge system prompts
            ├── tools_schemas.yaml          ← post-policy tool list (through the redaction policy)
            └── services/                   ← per-service compose logs (on trial-body or graded failure)
                ├── {service}.log
                └── _capture.yaml           ← manifest (provision-failure path only)
```

Byte counts from every `services/` bundle above — per-trial and run-level — are
rolled up run-wide in `aggregate.json` → `captured_service_logs` (see
[`docs/ANALYTICS.md`](ANALYTICS.md:1) § `aggregate.json` → `captured_service_logs`).

* `{output_dir}` = the orchestrator's run output root. The naming
  convention differs by entry point:
  * `tolokaforge run` derives `{output_dir} = {base}_{YYYYMMDD_HHMMSS}`
    where `{base}` is `config.evaluation.output_dir` (e.g.
    `results/coding_example_20260629_154233`). Successive runs land in
    sibling directories with distinct timestamps.
  * `tolokaforge prepare` + `tolokaforge worker` use the `--run-dir`
    value verbatim. Workers join an already-prepared directory by
    name; no timestamp is appended.

  The directory basename is the canonical `run_id` stamped into
  `engine_run_state.json` and every `TrialSpec.run_id`, so the two
  entry points produce different `run_id` formats by design.
* `{task_id}` and `{trial_index}` map 1:1 to `TaskConfig.task_id` and the
  per-task trial ordinal.
* Every trial bundle is **self-contained** — every artifact needed to
  audit the trial lives inside a single `trials/{task_id}/{trial_index}/`
  directory. There is no results-root sidecar tree.

## `engine_run_state.json`

Written under `{output_dir}/` at run start by both `tolokaforge run` and
`tolokaforge prepare`. Carries the engine-level inputs a worker subprocess
needs to join a run, the resolved model-data snapshot the run was
scored against, and whatever the installed adapter reports about its own
resolved inputs — so a completed run identifies the effective preset
overlay, the exact tolokaforge-models resolution behind every score, and
the adapter-side inputs that drove the trials.

```json
{
  "run_id": "results/coding_example_20260629_154233",
  "presets_file": "/path/to/overlay.yaml",
  "models_fingerprint": {
    "package_version": "1.0.0",
    "content_sha256": "9f0d…64-hex chars…",
    "api_version": 1,
    "minimum_engine_version": ">=0.34.1,<1.0"
  },
  "adapter_fingerprints": {}
}
```

| Field | Type | Meaning |
|---|---|---|
| `run_id` | string | Canonical run identifier — the `{output_dir}` basename. Stamped on every `TrialSpec.run_id` so workers reuse it across the queue. |
| `presets_file` | string \| null | Absolute path to the preset overlay active when `prepare` / `run` executed, or `null` when no overlay was in effect. Workers launched later from the same `--run-dir` read this to reinstall the same overlay without an explicit `--presets-file` on every invocation. |
| `models_fingerprint` | object | Resolved model-data snapshot — see the sub-table below. Absent on runs prepared before this field was introduced; consumers that read this file with the `read_persisted_models_fingerprint` helper get `None` in that case. |
| `adapter_fingerprints` | object | Per-adapter self-report, keyed by adapter type (`"terminal_bench"`, …). Each value is whatever that adapter's `fingerprint()` returned — the engine records it verbatim and neither validates nor interprets it, so the shape of a namespace is documented by the adapter that owns it, not here. `{}` when the installed adapter reports nothing, which is the shipped default. Each payload is derived from the adapter's own resolved content. Absent on runs prepared before this field was introduced; there is no read-side helper, so a consumer reading an older run directory must tolerate the missing key. |

`models_fingerprint` sub-fields:

| Field | Type | Meaning |
|---|---|---|
| `package_version` | string | The `tolokaforge-models` PEP 440 version whose bundle resolved this run — sourced from `tolokaforge_models.__version__` at compute time. |
| `content_sha256` | string | Lowercase 64-hex-char sha256 over the canonicalised `{presets, pricing, providers, certificates}` payload after all overlays have been folded in. Same inputs produce a byte-identical digest; any overlay tweak (a new preset entry, a pricing rate change, a provider binding edit, a certificate field) changes the digest. |
| `api_version` | integer | Contract version of the hashed payload — `1` today. A future change to the payload shape bumps this so readers know to reject an older client's output rather than mis-compare it. |
| `minimum_engine_version` | string | PEP 440 specifier the model-data snapshot requires the engine to satisfy — sourced from `tolokaforge_models.minimum_engine_version` at compute time. Parsed via `packaging.specifiers.SpecifierSet`. |

Written via [`tolokaforge.core.engine_run_state.write_engine_run_state`](../tolokaforge/core/engine_run_state.py) with the fingerprint computed by [`tolokaforge.core.model_data_fingerprint.compute_models_fingerprint`](../tolokaforge/core/model_data_fingerprint.py); the on-disk shape is locked by the `ModelsFingerprint` Pydantic model (`extra="forbid"`). See [`docs/adr/0030-tolokaforge-models-split.md`](adr/0030-tolokaforge-models-split.md) § "Fingerprinting for auditability" for the wheel-split context.

`adapter_fingerprints` is populated from [`BaseAdapter.fingerprint()`](../tolokaforge/adapters/base.py) — see [`docs/ADAPTER_INTERFACE.md`](ADAPTER_INTERFACE.md) § Optional Methods for the seam an adapter overrides to report one. For the `terminal_bench` namespace, that adapter's [README](../external_adapters/tolokaforge-adapter-terminal-bench/README.md) § "What a run records about its registry" documents its payload.

## `run_state.json`

Written under `{output_dir}/` at run start by `tolokaforge run` and updated as each trial completes. Carries the per-trial ledger `--resume` reads to decide which trials still need to execute (see [`docs/CLI.md`](CLI.md) § Resume). Fields consumed by the resume path are `run_id`, `status`, and the per-trial entries under `trials`; the remaining fields are provenance for post-run inspection.

| Field | Type | Meaning |
|---|---|---|
| `run_id` | string | Canonical run identifier — the `{output_dir}` basename. Matches the `run_id` in `engine_run_state.json` and every `TrialSpec.run_id`. |
| `config_path` | string | Path to the run-config YAML `tolokaforge run` / `prepare` / `worker` was invoked with (relative to CWD when possible; absolute otherwise; `""` when a programmatic caller constructed the orchestrator without one). |
| `output_dir` | string | The run's output directory (relative to CWD when under it; absolute otherwise). |
| `start_ts` / `last_updated` | ISO 8601 timestamp | Run start and most-recent update. |
| `status` | `"running"` \| `"paused"` \| `"completed"` \| `"failed"` | Run-level state. `--resume` short-circuits when every trial is already `completed`. |
| `total_trials` / `completed_trials` / `failed_trials` | integer | Counters across the `trials` map. |
| `trials` | object | Per-trial ledger keyed by `"{task_id}:{trial_index}"`, each value carrying `task_id`, `trial_index`, `status` (`pending` / `running` / `completed` / `failed`), timestamps, optional `binary_pass`, `score`, and `error`. |

Written via [`tolokaforge.core.resume.RunStateManager`](../tolokaforge/core/resume.py); the on-disk shape is locked by the `RunState` and `TrialState` Pydantic models. CWD-relative shaping applies to `config_path` and `output_dir` via `RunStateManager._normalize_to_relative`.

## `LIMIT_HIT.json`

Written under `{output_dir}/` on the first budget crossing during a
`tolokaforge run` — cost, wall-time, or terminated-trial count — and
absent on natural completion. Records which budget fired first, the
configured threshold, the counter's value at the moment of the hit, and
the time the hit was detected. Read by the CLI after `Orchestrator.run()`
returns to shape the `⏸ Run stopped (<reason>)` end banner (see
[`docs/CLI.md`](CLI.md) § Cost, time, and sample limits).

```json
{
  "which": "cost",
  "threshold": 5.0,
  "value_at_hit": 5.03,
  "timestamp": "2026-07-15T12:34:56Z"
}
```

| Field | Type | Meaning |
|---|---|---|
| `which` | `"cost"` \| `"time"` \| `"sample"` | Which budget crossed its threshold first. Additional values are rejected by the writer. |
| `threshold` | float | The limit as configured — `--cost-limit` USD or `--time-limit` seconds. Numeric type is `float` for uniform on-disk shape; integer limits round-trip losslessly. |
| `value_at_hit` | float | The counter's value at the moment of the hit. May exceed `threshold` on the last increment (e.g. a $0.02 trial pushing spend from $4.99 to $5.01 records `value_at_hit=5.01`). |
| `timestamp` | ISO 8601 UTC string | When the hit was detected. Formatted `YYYY-MM-DDTHH:MM:SSZ` with an explicit `Z` suffix. |

Written via [`tolokaforge.core.budgets.write_limit_hit_marker`](../tolokaforge/core/budgets.py); the on-disk shape is locked by the `LimitHitMarker` Pydantic model (`extra="forbid"`). At scheduling start, resume removes the previous marker; a fresh budget hit writes the current value. A resumed run that completes without a hit has no marker. The file reflects the current invocation, not a history.

Run aggregates include the saved completed trials that resume skips, together
with the attempts produced by the current invocation. A saved trial contributes
its separate `metrics.yaml`, `grade.yaml` and `tool_log.yaml` (when available),
including a grading failure's known judge usage. Unreadable completed bundles
abort resume before new trials start rather than disappearing from the report.
The invocation's `Orchestrator.results` and grading-completeness gates still
describe its newly executed attempts.

## `trials/{task_id}/{trial_index}/tools_schemas.yaml`

* **Shape**: YAML sequence of tool-schema mappings.
* **Content**: the agent's raw tool schemas **after**
  `capabilities.schema_sanitizer.sanitize(...)`, then the user simulator's.
  Reproduces exactly what the provider saw on the wire.
* **`mutates_state`**: an entry whose tool declares one
  ([ADR-0061](adr/0061-mutates-state-on-the-tool-wire.md)) carries it as a top-level
  key beside `function` — `true`, `false`, or the `read_when` rule
  (`{read_when: {args: {method: {in_: [GET]}}}}`) — read from the trial's task
  description, each slice from its own actor's tools; an undeclared tool's entry has
  no such key. It is the only record of the declarations an offline replay reads:
  a judge replayed with the `state_changing_calls` [evidence part](GRADING.md#judge-evidence)
  on takes its state-changing calls from it, and a bundle below generation 8 records
  none, so `rejudge` refuses to replay one with that part on.
* **Per-trial**: one file per trial, no dedup. Repeats of the same task
  on the same model write identical bytes to independent files —
  audit-friendly trade for ~150 KB extra per trial.
* **Latest-write-wins**: the orchestrator creates the trial directory
  fresh, then writes once per trial. If a re-run targets the same
  directory, the latest payload replaces the earlier one.
* **Guardrail**: pairs a run's effective tool surface to its trial
  outputs so every investigation starts with the actual schemas — not
  a guess.
* **Redaction**: each schema is a mapping, so a redacting artifact-write
  policy reaches it — a credential-named parameter's declared default or
  pinned header is replaced, and the file is named in `metrics.yaml`'s
  [`redaction` stamp](#redaction--the-bundles-own-account-of-what-a-policy-rewrote).

## `trials/{task_id}/{trial_index}/prompts.yaml`

* **Shape**: YAML mapping with three string-or-null keys.
* **Content**:
  ```yaml
  system_prompt: "You are a helpful assistant..."       # agent system prompt
  user_system_prompt: "You are a user interacting..."   # user simulator prompt
  judge_prompt: "You are a strict, evidence-based..."   # composed judge prompt
  ```
* **Why a separate file**: domain-rich evals carry 15–20 KB of
  agent-side system prompt. Embedding that in `trajectory.yaml` made
  every message-trace open scroll past kilobytes of unchanging policy
  text. `prompts.yaml` keeps every prompt readable, re-greppable, and
  separable from the per-turn timeline they conditioned.
* **Field names**: `system_prompt` is the agent's system prompt,
  `user_system_prompt` is the user-simulator's, and `judge_prompt` is the
  composed body + marker contract the trial's `LLMJudgeConfig` would have
  graded under — see
  [`docs/GRADING.md`](GRADING.md#customizing-the-judges-system-prompt)
  for how customization composes with the harness-owned marker contract.
* **`judge_prompt` derivation**: computed from the trial's effective
  `grading_config.llm_judge` at bundle-write time, not from an actual
  judge invocation, so an auto-fail trial (`ERROR` / `TIMEOUT` /
  `HARNESS_CLI_FAILED` / `STUCK_DETECTED` / `CONTEXT_WINDOW_EXCEEDED` /
  `PROVIDER_CONTENT_FILTER`)
  that never called the judge
  still records the contract it would have graded under. Same source of
  truth as the judge's own composition
  (`_compose_judge_system_prompt`), so the recorded string is
  byte-for-byte what the judge ran under. The rubric-brief the judge
  appends at run time is NOT persisted here — the rubric already lives
  in `task.yaml.grading_config.llm_judge.rubric`.
* **Null semantics**:
  - `system_prompt: null` — no agent system prompt was set (rare; some
    non-LLM agents).
  - `user_system_prompt: null` — scripted user simulator (no LLM-shaped
    prompt). Distinct from a missing-file case where the orchestrator
    didn't run to write_prompts at all.
  - `judge_prompt: null` — the task has no `llm_judge` block configured
    (deterministic-only grading). Distinct from an LLM-judged task
    running under the engine default prompt, which records the full
    default composition verbatim.
* **Per-trial**: one file per trial, no dedup; same self-contained
  pattern as `tools_schemas.yaml`.
* **Redaction**: a system prompt is rendered prose, so a key-name policy
  has nothing to match on and the file is written as the run composed it
  under every policy — see [`docs/SECURITY.md`](SECURITY.md:1) §
  Artifact-Write Redaction for the boundary that puts it there.

## `trials/{task_id}/{trial_index}/task.yaml`

Snapshot of every identity the run was parameterised by. Readers use this
to reproduce a trial, not the `task.yaml` file in the task source
directory (they differ — this one is **frozen** at trial-start-time and
carries resolved preset info).

It is a plain mapping, so a redacting artifact-write policy reaches it: the
free-form `policies` and `grading_config` blocks are a pack's own, and values
under credential-named keys in them are replaced at every nesting level. The file
is then named in `metrics.yaml`'s
[`redaction` stamp](#redaction--the-bundles-own-account-of-what-a-policy-rewrote).

```yaml
task_id: "051fa6cb-..."
trial_index: 0
category: "food_delivery"
description: "Task description text"
interaction_mode: "conversational"           # conversational | agent_only
initial_user_message: "Hi, I need to replace my pass.  "  # verbatim, or null
user_actor:                                  # resolved UserSimulatorConfig, or null
  mode: "llm"                                # llm | scripted
  persona: "frustrated commuter"
  backstory: "I lost my season pass last week."
  scripted_flow: null                        # full flow when mode is scripted
  stop_tokens: ["###STOP###"]                # tokens that ended or could end the dialogue
  stop_with_text: "deliver"                  # deliver | end
  tool_turns: "shared"                       # shared | isolated
  max_tool_steps: 10                         # tool steps an isolated turn may take
  first_agent_message: null                  # the agent's opening line, or null
grading_config:
  state_checks: {...}
  transcript_rules: {...}
  combine: {...}
tools:
  agent: {enabled: [...]}
  user: {enabled: [...]}
policies: {...}
model_config:
  agent:
    provider: "anthropic"
    name: "claude-opus-4.7"
    temperature: 0.0
    reasoning:                              # ReasoningConfig struct (Stage 0)
      mode: "budget"
      budget_tokens: 8000
      effort_hint: null
      display: null
    capabilities: {...}
    resolved:                               # preset fingerprint
      effective_preset: "anthropic_claude_4_7"
      schema_sanitizer: "passthrough"
      prompt_policy: "none"
      content_policy: "anthropic"
      response_policy: "standard"
      reasoning_codec: "anthropic"
      cache_policy: "anthropic_ephemeral"
      message_assembly_policy: "null"
      assistant_text_policy: "passthrough"
  user:
    provider: "openai"
    name: "gpt-4o-mini"
    reasoning: null
    resolved:
      effective_preset: "default"
      schema_sanitizer: "passthrough"
      prompt_policy: "none"
      content_policy: "openai"
      response_policy: "standard"
      reasoning_codec: "none"
      cache_policy: "none"
      message_assembly_policy: "null"
      assistant_text_policy: "passthrough"
  judge: null                               # run-level rubric judge (models.judge);
                                            # null when unconfigured, else a full
                                            # role block with its own resolved.*
```

### `interaction_mode` / `initial_user_message` / `user_actor`

Which user drove the trial, and what the authored opener was — answerable from
the bundle alone, without re-reading the task pack at the commit the run used.

| Key | Values | Meaning |
|---|---|---|
| `interaction_mode` | `conversational` \| `agent_only` | Turn-loop shape. `agent_only` never dispatches a user actor. |
| `initial_user_message` | string \| `null` | The task's pinned opener, verbatim — leading and trailing whitespace included, since this is the text delivered as the first user message. `null` when the task pinned no opener. |
| `user_actor` | mapping \| `null` | The `UserSimulatorConfig` the conductor resolved: `mode`, `persona`, `backstory`, `scripted_flow`, `simulator`, `simulator_config`, `stop_tokens`, `stop_with_text`, `tool_turns`, `max_tool_steps`, `first_agent_message`. `null` under `agent_only`, which resolves no simulator at all. |

`interaction_mode` is what makes a `null` actor readable: it is the only thing
in the bundle that separates "no user actor by design" from a defect, since
`trajectory.yaml`'s `first_user_message_source` reads `pinned` for an
`agent_only` trial and for a conversational trial with a pinned opener alike.

`user_actor` records the resolution the run used, not what the pack declared —
a task declaring no `actors.user` records the defaults that applied
(`mode: llm`, `persona: cooperative`, `stop_tokens: ["###STOP###"]`,
`stop_with_text: deliver`, `tool_turns: shared`, `max_tool_steps: 10`), the same
way `tools`, `policies` and `model_config.<role>.resolved.*` read. `scripted_flow`
is recorded in full: it
drove the conversation, and a trial whose user turns were scripted has no other
record of what was said.

`user_actor` does not survive a `TaskConfig` reload; it is the record, not the
authoring. `TaskConfig` ignores unknown keys, so `TaskConfig(**task.yaml)` drops
it and resolves the default simulator — while `interaction_mode` and
`initial_user_message`, both `TaskConfig` fields, are picked back up.

### `model_config.<role>.resolved.*`

Computed by the orchestrator at trial-start via
[`tolokaforge.core.llm.presets.resolve_effective_preset`](../tolokaforge/core/llm/presets.py)
+ [`resolve_policy_names`](../tolokaforge/core/llm/presets.py)
+ [`resolve_context_controls`](../tolokaforge/core/llm/presets.py). Shape:

| Field | Values | Source |
|---|---|---|
| `effective_preset` | preset name from [`model_presets.yaml`](../tolokaforge_models/src/tolokaforge_models/data/model_presets.yaml) (e.g. `anthropic_claude_4_7`) or `"default"` on fallthrough | `resolve_effective_preset` |
| `schema_sanitizer` | `passthrough` \| `strict` | policy registry |
| `prompt_policy` | `none` \| `dict_map_hints` | policy registry |
| `content_policy` | `openai` \| `anthropic` \| `nova` \| `gemini` (every Gemini preset; wraps `$ref`-carrying tool results) | policy registry |
| `response_policy` | `standard` \| `unwrap_input` \| `array_dict_map` | policy registry |
| `reasoning_codec` | `none` \| `anthropic` \| `openai` \| `openai_summary_replay` \| `gemini` | policy registry |
| `cache_policy` | `none` \| `anthropic_ephemeral` | policy registry |
| `message_assembly_policy` | `null` \| `nova` (only `aws_nova` / `aws_nova_openrouter` carry `nova`; every other preset resolves to `null`) | policy registry |
| `assistant_text_policy` | `passthrough` (every shipped preset today; out-of-tree subclasses land via the `--presets-file` overlay) | policy registry |
| `reasoning_history` | `all` \| `none` \| `last` — the **effective** setting after the route has had its say, never `auto` | [`effective_reasoning_history`](../tolokaforge/core/llm/reasoning_history.py) |
| `observation_window` | integer \| `null` — how many of the most recent observations stayed full-length on the wire; `null` sends every observation in full | capability value |
| `observation_window_polling` | integer ≥ 1 — turns the window boundary held still before advancing; inert when `observation_window` is `null` | capability value |
| `tool_output_max_chars` | integer \| `null` — the per-model cap on one tool result the agent's model reads, after the run config's override (`null` when no preset names one or the config cleared it); per-tool caps a task declares compose with it and are not recorded here | capability value |
| `max_context_tokens`, `context_watermark` | integers \| `null` — when the conversation counts as full and is restarted; `null` never restarts it | capability values |
| `context_note` | `{request, resume, max_notes}` \| `null` — the texts of a restart from the model's own note; `null` restarts from a recap, where the two thresholds are set | capability value |

The context-control fields record what the trial **ran under**, which is
not always what its config asked for. `model_config.<role>.capabilities` carries
the request; `resolved.*` carries the resolution. `reasoning_history` is where
the two most often diverge: a codec that declares `forced_history` — the
Anthropic route does, because the provider requires thinking blocks to
round-trip intact — overrides the preset, so a config asking for `last` on that
route records `all` here. Comparing the two fields is the only way to assert
after a run that a requested setting survived.

`params_policy` is intentionally omitted from `resolved.*` — it is a
stateful [`GenerationParams`](../tolokaforge/core/llm/params_policy.py)
dataclass whose constructor kwargs already serialise alongside the
fingerprint via `agent.capabilities`, not a single-named policy.
Callers needing the full parameter block read that block directly.

`resolved` is the record, not a model-config field: a reader that rebuilds a
`ModelConfig` from a role block (offline judge replay does, for `judge`) drops
it first.

A reader that rebuilds model configs from a bundle (`task.yaml` `model_config`,
`judge_model_config.json`) refuses a key its `ModelConfig` does not declare, so
it must be at least as new as the engine that wrote the bundle.

The `judge` role (the run-level read-only rubric judge, `models.judge`) is
recorded symmetrically with `agent` / `user` — its own role block plus a
`resolved.*` fingerprint — so every grade bundle records which judge produced
it. It is `null` when the run configures no judge.

## `trials/{task_id}/{trial_index}/trajectory.yaml`

The trajectory carries only the message trace + per-trial metadata. The
agent and user-simulator system prompts live in
[`prompts.yaml`](#trialstask_idtrial_indexpromptsyaml); tool schemas in
[`tools_schemas.yaml`](#trialstask_idtrial_indextools_schemasyaml).

```yaml
task_id: "051fa6cb-..."
trial_index: 0
simulator_schema_version: 4
start_ts: "2026-01-01T12:00:00+00:00"
end_ts: "2026-01-01T12:05:00+00:00"
status: "completed"                                   # TrialStatus enum
termination_reason: "agent_done"                      # TerminationReason enum or null
grading_error: null                                   # why grading produced no verdict, or null
grading_judge_usage: null                             # judge spend before an ungradeable verdict, or null
grading_state_diff: null                              # DB diagnostic computed before judge failure, or null
grading_comparison_view: null                         # projected DB diagnostic, or null
snapshot_status:                                      # grade-bundle producer outcome; null when snapshot mode disabled or trial ended before grading
  outcome: "stored"                                   # stored | oversize | produce_failed | ungraded
  uri: "bundle://local_disk/f1c2..."                  # populated iff outcome == stored
  bundle_size_bytes: 128394
  cap_bytes: null                                     # populated iff outcome == oversize
  reason: null                                        # populated iff outcome == oversize | produce_failed
first_user_message_source: "pinned"                   # pinned | simulator | null
messages:
  - role: "user"
    content: "..."
    ts: "2026-01-01T12:00:00Z"
  - role: "assistant"
    content: "..."
    tool_calls: [...]
    reasoning:                                        # StructuredReasoning
      blocks:
        - type: "thinking"
          text: "Considering the best tool to call."
          signature: "EqoBCkgIARABGAIiQAK+..."
          encrypted_data: null
        - type: "redacted_thinking"
          text: ""
          signature: null
          encrypted_data: "EvwBCkgIARABGAIi..."
      summary: null   # null when blocks already cover the content (Plan B)
      budget_used: 512
    openrouter_generation_id: "gen-1787132417-e6DthuPJjrFMFf46ae5F"
    ts: "2026-01-01T12:00:01Z"
user_reply_guard_events:                              # [] on a trial no detector ever flagged
  - message_index: 2
    outcome: "refused"                                # delivered | refused
    rejected:
      - detector: "fourth_wall"
        reason: "self_identified_as_model"
        excerpt: "As an AI language model, I"
```

### Top-level fields

| Field | Type | When populated | Purpose |
|---|---|---|---|
| `simulator_schema_version` | `int` | always; [§ Schema Version Stamps](#schema-version-stamps) carries the current value | Monotonic; bump whenever the simulator prompt shape or the conversation context the simulator sees changes. Analytics consumers gate cross-run comparisons on this stamp. |
| `first_user_message_source` | `"pinned"`, `"simulator"`, or `null` | set once the turn loop delivers the first user message | Where the opening user turn came from. It is message index 0 unless the agent's opening line (`first_agent_message`) or a user's tool steps come first. `pinned` — the task's `initial_user_message`, delivered verbatim with no simulator dispatch; `simulator` — a user-simulator dispatch wrote it. Partitions a run's trials into authored-opener and generated-opener without re-reading the task pack. `null` means the trial never bootstrapped (it failed first), or the bundle was written before the key existed. A bootstrap the reply guard *refused* is one way to reach the first of those: it leaves the source `null` **and** records a `user_reply_guard_events` entry at the opening's `message_index` (0, or 1 after the agent's opening line) with `outcome: refused`, and that pair is the signature of a guard-refused opening. |
| `simulation_steps`, `environment_errors` | nonnegative integers, when configured | an opt-in half-duplex simulation budget ran | The final participant/ENV transition count and cumulative completed environment-error count (`environment_error` and `tool_error` replies). A batch of tool replies is one step, although multiple replies can each increase `environment_errors`. Both fields are absent on trials without this budget. |
| `messages[*].tool_status` | `ToolExecutionStatus`, when known | a TOOL message was emitted | The typed tool outcome. `environment_error` is a completed MCP reply with `isError: true`; its `content` is the raw environment text, even when it starts with `Error: `. `tool_error` is a call the tool ran and refused — an `isError: true` reply with `_meta` `tolokaforge/error_category: tool_error`, which is how `DomainToolRegistry` answers a `ToolError` — whose `content` is likewise the tool's own response. `invalid_arguments` is a call whose arguments were refused: by the schema before the tool ran (the feedback names the argument and the rule, never the submitted values), or by an MCP tool in a typed way (JSON-RPC `-32602`, or `isError: true` with `_meta` `tolokaforge/error_category: invalid_arguments`). Older messages without this field retain the legacy prefix-based trace fallback. |
| `user_reply_guard_events` | list of `{message_index, outcome, rejected[]}` | one entry per user turn the reply guard did not accept on its first generation | What a defective user turn cost. `[]` is the normal state — a turn accepted on its first generation records nothing. `outcome: delivered` means a later attempt passed the guard and the turn was delivered; `outcome: refused` means the attempt budget was spent, so no clean turn could be produced and the trial errored as a `harness_error`. `rejected` carries one `{detector, reason, excerpt}` per discarded attempt, in order, and is never empty — a turn that discarded nothing is recorded by the absence of an entry, not by an empty list. `detector` is the name the detector is registered under, and `excerpt` is the evidence that detector recorded, truncated to 200 characters — the matched phrase for `fourth_wall`, and for `scratchpad` the matched tag plus the text that follows it, because a bare think tag reads the same whether it leaked or was pasted. `message_index` is the position in `messages` the turn was **dispatched at** — for a turn whose accepted reply was a bare `###STOP###` under `stop_with_text: deliver`, and for a refused turn, that position holds the loop's own SYSTEM message rather than a USER turn. |
| `context_note_events` | list of `{message_index, cause, note, truncated, withheld_tool_call_ids}` | the preset declares `context_note` and the trial's window filled up; the key is absent otherwise | Each time the model was asked for a note to restart its conversation from. `message_index` is the `role: system` marker: after it the model had read only the opening messages, `note` and a user's message it had not answered. `note: null` means it wrote none and went on with its conversation as it was. `cause` is `watermark` or `overflow`. `truncated` marks a note cut at the output limit. `withheld_tool_call_ids` names the calls right before the marker whose results did not fit and which the model never read, although `messages` holds them. |
| `grading_error` | `str` or `null` | non-null when grading ran and refused to produce a verdict | The reason the grading substrate gave. Such a trial has no `grade.yaml` but keeps its own `status` / `termination_reason`, is counted in `total_trials` and `measured_trials`, and is excluded from `scored_trials`. `null` means grading either succeeded or was correctly not attempted — `grade.yaml`'s presence tells those two apart. |
| `grading_judge_usage` | mapping or `null` | a judge answered but gave no verdict, including one whose DB read could not reach the trial's state | Structured token/cost usage. It contributes to judge totals, budget stops and resume cost; an unanswered transport call leaves it `null` because its spend is unknown. |
| `grading_state_diff`, `grading_comparison_view` | mappings or `null` | DB replay finished before grading failed | Diagnostic DB evidence without an invented verdict. |
| `provision_stage` | `"materialise_run"`, `"provision"`, `"await_ready"`, `"reset_recipe"`, `"register_trial"`, `"cycle"`, or `null` | non-null iff `termination_reason == provision_error` | Which point of the provisioning lifecycle raised `ProvisionError`. `materialise_run` — the composition-plan validation refused the plan before any substrate work; `provision` — compose-up failed; `await_ready` — the readiness gate rejected the substrate; `reset_recipe` — the per-trial reset hook failed; `register_trial` — the runner-side arming step refused registration after `provision` + `await_ready` succeeded; `cycle` — a `ServiceLifecycleDispatcher` refused a between-trial cycle. The same value also lands on the per-trial [`metrics.yaml`](#provision-failure-bundle) as `error_stage`, so a reader of either artifact alone tells them apart. `null` on every trial whose termination reason is not `provision_error`. |
| `snapshot_status` | [`SnapshotStatus`](../tolokaforge/core/models/trajectory.py) mapping or `null` | non-null when the run enabled `grader.snapshot` and the trial reached the trial-end producer seam | The trial-end grade-bundle producer outcome — `outcome: stored` carries `uri` + `bundle_size_bytes`; `oversize` carries `bundle_size_bytes` + `cap_bytes` + `reason`; `produce_failed` carries `reason`; `ungraded` carries no side data. See [RUNNER.md § Snapshot bundle mode](RUNNER.md#snapshot-bundle-mode) for the producer lifecycle. `null` on a run with snapshot mode disabled or a trial that ended before grading. |

### `messages[*].reasoning.summary` — when populated

`StructuredReasoning.summary` is the **server-shipped abstract** — a
string distinct from the verbatim `blocks[*].text`. In production
transports (OpenAI / OpenRouter-routed Anthropic) the provider populates
the abstract from the same source as the blocks, so the codec drops it
to avoid doubling the on-disk reasoning footprint. Result:

* `summary == null` **when** `"\n\n".join(b.text for b in blocks if b.text) == server_summary` — the typical case for our routes today.
* `summary != null` **when** the provider ships a strictly distinct
  abstract (rare; reserved for direct-API paths). Consumers should fall
  back to `as_plain_text()` for a routing-agnostic projection.

### `messages[*].reasoning` — [`StructuredReasoning`](../tolokaforge/core/llm/reasoning.py)

| Block `type` | Source | `text` | `signature` | `encrypted_data` |
|---|---|---|---|---|
| `thinking` | Anthropic `message.thinking_blocks` with `type: "thinking"` | visible chain-of-thought (may be empty when `display="omitted"`) | base64-ish signature; MUST be echoed back verbatim to sustain interleaved thinking | `null` |
| `redacted_thinking` | Anthropic `message.thinking_blocks` with `type: "redacted_thinking"` | always `""` | `null` | opaque payload from `data` field |
| `summary_text` | OpenAI / Qwen / Grok `message.reasoning_content` | summary text | `null` | `null` |

The `reasoning` block is extracted by the provider-specific `ReasoningCodec`
registered on the preset (see
[`docs/LLM_LAYER.md`](LLM_LAYER.md) § `reasoning_codec`). Non-reasoning
models emit `reasoning: null`.

### The agent's opening line in `messages`

A task that declares `actors.user.first_agent_message`
([TASKS.md § The agent's opening line](TASKS.md#the-agents-opening-line)) has a
transcript that opens with that line, an assistant message with no `tool_calls`,
`reasoning` or `openrouter_generation_id`, ahead of the first user message:

```yaml
- role: "assistant"
  content: "Hi! How can I help you today?"   # the task's line, not a generation
- role: "user"
  content: "I need to change my trip."
```

`task.yaml`'s `user_actor.first_agent_message` says whether a trial ran with the
line. `metrics.turns` leaves it out, and the Langfuse projection records it as an
event rather than a generation; grading reads it as the agent's first message.

### A user's tool steps in `messages`

How a user simulator's own tool calls appear depends on its actor's `tool_turns`
([TASKS.md § User tool turns](TASKS.md#user-tool-turns)). Under `shared`, a user
message carries its `tool_calls` and its `content` ends with the results; no
`role: tool` message follows. Under `isolated`, each tool step is a user message
carrying the calls — its `content` is whatever text the model wrote with them,
often `""` — followed by one `role: tool` message per call, joined by
`tool_call_id` the way the agent's are:

```yaml
- role: "user"
  content: ""
  tool_calls:
    - {id: "call_7", name: "check_balance", arguments: {}}
  reasoning: null            # the step's own reasoning, when the model produced any
- role: "tool"
  content: "balance: 12.50"  # "Error: …" when the call failed
  tool_call_id: "call_7"
- role: "user"
  content: "It says 12.50."  # the turn the agent read
```

The agent was sent neither message of the step. A step's results are not capped by
`tool_output_max_chars`, which bounds what the agent's model reads. `tool_log.yaml`
records the step's calls with `executor: user`.

### `messages[*].openrouter_generation_id`

OpenRouter's id for the generation that produced this message, so an assistant
turn can be joined back to the routing decision behind it —
`https://openrouter.ai/api/v1/generation?id=<id>` reports which upstream
provider actually served that turn. Populated on assistant messages produced by
an OpenRouter-routed call; `null` on every other role and every other route (no
other provider sends the header it is read from). The same ids are indexed
trial-level in [`metrics.yaml`](#trialstask_idtrial_indexmetricsyaml) as
`openrouter_generation_ids`. See [LLM_LAYER.md](LLM_LAYER.md:1) § OpenRouter
generation ids.

## `trials/{task_id}/{trial_index}/tool_log.yaml`

The trial's ordered tool-call record — one
[`RecordedToolCall`](../tolokaforge/runner/models.py) per attempted call, in
`sequence` order, as a plain YAML list:

```yaml
- call_id: toolu_01Hx…
  sequence: 0
  tool_name: http_request
  arguments:
    url: http://app-service:8000/lots/7
    method: GET
  executor: agent
  status: success
  output: |-
    Status: 200
    Response (JSON):
    {'lot_id': 7, 'lot_code': 'LOT-1007', …}
  latency_seconds: 0.183
  timestamp: '2026-07-28T14:12:03.881000+00:00'
```

This is the **grader's** view of the trial, where `trajectory.yaml` carries the
model's. Four of its fields are unreachable from a message trace: `status`,
`executor` (agent vs user simulator is invisible in a transcript),
`latency_seconds`, and `sequence` (trial-wide order *across* executors). `output`
is the tool's own text, untruncated — on a failed call, its own failure text,
which the agent-facing `role: tool` message carries behind an `Error: ` prefix
for infrastructure failures. A completed MCP reply with `isError: true` is
recorded as `environment_error`; its output and TOOL-message text are the
environment's exact response, without an additional prefix; so is a `tool_error`, an
`isError: true` reply whose `_meta` carries `tolokaforge/error_category: tool_error` (the
tool ran and refused the request — a `ToolError`). A reply that declares
the arguments refused (JSON-RPC `-32602`, or `isError: true` with `_meta`
`tolokaforge/error_category: invalid_arguments`) is recorded as
`invalid_arguments`, with the environment's response as its output; the agent
reads that response behind the `Error: ` prefix, like any refused call.

`call_id` is the trial's **episode-unique** tool-call id — the same value the
matching `tool_calls` entry and `role: tool` message in `trajectory.yaml` carry,
since the agent loop assigns it before any of the three is written. For a
provider that mints a unique id per call it is that provider's own id; for one
that numbers its calls within a turn, and so emits the same id in two turns, the
second occurrence is written `<id>#2` ([GRADING.md
G3](GRADING.md#guarantees)). Nothing parses it — it is compared for equality —
so `#` is inert wherever the id travels.

A **sidecar** rather than a key on `trajectory.yaml`: the record repeats every
tool's output, which on a tool-heavy trial is most of the bundle, so whoever
reads only the message trace pays nothing for it.

Read it back with `read_recorded_tool_log(trial_dir)`
([`tolokaforge/core/output/artifacts.py`](../tolokaforge/core/output/artifacts.py)),
which returns the calls **and whether the file was there** — two states a consumer
must keep apart:

| on disk | reads back | means |
|---|---|---|
| absent | `([], False)` | the bundle carries no record; a check over `status`, `executor` or `latency_seconds` is undecidable on it |
| `[]` | `([], True)` | the trial called no tool |

There is a third outcome, decided before the file is touched at all: a bundle
whose `metrics.yaml` carries a [`redaction`
stamp](#redaction--the-bundles-own-account-of-what-a-policy-rewrote) raises
`RedactedBundleError`. The check precedes the read so a redacted bundle that
wrote no `tool_log.yaml` is refused rather than read back as a trial that called
nothing.

Absence is the permanent shape of a bundle written before this artifact existed —
not an error, and not the same fact as an empty trial. A present file that does
not read as a list of recorded calls raises, naming the path — including the
truncated YAML an interrupted run leaves, which must never fall through to the
absent reading and report a broken record as a bundle written before records
existed.

The [provision-failure bundle](#provision-failure-bundle) carries no
`tool_log.yaml`: the trial body never ran, so there is no record to write.

## `trials/{task_id}/{trial_index}/env.yaml`

```yaml
agent: {...}       # Agent-side database state
user:
  device: {...}    # User device state
db: {...}          # Full database state
filesystem: {...}  # File system state
mock_web_url: "..."
agent_visible_dir: /work
final_state_error: "..."  # only when the runner's final state could not be captured; agent / user / db are then absent
environment:       # present only for manifest-driven trials (see below)
  network_policy: no_internet
  runner_service: runner
  services:
    app-db:
      image: postgres:16
      pinned: true
      isolation: reset
      reset_seed: baseline
      dsns: []
      mounts:
        - /docker-entrypoint-initdb.d/init.sql:ro
    app-service:
      image: tolokaforge-runner:0.5.0
      pinned: true
      isolation: shared
      reset_seed: null
      dsns:
        - postgresql://app:***@app-db:5432/mfg
      mounts:
        - /srv/app/main.py:ro
```

Free-form snapshot of the environment state at trial end. Adapters /
tasks control the shape; no schema version attached.

It is a plain mapping, so a redacting artifact-write policy reaches it: values
under credential-named keys are replaced at every nesting level, and the file is
named in `metrics.yaml`'s [`redaction`
stamp](#redaction--the-bundles-own-account-of-what-a-policy-rewrote). Under the
default policy the snapshot is written exactly as the adapter composed it.

### A final state delivered by reference (ADR-0069)

A trial the run delivers by reference (`compute.trial_data_delivery: mount`) has
its runner write the
final database state to a file, which the engine checks and copies into the
bundle as `final_state.json` without parsing it. `env.yaml` then stays small:
it carries the entries that do not come from the database and a reference in
place of `agent`, `user` and `db`.

```yaml
final_state:
  file: final_state.json
  sha256: 3f1c…        # lowercase hex SHA-256 of final_state.json
  size: 1433600000     # its size in bytes
filesystem: {...}
agent_visible_dir: /work
environment: {...}
```

`final_state.json` is the JSON object `GetState` would have returned inline
(`{"table_name": [records...], ...}`) — the `db` view. A reader that wants the
inline shape calls `tolokaforge.core.output.artifacts.read_final_env_state`,
which checks the file against the reference and rebuilds `agent`, `user` and
`db` from it. When the capture fails, `final_state_error` is recorded and there
is no `final_state` reference, as for an inline capture.

The engine never parses the file, so a redacting artifact-write policy cannot
reach inside it: under such a policy `final_state.json` is withheld, named in the
stamp's `omitted`, and `env.yaml` keeps the reference. Deliver the state inline
when the bundle must carry a redacted copy of it.

### `environment` — resolved environment identity

Manifest-driven trials (a task carrying an `environment_manifest`, i.e.
Project-layer / multi-container substrates) record the resolved
environment identity under `environment`. The block is a pure function of
the trial's `EnvironmentManifest`, so it is available for post-mortems
even after a per-trial stack is torn down. Trials without a manifest
(run.yaml-only / JSON-DB tasks) omit the key entirely.

Top-level keys:

| Key | Meaning |
|---|---|
| `network_policy` | Run-level network posture (`no_internet` / `limited_internet` / `full_internet`) |
| `runner_service` | Compose service the runner executes inside |
| `services` | Per-service identity, keyed by compose service name |

Each `services.<name>` entry:

| Field | Meaning |
|---|---|
| `image` | Resolved image reference after `${VAR}` / `${VAR:-default}` substitution from `stack_inputs` |
| `pinned` | `true` when the resolved image carries a digest or a non-floating tag |
| `isolation` | `shared` / `reset` / `ephemeral`; services absent from the manifest default to `ephemeral` |
| `reset_seed` | Seed name for a `reset` service, else `null` |
| `dsns` | Connection strings from the service's compose `environment`, each with any embedded password replaced by `***` |
| `mounts` | Container-side mount targets (`<target>:<mode>`); host source paths are omitted |

DSN passwords are redacted and host mount sources are never recorded, so
the block is safe to share and stable across hosts.

## `trials/{task_id}/{trial_index}/metrics.yaml`

`usage` is a nested block that carries the full
[`tolokaforge.core.llm.usage.Usage`](../tolokaforge/core/llm/usage.py:1)
dataclass. Anthropic cache counters + reasoning-budget spend are
first-class fields; a `provider_raw` dump of the litellm usage block is
included for forensics. Each LLM API call is also recorded in
`usage.calls[]` as a `ProviderRawCall` carrying its `role` (the actor whose
loop issued the call — `"agent"` for the agent loop and the summarizer,
`"user"` / `"judge"` / `"grader"` for the other actors), the `model` slug it
was served by (null only on records built without a serving client), its
per-call tokens, `cost_usd`, `cost_source` (`"litellm"` / `"local"` /
`"unknown"`), `latency_s`, `gateway_route` + `gateway_route_kind`
(`"exact"` / `"wildcard"`, the serving-path provenance when the call went
through an LLM gateway, else null), and `openrouter_generation_id` — the
trial-level `cost_usd` is the sum of those entries. `billed_cost_usd` rides
beside `cost_usd` and feeds nothing in the bundle: what the response's usage
block states the call was charged (OpenRouter's `usage.cost`, plus the
upstream's bill on a BYOK call), null on a route that states none. A bundle
written before it existed has no such key and loads it as null. See
[LLM_LAYER.md](LLM_LAYER.md) § "Billed cost".

The trial-level `cost_usd`, `usage`, `openrouter_generation_ids`, and
`api_calls` sum across **every in-trial actor role**, not the agent alone: an
LLM-mode user simulator's replies are folded into the same counters, so a
conversational trial's `cost_usd` includes the user's spend and its
`usage.calls[]` carries the `role: "user"` rows. A scripted or mock simulator
issues no LLM call (its reply carries an empty `calls`), so it adds nothing —
scripted and `agent_only` trials record zero user spend. The user simulator's
`openrouter_generation_id` is recoverable only here, via
`openrouter_generation_ids` and the matching `usage.calls[role == "user"]` row;
the USER transcript `Message` carries no generation id.

`harness_stdout_dialect` names the coding-harness stdout dialect `turns` and
`usage` were read from, and is `null` whenever they are the engine's own
measurements. A harness trial runs the CLI as one tool call, so the engine
issues no LLM request and measures no usage of its own; where the CLI prints
its own totals they are parsed from the captured stream and replace the
single-tool-call artefacts a reader would otherwise see (`turns: 1`, a null
cost, an empty usage block). Those counts are then the CLI's accounting — its
internal turn count, and its own token totals — which is why the dialect
travels with them. `usage.prompt_tokens` is the prompt total with cache reads
and writes included, on the same basis as an engine-loop trial's, because the
parsers normalise the CLIs' differing conventions (`claude-code` prints the
non-cached remainder beside its cache counters, as does `opencode`;
`codex`'s `input_tokens` already includes them). `api_calls` stays `0` on that path, because the engine
made none. A harness whose CLI prints no totals keeps the artefact shape and a
`null` dialect, so "not measured" is never reported as a measured zero.

`harness_usage_source` names the **non-stdout tap** `usage` and `cost_usd` were
measured at — `"middleware_proxy"` today — and is `null` everywhere else. Some
CLIs print no token counts at all (`kimi-code` prints none), so their tokens
are recovered from the provider traffic: the request middleware the harness
routes through records one usage block per provider response, and those records
sum to one per-trial total, priced through the same table. **The CLI's printed
totals win where both exist**, and the wire records fill in only where the CLI
reported no token counts. The other order is defensible for spend — a proxy on
the wire counts retries a CLI's end-of-run summary may fold away — but the two
cannot both appear today: `kimi-code` is both the only proxied harness and the
only one that prints no usage, so the precedence never arbitrates. This field is
complementary to `harness_stdout_dialect`, not parallel: that one names which
CLI grammar was parsed and is non-null whenever a CLI printed anything at all
(turns included), while this one names which tap measured the tokens when no CLI
did. So a stdout-sourced usage block leaves it `null`. Read together: dialect
set and this `null` means the tokens (if any) are the CLI's own; this set means
they are the wire's; both `null` means they are the engine's own. Absence is
routine and silent — a harness with no middleware, or a CLI that made no
provider call, leave the trial's accounting exactly as it was, and a malformed
record is skipped rather than failing the trial. The records are read back out
of the trial container while it is still up, because the runtime mounts the
directory they are written into from a per-trial context copy it deletes at
teardown; that read is engine instrumentation and is never part of `tool_calls`
or [`tool_log.yaml`](#trialstask_idtrial_indextool_logyaml).

`pricing_basis` and `pricing_key` record what that price was computed *from*:
the four per-million rates the row carried, and the key that actually decided
the lookup. They are populated on a coding-harness trial and empty elsewhere,
because an engine-loop trial's cost is assembled per call by the cost ladder
rather than from one row. They exist because a cost without its rates cannot be
corrected, only re-earned — when the bundled table was found 16 days behind its
source, re-pricing the affected runs meant reconstructing rates by hand. With
the basis on the trial, a corrected table re-prices any recorded run from its
own bundle. `pricing_key` is the *resolved* key rather than the configured
model, since normalisation strips `openrouter/` and can infer a vendor
namespace, so the row billed is routinely not the one the config appears to
name.

`cost_usd` on a harness trial is **the engine's price for those tokens**, from
the same bundled pricing table the engine-loop cost ladder falls back to — not
the figure the CLI printed. The CLIs report different subsets (`claude-code`
reports a cost, `codex` reports tokens and no cost, `opencode` reports both
per step, `kimi-code` reports neither), so taking each vendor's own number
would compare one vendor's
billing against another's inside a single cross-mode comparison. Pricing the
tokens ourselves gives every arm one pricing authority.
`harness_reported_cost_usd` carries what the CLI said it billed wherever it
said anything, as the cross-check: a material divergence from `cost_usd` means
either a wrong row in the pricing table or a vendor billing surprise, and a
reader of `cost_usd` alone could tell neither. Both are `null` on every
engine-loop trial. A model absent from the pricing table leaves the CLI's own
figure in `cost_usd` (and repeats it in `harness_reported_cost_usd`) rather
than zeroing it; a CLI that reported no tokens at all leaves `cost_usd`
untouched, because there is nothing to price.

`openrouter_generation_ids` lists every OpenRouter generation id the trial's
agent calls returned, in call order; `usage.calls[*].openrouter_generation_id`
is the same value attributed to its individual call. Each id resolves at
`https://openrouter.ai/api/v1/generation?id=<id>` to the upstream provider that
actually served that call, so a result suspected of being a routing artefact can
be checked after the fact instead of re-run. Both are `null` / empty for every
non-OpenRouter route — no other provider sends the header they are read from —
so the list is shorter than `api_calls` whenever a call went elsewhere. The two
surfaces are **not** positionally aligned: a response that returned the
`x-generation-id` header but no usage block contributes an id to the flat list
and no entry to `usage.calls`, so the flat list can be longer than `usage.calls`
too. Consumers that need per-call attribution read `usage.calls`; consumers that
need "did this trial reach OpenRouter at all" read the flat list. See
[LLM_LAYER.md](LLM_LAYER.md:1) § OpenRouter generation ids.

`reasoning_recovered_by_fallback` counts the calls whose readable reasoning the
preset's `reasoning_codec` does not read and the engine kept anyway. Nothing was
lost on those calls — the trajectory carries the reasoning either way — but the
preset is routed too narrowly, and the next model landing on the same glob will
be too. `reasoning_channel_unknown` counts the calls the provider charged
reasoning tokens for while reasoning arrived in no channel the engine knows
about: the one remaining way to actually lose it. An opaque
`reasoning.encrypted` payload counts as neither, because it arrived somewhere
known and holds no text anyone could keep.

`reasoning_replay_dropped` is `true` when reasoning *was* captured and then not
sent back on the next request, so the model saw a history in which it had never
reasoned. Not automatically a defect — OpenAI refuses echoed reasoning — but it
is how that case is told apart from the one that cost
`moonshotai/kimi-k2.7-code` roughly half its Terminal-Bench score. See
[LLM_LAYER.md](LLM_LAYER.md:1) § Reasoning that never reaches the model back.

`cost_cache_rate_fallback` is `true` when at least one of this trial's calls
was priced off the bundled table (`cost_source: local`), reported non-zero
`cache_read_input_tokens` / `cache_creation_input_tokens`, and resolved to a
pricing row carrying no rate for them — those tokens were then billed at the
row's `input` rate, so `cost_usd` is an **overestimate of unknown size**
(the size depends on the trial's cache-read share, which for a coding-harness
trial is routinely 75 % of the prompt). Consumers comparing spend across
models must exclude or re-price such trials rather than averaging them in.
`false` for every litellm-priced call (litellm's figure, already
cache-aware) and for every model whose row carries its cache rates. The
same-model-two-spellings inventory behind this is recorded in
[`tests/unit/test_pricing_known_duplicate_spellings.py`](../tests/unit/test_pricing_known_duplicate_spellings.py);
the run-start half of the signal is the warning `Orchestrator.load_tasks`
emits per configured role. Supplying the real rates through
[`observability.pricing_overlay_path`](CLI.md#custom-pricing-overlay) clears
both. The field is optional and absent-by-default, so it carries no bundle
stamp bump: a bundle written before it reads `false`.

`cost_by_role` and `cost_by_role_model` break the trial's `cost_usd` and tokens
down by actor role. `cost_by_role` carries one row per role (sorted by role);
`cost_by_role_model` resolves the same spend to `(role, model)` rows (sorted by
role then model). Both are **derived** from `usage.calls` and then reconciled
against `cost_usd`, so `sum(row.cost_usd for row in cost_by_role) == cost_usd` on
every trial: a coding-harness trial issues no per-call records yet carries a
`cost_usd` (the engine's price for the CLI-reported tokens), and that residual —
`cost_usd` minus the summed call costs, with the matching flat-token residual —
lands on the `agent` row at the agent model. On an engine-loop trial the residual
is float noise and no synthetic row is added; a `null` `cost_usd` leaves both
lists purely call-derived. These cover the **in-trial** actor roles only — the
`agent` loop (summarizer included) and the LLM-mode `user` simulator. The judge
is not an in-trial actor: its cost lives in [`grade.yaml`](#trialstask_idtrial_indexgradeyaml)
`judge_usage`, not in `usage.calls`, so no `judge` row appears here — it is
synthesised only at the run level in `aggregate.json`'s `total_cost_by_role` (see
[`docs/ANALYTICS.md`](ANALYTICS.md:1) § `aggregate.json`). Each row's `model` is
the client slug the calls were served by, `null` only for a call built without a
serving client.

To help analytics consumers detect schema evolution, a trial-level metrics file
written by `write_metrics` includes a root-level `schema_version: 9` marker. The
one shape that carries no marker is a `metrics.yaml` the writer created for the
redaction stamp alone, where the caller wrote no metrics of its own (see
[`redaction`](#redaction--the-bundles-own-account-of-what-a-policy-rewrote)) —
such a bundle is refused offline anyway. Generation 9 bundles of a trial the run
delivered by reference (`compute.trial_data_delivery: mount`) carry the final database state as
[`final_state.json`](#a-final-state-delivered-by-reference-adr-0069) beside an
`env.yaml` that references it; every other generation-9 bundle is shaped as in
generation 8. Generation 8 bundles record each tool's
`mutates_state` declaration on its
[`tools_schemas.yaml`](#trialstask_idtrial_indextools_schemasyaml) entry, and the
judge customization a trial was graded under as
[`judge_inputs.yaml`](#trialstask_idtrial_indexjudge_inputsyaml) `customization`.
Generation 7 bundles record what became
of the reasoning the trial was billed for: `reasoning_recovered_by_fallback`,
`reasoning_channel_unknown`, `reasoning_replay_dropped`, and `capture_only` on
any reasoning a reader rather than a codec produced. Generation 5 bundles report a
coding-harness trial's `turns` and `usage` from the CLI's own totals wherever
the CLI prints them, instead of the single-tool-call artefacts (`turns: 1`, a
null cost, an empty usage block) every such trial carried through generation 4;
`harness_stdout_dialect` names where those numbers came from and is `null`
whenever they are the engine's own. Their `cost_usd` on that path is the
engine's own price for those tokens rather than the CLI's figure, which
generation 5 records beside it as `harness_reported_cost_usd`. Where the CLI
printed no token counts at all, generation 5 recovers them from the request
middleware's per-response usage records and stamps `harness_usage_source` with
the tap that measured them. Generation 4
and later bundles carry the trial's tool-call record as
[`tool_log.yaml`](#trialstask_idtrial_indextool_logyaml). They carry no
`grade.yaml` in two cases — the trial was aborted by infrastructure before the
agent ran, or grading ran and refused to produce a verdict — so a reader must
not assume the file is there, and must read `trajectory.yaml`'s `grading_error`
to tell the two apart.

```yaml
latency_total_s: 174.14
turns: 14                  # agent generations; the agent's opening line is not one
api_calls: 14
usage:
  prompt_tokens: 2006
  completion_tokens: 300
  reasoning_tokens: 250
  cached_tokens: 1920
  cache_creation_input_tokens: 0
  cache_read_input_tokens: 1920
  provider_raw: {...}      # raw litellm usage block for the last call
  calls:                   # one ProviderRawCall per LLM API call
    - prompt_tokens: 256
      completion_tokens: 18
      cached_tokens: 0
      reasoning_tokens: 0
      cache_creation_input_tokens: 0
      cache_read_input_tokens: 0
      cost_usd: 0.00912
      cost_source: litellm
      latency_s: 1.23
      gateway_route: openrouter/anthropic/claude-sonnet-4.6
      gateway_route_kind: exact
      openrouter_generation_id: gen-1787132417-e6DthuPJjrFMFf46ae5F
      billed_cost_usd: 0.00912    # what the response stated it was charged; null when it states none
openrouter_generation_ids:   # one per OpenRouter-served call, in call order
  - gen-1787132417-e6DthuPJjrFMFf46ae5F
cost_usd: 0.127055
cost_by_role:                # per-role breakdown; sum of cost_usd == cost_usd above
  - role: agent
    cost_usd: 0.107055
    prompt_tokens: 1806
    completion_tokens: 260
    reasoning_tokens: 250
    cached_tokens: 1920
    cache_creation_input_tokens: 0
    cache_read_input_tokens: 1920
  - role: user
    cost_usd: 0.02
    prompt_tokens: 200
    completion_tokens: 40
    reasoning_tokens: 0
    cached_tokens: 0
    cache_creation_input_tokens: 0
    cache_read_input_tokens: 0
cost_by_role_model:          # the same spend resolved to (role, model) rows
  - role: agent
    model: openrouter/anthropic/claude-sonnet-4.6
    cost_usd: 0.107055
    prompt_tokens: 1806
    completion_tokens: 260
    reasoning_tokens: 250
    cached_tokens: 1920
    cache_creation_input_tokens: 0
    cache_read_input_tokens: 1920
  - role: user
    model: openrouter/openai/gpt-4.1-mini
    cost_usd: 0.02
    prompt_tokens: 200
    completion_tokens: 40
    reasoning_tokens: 0
    cached_tokens: 0
    cache_creation_input_tokens: 0
    cache_read_input_tokens: 0
harness_stdout_dialect: null       # non-null only when a coding-harness CLI reported its own totals
harness_usage_source: null         # non-null only when the tokens were measured on the wire, not printed by the CLI
harness_reported_cost_usd: null    # what that CLI said it billed, where it said anything
cost_cache_rate_fallback: false
reasoning_recovered_by_fallback: 0 # readable reasoning the preset's codec does not read, kept anyway
reasoning_channel_unknown: 0       # billed for reasoning that arrived in no channel we know
reasoning_replay_dropped: false    # reasoning was extracted and then never sent back
tool_calls: 7
tool_commands: 11                  # shell commands issued; a batching tool makes one call carry several
tool_success_rate: 1.0
stuck_detected: false
tool_usage:
  - tool_name: "create_order"
    call_count: 2
    success_count: 2
    error_count: 0
    total_duration_s: 1.84
  - tool_name: "get_user_details"
    call_count: 2
    success_count: 2
    error_count: 0
    total_duration_s: 0.42
rate_limit_retries: 0
rate_limit_wait_s: 0.0
rate_limit_first_ts: null
rate_limit_last_ts: null
rate_limit_by_role_model: []
probe_successful_calls: 0
probe_success_duration_s: 0.0
probe_prompt_tokens: 0
probe_completion_tokens: 0
probe_bucket_width_s: 0
probe_dropped_buckets: 0
probe_buckets: []
```

`tool_usage` rolls up the trial's recorded tool calls by tool name, sorted by
name, and its field names match the
[`ToolUsage`](../tolokaforge/core/models.py) model so a consumer can
`model_validate()` the round-trip. `success_count` counts calls whose recorded
status is `success`; every other status — including a call the executor refused
before it reached the tool — counts as an error. `total_duration_s` sums the wall
time measured around each call, failures included.

`tool_usage` is a roll-up, not the record: the per-call `output`, `status`,
`executor` and `latency_seconds` it aggregates live in
[`tool_log.yaml`](#trialstask_idtrial_indextool_logyaml).

`tool_commands` counts the shell commands behind those calls. A tool whose
argument is an array of commands records one `tool_calls` entry for the whole
array and one `tool_commands` entry per element; every other call contributes
one to each. `tool_commands / turns` therefore reads as work per turn whichever
shell tool a run selected, while `tool_calls / turns` does not.

`tool_calls`, `tool_commands` and `tool_success_rate` count the **agent's**
calls — the same
scoping stuck detection and `transcript_rules.tool_expectations` apply, so a
trial whose user actor called a tool of its own does not read as the agent having
used one. `tool_usage` and `tool_log.yaml` carry every executor's calls, so on a
task declaring `tools.user.enabled` the roll-up's call counts sum to more than
`tool_calls`; `tool_log.yaml` is the only one of the three that says which
executor made each call.

Semantics per `usage` field (see
[`docs/LLM_LAYER.md`](LLM_LAYER.md:1) § `usage` for the provider-routing
table):

| Field | Populated by | Meaning |
|---|---|---|
| `prompt_tokens` | every provider | Total input tokens counted toward billing |
| `completion_tokens` | every provider | Total generated tokens |
| `reasoning_tokens` | providers with thinking | `completion_tokens_details.reasoning_tokens` (thinking-budget spend) |
| `cached_tokens` | OpenAI + Anthropic | `prompt_tokens_details.cached_tokens` (generic cache hit) |
| `cache_creation_input_tokens` | Anthropic | Tokens written to the ephemeral cache this call |
| `cache_read_input_tokens` | Anthropic | Tokens re-used from the ephemeral cache this call |
| `provider_raw` | — | Best-effort dump of the *last* call's raw usage block |

### `redaction` — the bundle's own account of what a policy rewrote

Every mapping the writer puts on disk — tool-call arguments, the final environment
snapshot, the task snapshot, the tool schemas, the verdict's diff and check
details, each structured log record — passes through a redaction policy
([`tolokaforge/core/redaction.py`](../tolokaforge/core/redaction.py)) on its way
to disk. The default policy rewrites nothing and this key is **absent** — which is
what every bundle a shipped run produces carries, since no run config selects
another policy (see [`docs/SECURITY.md`](SECURITY.md:1) § Artifact-Write
Redaction). Under a redacting policy the writer stamps what it did:

```yaml
redaction:
  policy: sensitive_keys
  artifacts:
    - env.yaml
    - grade.yaml
    - logs.yaml
    - task.yaml
    - tool_log.yaml
    - tools_schemas.yaml
    - trajectory.yaml
  omitted:
    - judge_inputs.yaml
    - judge_trajectory.yaml
```

| Field | Meaning |
|---|---|
| `policy` | The policy that wrote this bundle, from a closed vocabulary (`sensitive_keys` is the only redacting member today) |
| `artifacts` | The files this bundle carries whose credential-named values were rewritten, sorted |
| `omitted` | The files the policy withheld entirely rather than rewrote, sorted |

Both lists are accumulated as the bundle is written, not declared ahead of time,
so they name only files this bundle actually holds — on the [provision-failure
bundle](#provision-failure-bundle) `artifacts` is `[trajectory.yaml]` alone.

**The stamp is a property of the writer.** The moment a policy rewrites or
withholds anything, the writer puts the stamp here — creating `metrics.yaml`
where the caller writes no metrics of its own, which is what judge replay does
when it writes a grade and its provenance into a replay directory. Such a file
carries the stamp and **no `schema_version`**, since no metrics were composed for
it — its `artifacts` names `grade.yaml`, the one file that path writes through the
policy, and its `omitted` names both judge sidecars. Where the stamp cannot be written
at all, the writer removes the artifacts it rewrote rather than leave them reading
as faithful ones.

**A stamped bundle is refused by every offline grading command.** The arguments it
carries are not the arguments the agent sent, so a trace-check constraint over a
rewritten argument would fail as *decided* rather than undecidable — a confident
wrong answer. `retrace`, `rejudge`, `curate` and `reconcile` therefore refuse a
stamped bundle by name instead of grading it (see
[`docs/TRACE_REPLAY.md`](TRACE_REPLAY.md:1),
[`docs/JUDGE_REPLAY.md`](JUDGE_REPLAY.md:1) and
[`docs/RUBRIC_MIGRATION.md`](RUBRIC_MIGRATION.md:1)). A stamp that is present and
does not parse is refused too, rather than read as an absent one.

### `rate_limit_*` / `probe_*` — rate-limit probe accounting

Populated only by runs with
[`orchestrator.rate_limit_probe.enabled: true`](CONFIG.md:1); zero / `null` /
empty on every other run.

Two prefixes, two censuses of the same mode. `rate_limit_*` is the **failure**
side (429 retries and the sleep they cost); `probe_*` is the **success** side
(goodput, served concurrency, tokens). Both are needed — see
[Why both censuses](#why-both-censuses) below.

| Field | Meaning |
|---|---|
| `rate_limit_retries` | 429 retries the probe absorbed across every LLM call in the trial (agent + user simulator) |
| `rate_limit_wait_s` | Summed retry sleep scheduled for those retries |
| `rate_limit_first_ts` / `rate_limit_last_ts` | UTC timestamps bracketing the window the trial spent blocked on 429s. The **429** window — successful calls do not move it |
| `rate_limit_by_role_model` | Both censuses split per `(role, model)`; every flat field above and below is the sum across these rows |
| `probe_successful_calls` | LLM calls that returned a result. `>=` the number of `usage.calls` rows: a call whose provider returned no usage block still succeeded but adds no usage row |
| `probe_success_duration_s` | Summed client-observed duration of those successful calls |
| `probe_prompt_tokens` / `probe_completion_tokens` | Tokens the provider reported for those successful calls |
| `probe_bucket_width_s` | Width of a `probe_buckets` window, seconds — the denominator of every per-window rate |
| `probe_dropped_buckets` | `(role, model, window)` **rows** refused by `max_buckets` — the same unit as the cap, so one window lost on a two-role trial counts 2. Non-zero means `probe_buckets` is a truncated *prefix* and only the flat / per-`(role, model)` totals are complete |
| `probe_buckets` | The same counters per `(role, model, absolute window)`, sorted by window then role then model |

```yaml
rate_limit_retries: 4
rate_limit_wait_s: 60.0
rate_limit_by_role_model:
  - role: agent
    model: openrouter/deepseek/deepseek-v3.2-exp
    retries: 3
    wait_s: 45.0
    first_ts: "2026-07-29T10:00:00Z"
    last_ts: "2026-07-29T10:00:30Z"
    successful_calls: 18
    success_duration_s: 214.5
    prompt_tokens: 369857
    completion_tokens: 4120
  - role: user
    model: openrouter/anthropic/claude-sonnet-4.6
    retries: 1
    wait_s: 15.0
    first_ts: "2026-07-29T10:01:00Z"
    last_ts: "2026-07-29T10:01:00Z"
    successful_calls: 9
    success_duration_s: 11.2
    prompt_tokens: 89984
    completion_tokens: 380
probe_successful_calls: 27
probe_success_duration_s: 225.7
probe_prompt_tokens: 459841
probe_completion_tokens: 4500
probe_bucket_width_s: 30
probe_dropped_buckets: 0
probe_buckets:
  - bucket_start_ts: "2026-07-29T10:00:00Z"
    role: agent
    model: openrouter/deepseek/deepseek-v3.2-exp
    successful_calls: 12
    success_duration_s: 138.0
    prompt_tokens: 240110
    completion_tokens: 2700
    retries: 3
    wait_s: 45.0
  - bucket_start_ts: "2026-07-29T10:00:30Z"
    role: agent
    model: openrouter/deepseek/deepseek-v3.2-exp
    successful_calls: 6
    success_duration_s: 76.5
    prompt_tokens: 129747
    completion_tokens: 1420
    retries: 0
    wait_s: 0.0
```

The `(role, model)` breakdown exists because the roles are different models: in
an arena config the agent is the model under test and the user simulator is a
fixed, unrelated one, so a single flat counter blends a measured model's numbers
with an unmeasured one's. `Metrics.usage` cannot substitute — `usage.calls`
records only **served** responses, so the 429 / retry / wait census this
breakdown carries is absent from it. Successful-call goodput per model is
derivable from `usage.calls` (each record now carries its actor `role`), but the
retries and wait time that mark a rate-limited run are not. Rows are sorted by
`(role, model)`.

`model` is the raw provider-qualified slug the client called. Grouping slugs into
an upstream-provider taxonomy is the consumer's job. Attributing a 429 to the
specific OpenRouter upstream that served the request is **not** available here —
`provider` is `openrouter` for every role in an OpenRouter-routed config, and the
engine does not capture the upstream identity.

`latency_total_s` is trial wall time and therefore *includes*
`rate_limit_wait_s`. A non-zero `rate_limit_wait_s` is the mechanical marker
that this trial's latency figures are not comparable with a normal run's, and
that the run must not produce a leaderboard number. The zero case proves nothing
about the *mode*: a probe that found headroom looks exactly like a normal run on
the 429 census.

#### Why both censuses

The 429 count alone is not a measurement:

- It is **schedule-dependent**. It counts how often *your* clients chose to poll,
  which is why the retry interval is fixed — `retries / (1 / retry_interval_s)`
  recovers blocked client-time only because the interval is constant.
- It is **silent for some providers** — a provider can throttle by slowing calls
  down instead of rejecting them, and then the 429 census shows no ceiling at all
  while goodput and latency both do.

`probe_success_duration_s / wall_seconds` is the Little's-law in-flight
concurrency the provider actually served. It is computed on **successful calls
only**, which is what makes it schedule-independent.

#### Field observations

The single record of the measurements the design above is justified by. The code
and the rest of these docs state the *invariants* and point here rather than
restating figures that a second probe run will change.

| Observation | Measured |
|---|---|
| Silent throttling — a provider can hold the 429 count at zero and pay for it in latency instead | A model with no provider pin produced **zero** 429s across four probe runs up to **33k input tokens/s**, while per-call latency inflated **41 %**. Only goodput and latency showed the ceiling. |
| Non-stationarity — a cumulative average reports neither end of a decay, which is why `probe_buckets` exists | At a **constant** 70-way offered concurrency, goodput fell **1.70 → 0.43** successful calls/s over ~12 minutes while the rejection rate climbed **66 % → 86 %**. The blended average is ~1.07. |
| 429 volume at the cap | **3,176** absorbed 429s on one 70-way probe leg. |
| Token profiles differ ~4x between domains, so tokens/s — not calls/s — is what sums across legs | **369,857** vs **89,984** input tokens per trial. |

Measured on OpenRouter, 2026-07. Re-measure before quoting: none of these is a
property of the harness.

#### Computing goodput, tokens/s and served concurrency

Every emitted field is an **additive count over an absolute-time window**, never
a rate. A single trial's goodput ratio is meaningless — goodput is a run-level
quantity — so sum the counts first and form the ratio last.

For one window `W` (one `probe_buckets` row, or the sum of the rows sharing a
`bucket_start_ts`), with `width = probe_bucket_width_s`:

```
goodput (successful calls/s) = W.successful_calls   / width
input tokens/s               = W.prompt_tokens      / width
output tokens/s              = W.completion_tokens  / width
served concurrency           = W.success_duration_s / width      # Little's law
mean served latency (s)      = W.success_duration_s / W.successful_calls
rejection rate               = W.retries / (W.retries + W.successful_calls)
```

Whole-run figures replace `width` with the run's wall seconds and use the flat
`probe_*` totals summed across trials:

```
run goodput = sum(trial.probe_successful_calls) / run_wall_seconds
```

**A whole-run average understates the peak.** A batch of `N` trials at `N`
workers has a spike-then-drain profile: every worker starts at once, so offered
concurrency is `N` at the beginning and decays to 1 as the last trials finish.
Averaging across the whole run divides peak work by a wall time that includes the
drain. Read the per-window series for the sustained plateau and take the whole-run
average only as a lower bound. For the same reason a probe sample set needs at
least as many trials as the offered concurrency, or it measures the sample size
instead of the provider.

#### Summing across simultaneous run legs

One runner process serves one domain, so a full measurement runs all legs
**simultaneously**, one process each, and sums their throughput into a global
number. The rules:

1. **Launch the legs simultaneously.** Sequential legs never load the provider at
   the intended total concurrency, so their sum is not a measurement of anything.
2. **Align on `bucket_start_ts`, not on run start.** The boundary is
   `floor(epoch_seconds / bucket_width_s) * bucket_width_s`, so two processes on
   two machines with synchronised clocks emit the *identical* value for the same
   instant. Group every leg's rows by that timestamp and add the counts
   window-by-window. A run-start-relative boundary would give every leg its own
   grid and make the sum meaningless — which is the whole reason the field is
   epoch-anchored.
3. **Use the same `bucket_width_s` in every leg.** Different widths do not align.
4. **Sum tokens/s, not calls/s.** Measured token profiles differ ~4x between
   domains (see [Field observations](#field-observations)), so a call in one leg is
   not the same unit of work as a call in another. Tokens are the additive
   quantity; calls/s across mixed domains is not.
5. **Filter to the roles you are measuring.** Keep `role: agent` rows if the model
   under test is the agent; the simulator is a different, unmeasured model sharing
   the same quota.
6. **Drop the first and last window of the merged series.** Legs do not start and
   stop on a window boundary, so the edge windows are partially covered and read
   low.
7. **Check `probe_dropped_buckets`.** Non-zero on any leg means that leg's series
   is a truncated prefix; the flat totals are still complete, the series is not.
   It counts refused `(role, model, window)` **rows**, so divide by the number of
   roles to get windows. `max_buckets` is a global cap on rows rather than a
   per-series one, so a high-volume role can consume the whole budget and a
   low-volume role's series can be absent entirely while its
   `rate_limit_by_role_model` row is non-zero — the counter does not say which
   series truncated. Both are unreachable at the 4096 default within any episode
   budget the invariant permits.

```python
# Merge one leg's trials into a per-window series, then add legs together.
from collections import defaultdict
import yaml, glob

series = defaultdict(lambda: {"calls": 0, "prompt_tokens": 0, "duration_s": 0.0})
for path in glob.glob("output/<leg>/trials/*/metrics.yaml"):
    metrics = yaml.safe_load(open(path))
    for row in metrics["probe_buckets"]:
        if row["role"] != "agent":
            continue
        window = series[row["bucket_start_ts"]]
        window["calls"] += row["successful_calls"]
        window["prompt_tokens"] += row["prompt_tokens"]
        window["duration_s"] += row["success_duration_s"]
```

`yaml.safe_load` is deliberate: parsing with a *pinned older* `tolokaforge`
`Metrics` model raises on the new keys (`extra="forbid"`).

### `provisioning_duration_s` — wall-clock provisioning latency

```yaml
provisioning_duration_s: 5.5
```

Wall-clock seconds (monotonic-clock-measured, rounded to milliseconds) from
`provision` start through `endpoints()` return — the full
`provision → await_ready → endpoints` bracket, excluding the trial body and
teardown. Recorded on every trial that provisions successfully and runs a
conductor body. Omitted from the provision-failure `metrics.yaml` (see
[Provision-failure bundle](#provision-failure-bundle)) because no
`provision → await_ready → endpoints` bracket completed.

### Provision-failure bundle

When a trial fails during substrate provisioning (`provision` / `reset_recipe`
raises, or `await_ready` times out), the conductor body never runs, so the
executor writes the trial directory itself. Only two files land —
`trajectory.yaml` and `metrics.yaml` — plus the
[`services/`](#trialstask_idtrial_indexservices) bundle when per-service capture
fired inside `provision`. `task.yaml`, `env.yaml`, `logs.yaml` and
`tool_log.yaml` are **not** written (no resolved model config, no environment
state, no per-trial logger, and no tool call for a run that never happened).
The schema stamp says which generation wrote the bundle, never which files it
contains — on this path it is stamped and most of them are absent.

* `trajectory.yaml` — `status: error`, `termination_reason: provision_error`,
  `provision_stage` set to the lifecycle step that raised (see below),
  `grading_error: null` (grading never ran), empty `messages`.
* `metrics.yaml` — the default-`Metrics` shape (`cost_usd: null`,
  `schema_version: 9`, empty `tool_usage`) plus three top-level failure-signal
  keys:

  ```yaml
  error: provision_error
  error_reason: "partial startup — failed after service 'db'"
  error_stage: provision
  ```

  `error` is the `TerminationReason.PROVISION_ERROR` value, so the failure
  vocabulary matches `trajectory.yaml`'s `termination_reason`; `error_reason`
  carries the underlying `ProvisionError` reason string; `error_stage` names
  the point of the provisioning lifecycle that raised, drawn from the closed
  vocabulary `materialise_run` / `provision` / `await_ready` / `reset_recipe`
  / `register_trial` / `cycle`
  (`tolokaforge.core.models.trajectory.ProvisionStage`) — a reader tells
  plan-shape validation (`materialise_run`), compose-up (`provision`), the
  readiness gate (`await_ready`), the per-trial reset (`reset_recipe`), the
  runner-side registration (`register_trial`), and the between-trial service
  dispatch (`cycle`) apart without opening a log stream. The one other value
  `error_stage` can carry is `judge_missing_verdict` — recorded when a
  completed trial's grade came back with `judge_status == errored`, i.e. the
  rubric judge could not produce a verdict; the aggregator reads that key to
  rejudge exactly those trials without voiding the whole cluster's analysis
  stage. Outside those two paths a `metrics.yaml` carries no `error_stage`
  key. `provisioning_duration_s` and `captured_service_logs` are absent on
  this path.
* `grade.yaml` — **not written**. The trial body never ran, so there is no
  performance to score; a `0.0` would be indistinguishable from a task the model
  failed. The failure class and reason live in `metrics.yaml`'s `error` /
  `error_reason` above, and the trial is excluded from every rate in
  `per_task_metrics.json` (see § Run-level metric denominators).

Writing this bundle is best-effort: an I/O failure while writing it is logged
and does not change the trial's failed result.

Under a redacting artifact-write policy this bundle stamps only what it wrote:
`metrics.yaml`'s [`redaction`](#redaction--the-bundles-own-account-of-what-a-policy-rewrote)
names `artifacts: [trajectory.yaml]` — there is no `tool_log.yaml` to rewrite —
and an empty `omitted`, since no judge ran to produce a transcript to withhold.
The bundle is still refused by every offline grading command, before the missing
record could be read as a trial that called no tool.

### `captured_service_logs` — on trial-body or graded failure

When a trial is diagnostics-worthy — its body fails (`trajectory.status` is
`error` or `timeout`) **or** it runs to completion but grades red
(`trajectory.status` is `completed` with `grade.binary_pass: false`) — on the
per-trial runtime backend, the executor captures each compose service's
`docker compose logs` output to
[`services/{service}.log`](#trialstask_idtrial_indexservices) **before**
teardown and records the byte counts as a top-level mapping on this file:

```yaml
captured_service_logs:
  db: 4096
  runner: 512
```

The key is present only when at least one service produced output. A
`completed` trial that passes, or one with no grade, does not trigger capture.
Capture on a successful trial is off by default; enable it with
`compute.capture_logs_on_success: true` (see [`docs/CONFIG.md`](CONFIG.md:1)).

These byte counts are rolled up across the run in `aggregate.json` →
`captured_service_logs` (see [`docs/ANALYTICS.md`](ANALYTICS.md:1)).

## `trials/{task_id}/{trial_index}/services/`

Per-service compose logs, written on a trial-body or graded failure and only on
the per-trial runtime backend (see
[`docs/RUNTIME_BACKENDS.md`](RUNTIME_BACKENDS.md:1)
§ "Per-service log capture on failure"). The shared-stack backend never writes
this directory.

* **`{service}.log`** — raw `docker compose logs --tail=N` bytes for one
  service (`N` = `compute.log_tail`, default 500). One file per compose
  service that produced output. No parsing, no format changes.
* **`_capture.yaml`** — manifest written **only on the provision-failure
  path** (compose-up or reset-recipe failure). The backend captures per-service
  logs inside `provision` and writes this manifest before it raises, so it holds
  the byte counts on this path:

  ```yaml
  tail: 500
  capture_reason: provision_error
  services:
    db:
      bytes: 4096
  ```

  On the trial-body path the durable record is the
  [`metrics.yaml` `captured_service_logs`](#captured_service_logs--on-trial-body-or-graded-failure)
  field instead. The provision-failure
  [`metrics.yaml`](#provision-failure-bundle) the executor writes does **not**
  carry `captured_service_logs`, so the two surfaces never both hold the byte
  counts.

  Byte counts from this manifest are rolled up across the run in `aggregate.json`
  → `captured_service_logs` (see [`docs/ANALYTICS.md`](ANALYTICS.md:1)).

## `trials/{task_id}/{trial_index}/grade.yaml`

```yaml
binary_pass: false
score: 0.0
components:
  state_checks: 0.0
  transcript_rules: null
  trace_checks: null
  llm_judge: null
  custom_checks: null
reasons: "State: State hash mismatch. Diff: ..."
state_diff:  # Present when state check fails
  diff: |
    --- expected_state
    +++ actual_state
    @@ -1,10 +1,10 @@
    ...
  diff_lines: 200
  has_diff: true
comparison_view:                # present only when the pack declares state_checks.comparison_view
  golden: { version: 1, function_version: 1, config_sha256: "…", applied: [...], rekeyed_fields: [...] }
  trial: { … }                  # null when the trial's state could not be viewed
  view_diff: null               # the diff of the two views, on a mismatch
  trial_error: null             # { error, message, ids } when the trial's state could not be viewed (it failed)
custom_checks_details: null     # list[CustomCheckDetail] or null
trace_check_results:            # one entry per declared trace constraint; [] when none ran
  - id: lookup_before_denial
    kind: before
    passed: false
    weight: 2.0
    severity: scored            # scored | gate
    message: "before: no match is ordered before the other side under the declared quantifiers"
    matched_positions: [2, 4]
    undecided: false            # true where the trial's evidence could not settle the verdict
    withheld: false             # true where on_missing: withhold opted an unmatched anchor out of scoring
trace_checks_summary:           # which route was scored and whether a gate shut
  winning_path: served_vs_source  # "" when the pack declared no alternatives
  gate_failed: false
  failed_gate_ids: []
  paths:                        # one line per alternative; [] when none declared
    - id: served_vs_source
      score: 1.0
      gate_failed: false
    - id: cache_inspector
      score: 0.5
      gate_failed: false
criterion_results:              # per-criterion rubric breakdown; null unless an LLM judge ran
  - id: refund_amount
    met: true
    score: 1.0
    justification: "Reply quotes the correct $328.50 refund."
  - id: tone
    met: false
    score: 0.4
    justification: "Polite but terse; missed the apology the policy asks for."
judge_status: completed         # unspecified | completed | errored
judge_usage:                    # the judge's OWN token spend; null unless an LLM judge ran
  calls: 3
  prompt_tokens: 4120
  completion_tokens: 318
  reasoning_tokens: 0
  cost_usd: 0.0142
  billed_cost_usd: 0.0142      # what the providers stated they charged; null unless every call stated it
  tool_calls: 4
  consistency_rejections: 0    # submit_report attempts rejected for a verdict/justification mismatch
judge_kb_gating:                # the judge's knowledge-search surface; null unless an LLM judge ran
  offered: [search_kb]         # KB-tagged tools the judge was offered
  withheld: []                 # KB-tagged tools its customization withheld
synthesized_by_termination_reason: null  # null on every grade produced by a real evaluator;
                                # named ``TerminationReason`` (e.g. ``stuck_detected``,
                                # ``context_window_exceeded``, ``provider_content_filter``,
                                # ``harness_cli_failed``, ``error``) when a
                                # ``TrialGrader`` auto-fail branch synthesised the
                                # grade — no evaluator ran on the trial,
                                # ``components`` is empty and this field names which reason
                                # the harness synthesised from. ``empty_completion``
                                # no longer appears here — those trials classify as
                                # infrastructure-abort rather than task-fail, so a
                                # downstream reader keyed on
                                # ``synthesized_by_termination_reason == 'empty_completion'``
                                # sees no matching rows. See docs/GRADING.md
                                # § Harness auto-fail synthesis.
```

Score scale: `0.0` ≤ `score` ≤ `1.0`. `binary_pass` is the harness-level
pass/fail; `score` is a fractional pass rate (used for tasks with partial
credit).

A redacting artifact-write policy reaches the mappings the verdict carries —
`state_diff` holds the environment rows the runner diffed and
`custom_checks_details[].details` whatever a pack's check recorded — replacing
credential-named values at every nesting level and naming the file in
`metrics.yaml`'s [`redaction`
stamp](#redaction--the-bundles-own-account-of-what-a-policy-rewrote). The judge's
prose (`reasons`, each criterion's `justification`) is written as the judge
produced it: a key-name rule has no key to read there.

### Host grader state snapshots

A host grader can attach `Grade.state_snapshots` (`GradingStateSnapshots`) to
its result. The writer puts it in `grading_state_snapshots.yaml`, leaving it
out of `grade.yaml`. That sidecar has schema version 1, `source` (how the grader
obtained the states), and three mappings: `initial`, `golden`, `final`. These
are grader evidence and may be reconstructed by replay; they do not replace
the live environment in `env.yaml` or select a comparison policy.

The sidecar is written for pass and fail grades, and when DB replay completed
before a later judge failure left the trial without a grade. It uses the same
mapping redaction policy as `env.yaml` and is named in the redaction stamp when
rewritten. No sidecar is written when the grader provides none; regrading a
directory without snapshots removes an older snapshot sidecar.

### Trace-check verdicts

`trace_check_results` carries one entry per constraint in the decision set that
produced the score — the pack's shared `trace_checks.constraints` plus the
constraints of the alternative route that won — in declaration order. It is `[]`
when the pack declared no trace checks or when the trial's timeline carried no
events for them to read. It is written inline rather than to a sidecar: the block
is small, and the component score alone says a trace check failed without saying
which.

* `id` / `kind` — the author's constraint id and which of the ten constraint
  kinds it states. See [`docs/GRADING.md`](GRADING.md#trace-checks).
* `passed` / `weight` — the verdict and the weight it carried into the component
  fold.
* `severity` — `scored`, or `gate` for a check that must hold without being
  scored. A gate enters neither side of the weighted fraction, so reproducing
  `components.trace_checks` from these entries means folding the `scored` ones and
  reading `0.0` whenever a `gate` did not pass. See
  [`docs/GRADING.md`](GRADING.md#severity--a-check-that-must-hold).
* `message` — empty on a pass; otherwise names the unmatched anchor, the failed
  condition, or the evidence the trial does not carry.
* `matched_positions` — the timeline positions the constraint's matchers
  selected, resolved against `trajectory.yaml`. Positions rather than events, so
  the grade stays scannable.
* `undecided` — `true` where no completion of the trial's missing evidence
  settles the verdict, which is the usual reading of a bundle re-graded without
  its tool-call record. It scores exactly as a failure — the weight is forfeit
  and a gate carrying it shuts — so it never appears beside `passed: true`; what
  it adds is that a reader can tell an agent that did not do something from a
  trial that did not record whether it did. See
  [`docs/GRADING.md`](GRADING.md#when-a-constraint-cannot-be-decided).
* `withheld` — `true` where `on_missing: withhold` opted the unmatched anchor
  out of scoring: the constraint's weight enters neither the numerator nor the
  denominator of the block's weighted average, and a `severity: gate` withheld
  constraint does not enter `failed_gate_ids`. Never true beside `passed: true`
  or `undecided: true` — the three flags are three different `passed: false`
  axes and a result carrying two would have lost which of the three it is. See
  [`docs/GRADING.md`](GRADING.md#on_missing--what-an-unmatched-anchor-decides).

`trace_checks_summary` is the same evaluation seen from above: which route the
component score came from, and whether a gate shut the trial. `binary_pass` is
`false` whenever `gate_failed` is `true`, whatever `score` and `pass_threshold`
say, and `reasons` carries a `FAILED trace gates: …` segment naming the same ids.

* `winning_path` — the id of the alternative route that scored highest, `""`
  when the pack declared no `alternatives`.
* `gate_failed` / `failed_gate_ids` — whether a gate in the winning decision set
  did not hold, and which, in declaration order.
* `paths` — one entry per declared alternative, in declaration order, carrying
  that route's own score and whether its gates held. A path's `score` is never
  zeroed by a gate — only the component is — so a winner that won by a hair
  reads differently from one that won by a mile. `[]` when the pack declared no
  alternatives.

The block is `null` only on a grade produced by a runner image predating the
field. A runner that graded the trial reports an empty summary rather than none,
so a gate can never open by omission.

### Rubric-judge fields

`criterion_results`, `judge_status`, `judge_usage`, and `judge_kb_gating` are
populated only when an LLM rubric judge ran (`grading.llm_judge` configured). See
[`docs/GRADING.md`](GRADING.md) for the rubric mechanism and the two weighting
layers.

* `criterion_results` — one entry per rubric criterion: `id`, `met`
  (binary verdict; for graded criteria, whether it cleared the author's
  0.5 threshold), `score` (`0`/`1` for binary, `0`–`1` for graded), and
  the judge's `justification`. `null` when no judge ran; `[]` is distinct
  (judge ran, rubric had no scorable criteria).
* `judge_status` — `unspecified` (no judge configured), `completed`
  (per-criterion results produced), or `errored`. **`errored` is the
  fail-loud marker**: the judge malfunctioned (retry / wall-time
  exhaustion or a crash). The `components.llm_judge` score is then
  **incomplete and MUST NOT be read as `0.0`** — it is left unscored and
  excluded from the weighted combine.
* `judge_usage` — the judge's own token usage / cost, separate from the
  agent's `metrics.yaml` `usage`. The judge runs a separate LLM inside
  the Runner; this records what *grading* cost. Populated for both
  `completed` and `errored` runs (an errored judge still spent tokens).
  `consistency_rejections` counts how many times the judge's `submit_report`
  was rejected for a verdict/justification mismatch (marker missing or
  marker/verdict conflict) on this trial — distinct from generic schema
  rejections, and `0` when every verdict matched its justification.
  `billed_cost_usd` sums the charge each of the judge's own calls stated (those
  calls are recorded inside the runner, not in `metrics.yaml`) and is `null`
  unless every call stated one (or the runner image predates the field);
  `cost_usd` stays the eval's own figure. A `grade.yaml` written before it existed has no such key and loads it
  as `null`.
* `judge_kb_gating` — the judge's knowledge-search surface for this trial,
  kept separate from `judge_usage` (which stays strictly token/cost): the
  KB-tagged tools the judge actually got (`offered`) and those its customization
  withheld (`withheld`). An empty `withheld` under
  `customization.evidence.knowledge_search: false` means the agent had no KB tool
  to gate. The customization the judge graded under — its system prompt and the
  parts of its evidence — is recorded once, in
  [`judge_inputs.yaml`](#trialstask_idtrial_indexjudge_inputsyaml), not echoed
  here; the composed system prompt itself is
  [`prompts.yaml`](#trialstask_idtrial_indexpromptsyaml)'s `judge_prompt` key. See
  [`docs/GRADING.md`](GRADING.md#judge-kb-faithfulness).

### Custom-checks fields

`components.custom_checks` and `custom_checks_details` are populated only when
the pack sets `grading.custom_checks.enabled: true` and delivers a `checks.py`
alongside the task. See [`docs/GRADING.md`](GRADING.md#custom-checks) for how
the aggregate combines with the other four components and
[`docs/custom_checks.md`](custom_checks.md) for the `@init` + `@check`
authoring API.

* `components.custom_checks` — aggregate score over every `@check` the pack
  emitted, in `[0.0, 1.0]`. `null` when the pack has no `custom_checks` block
  (or set `enabled: false`), and `null` when an enabled suite decided nothing —
  every check returned `CheckSkipped`, or the file declared none — because an
  aggregate over zero verdicts is not a score; when the executor errored under
  `fail_on_error: false` the component is also excluded from the weighted
  combine. See
  [`docs/custom_checks.md`](custom_checks.md#grade-output) for the scoring
  rules.

  **Field-overload note**: tasks graded via the alternate test-execution
  reward path (a `test.sh` grader, not `custom_checks.enabled: true`) also
  write to `components.custom_checks` — carrying the reward score in the
  same float. Unambiguous within a single grading mode: only one of the two
  paths writes the field per grade, and `custom_checks_details` is `null`
  under the reward path.
* `custom_checks_details` — one `CustomCheckDetail` entry per `@check` the
  pack emitted. `null` when no custom checks ran; `[]` is distinct (the
  executor ran but produced no per-check results). Each entry carries:
    * `check_name` — the `@check` function name; the reserved sentinel
      `__executor__` marks a top-level executor failure (module load error,
      timeout, crash) so the audit survives even when no per-check ran.
    * `status` — `"passed"` | `"failed"` | `"skipped"` | `"error"`.
    * `score` — `[0.0, 1.0]`; `skipped` checks are excluded from the
      aggregate.
    * `message` — human-readable one-liner from the check's return value.
    * `details` — optional dict of arbitrary structured detail the check
      attached (decoded from the wire `details_json`); `null` when empty.

Populated sample:

```yaml
components:
  state_checks: 1.0
  transcript_rules: null
  llm_judge: null
  custom_checks: 1.0
custom_checks_details:
  - check_name: balance_matches_transaction_net
    status: passed
    score: 1.0
    message: "balance 700 == opening 500 + credits 260 - debits 60"
    details:
      actual: 700
      expected: 700
      opening_balance: 500
      credits: 260
      debits: 60
  - check_name: transcript_enumerates_credit_transactions
    status: passed
    score: 1.0
    message: "all credit transaction ids enumerated: ['T-1', 'T-3', 'T-5']"
    details: null
```

## `trials/{task_id}/{trial_index}/judge_trajectory.yaml`

The rubric judge's own message transcript — written when an LLM judge ran and
captured one, and withheld under a redacting artifact-write policy. So an absent
file has two readings, and `metrics.yaml`'s [`redaction`
stamp](#redaction--the-bundles-own-account-of-what-a-policy-rewrote) is the
discriminator: no stamp ⇒ no judge transcript for this trial; a stamp naming this
file under `omitted` ⇒ the transcript exists and was withheld. It is withheld
rather than rewritten because the judge renders the agent's arguments into prose,
which a key-name rule cannot reach.

Kept out of `grade.yaml` for the same reason agent prompts live in
`prompts.yaml`: the transcript is often kilobytes of read-tool calls and
inspection, and a reviewer opening `grade.yaml` wants the verdict, not the
judge's working.

```yaml
messages:
  - role: system
    content: "You are a strict, evidence-based grading judge..."
  - role: user
    content: "The agent under evaluation operated under this policy..."
  - role: assistant
    content: ""
    tool_calls:
      - id: call_1
        name: get_db_state
        arguments: {tables: ["orders"]}
  - role: tool
    content: "{...}"
    tool_call_id: call_1
  - role: assistant
    content: ""
    tool_calls:
      - id: call_2
        name: submit_report
        arguments: {refund_amount: true, ...}
```

This is the **audit / reproducibility channel** for the judge. The judge
loop's tool-call ordering is non-deterministic even at `temperature=0`
(plan open question #2), so the recorded transcript — not a re-run — is
the source of truth for *what the judge saw and did*. For an `errored`
judge it carries the partial transcript up to the failure, which is the
most useful debugging artifact.

## `trials/{task_id}/{trial_index}/judge_inputs.yaml`

The rubric judge's non-derivable `run()` inputs — written when an LLM judge ran,
and withheld under a redacting artifact-write policy. So an absent file has two
readings, and `metrics.yaml`'s [`redaction`
stamp](#redaction--the-bundles-own-account-of-what-a-policy-rewrote) is the
discriminator, exactly as for `judge_trajectory.yaml`: no stamp ⇒ no judge inputs
for this trial; a stamp naming this file under `omitted` ⇒ they exist and were
withheld. It is withheld rather than rewritten because `state_diff_text` renders
values into prose a key-name rule cannot reach. This is the
record an offline **judge replay** reads to re-execute the judge over the
recorded trajectory without live services: everything else the judge
consumed is already structured elsewhere (the transcript in
`trajectory.yaml`, the agent policy in `prompts.yaml`, the rubric + judge
model in `task.yaml`), so this file carries only what a replay cannot
otherwise reconstruct. Kept out of `grade.yaml` — the state-diff string can
be large — for the same reason the transcript lives in its own sidecar.

```yaml
state_diff_text: |
  orders[o1]: status open -> shipped
  order_items[i1]: qty 1 -> 2
read_tools_offered:
  - get_db_state
  - query_db
customization:
  system_prompt: Grade strictly against the refund policy.
  evidence:
    agent_policy: false
```

* `state_diff_text` — the exact `initial → final` state-delta string the
  judge was handed as its primary outcome view (the agent's own edits, not
  the trial-vs-golden diff, so it reveals nothing about the expected
  answer). `null` when no diff was built (a non-DB task, or a DB read hiccup
  degraded grading to no diff). A replay rebuilds the judge's opening
  message from this exact string.
* `read_tools_offered` — the non-KB read-only tools the judge was actually
  offered this trial: `get_db_state` / `query_db` (a DB reader was supplied)
  and `read_file` (a workspace existed). The KB read surface lives in
  `grade.yaml` `judge_kb_gating`. A replay declares which of these live
  backends it must shim offline.
* `customization` — the effective
  [judge customization](CONFIG.md#grading-specification-gradingyaml) the trial was graded under, after
  the project `grading_defaults`, the task's own block and, for the `judge_only`
  grader, the run-level `grader.judge` layer. Keys at their default may be left
  out. Written by the code that resolved the judge's options, so it is the value
  the judge ran with, not a copy of the task's config. Offline replay layers a
  `--grading` customization over it. `null` only on a bundle written before the
  record existed, which replay reads from `task.yaml` instead (see
  [`docs/JUDGE_REPLAY.md`](JUDGE_REPLAY.md#judge-customization)).

## `trials/{task_id}/{trial_index}/logs.yaml`

```yaml
trial_id: "051fa6cb-...:0"
total_logs: 45
logs:
  - timestamp: "2026-01-01T12:00:00Z"
    level: "INFO"
    module: "runner"
    message: "Starting trial execution"
    context:
      task_id: "..."
      trial_index: 0
  - timestamp: "2026-01-01T12:00:01Z"
    level: "ERROR"
    module: "grading"
    message: "State hash mismatch in golden set grading"
    context:
      expected: "1d57efd98..."
      actual: "7d10f0521..."
```

Structured trial-level logs emitted by
[`StructuredLogger`](../tolokaforge/core/logging.py). One object per
log call; `context` carries arbitrary key/value pairs the call site
attached.

A context's top-level credential-named keys are replaced where the call is
logged, whatever policy wrote the bundle. A redacting artifact-write policy runs
over each record on top of that, which is what reaches a credential nested inside
a mapping-valued context, and names the file in `metrics.yaml`'s [`redaction`
stamp](#redaction--the-bundles-own-account-of-what-a-policy-rewrote). A record's
`message` is prose and is written as the call site composed it.

## `replays/{replay_id}/`

Written by `tolokaforge rejudge` (see [`docs/JUDGE_REPLAY.md`](JUDGE_REPLAY.md)) —
an **additive** subtree under the source run dir. Originals are never modified;
each replay lands in its own `replays/{replay_id}/` directory. Per re-judged
trial, mirroring the source path, replay writes a `grade.yaml`,
`judge_trajectory.yaml`, and `judge_inputs.yaml` (the same formats documented
above, so a replay bundle is itself replayable) plus a `replay_provenance.yaml`.
The batch also writes one `replays/{replay_id}/replay_report.yaml`.

### `replay_provenance.yaml`

How one trial's replay inputs were resolved:

```yaml
judge_model: openrouter/openai/gpt-4.1-mini
judge_model_source: override        # or "recorded"
rubric_source: recorded             # or "override"
customization:                      # the judge customization the replay graded under
  system_prompt: null
  evidence:
    knowledge_search: false
    agent_policy: false
customization_sources:              # dotted key path -> the layer that set it; absent = default
  evidence.knowledge_search: override
  evidence.agent_policy: recorded
customization_record: judge_inputs  # "judge_inputs" | "task_yaml" (a bundle predating the record)
judge_prompt_source: bundle         # "bundle" | null — the bundle's composed prompt used verbatim
fidelity_mode: full                 # "full" (state_diff rebuilt) or "fallback" (old bundle, no state_diff)
judge_kind: single_shot_rubric
judge_kind_source: recorded
```

`customization` is the recorded customization (`customization_record`) with the
`--grading` override's `llm_judge.customization` layered over it key by key: a key
the override sets carries `override` in `customization_sources`, one only the
record sets carries `recorded`, and a key neither sets is absent there and holds its
default. A rubric-only override therefore leaves every key `recorded`.
`customization_record: task_yaml` marks a bundle without `judge_inputs.yaml
customization`, read from `task.yaml`, which misses a run-level `grader.judge`
layer.

`judge_prompt_source` is `bundle` when replay used the composed prompt recorded in
the bundle's [`prompts.yaml`](#trialstask_idtrial_indexpromptsyaml) `judge_prompt`
key verbatim (no re-composition): the prompt in effect was the one it was composed
from. The bundle prompt then stands in for `customization.system_prompt`, which is
`null` with no source. `null` when replay composed the resolved `system_prompt` at
run time. See [`docs/JUDGE_REPLAY.md`](JUDGE_REPLAY.md#judge-system-prompt).

### `replay_report.yaml`

The per-run comparison of the replay against the recorded originals:

```yaml
replay_id: replay_20260718_010425
judge_model: openrouter/openai/gpt-4.1-mini
batch:                          # census over every discovered bundle
  discovered: 3                 # the four dispositions below sum to this
  replayed: 1
  skipped_not_applicable: 1
  skipped_no_grade: 1
  failed: 0
criteria_compared: 2            # denominator: criteria in COMPARABLE trials only
criteria_agreed: 1
agreement_rate: 0.5             # null when nothing was comparable
aggregate_original_llm_judge: 1.0
aggregate_replay_llm_judge: 0.5
aggregate_llm_judge_delta: -0.5
replay_usage:                   # judge-only spend, summed across replayed trials
  calls: 5
  prompt_tokens: 500
  completion_tokens: 100
  reasoning_tokens: 0
  cost_usd: 0.05
carried_components: "Non-judge grade components ... are carried ..., not recomputed by replay."
trials:
  - bundle: trials/refund_task/0
    bucket: comparable          # comparable | original_errored | original_no_verdict | replay_errored
    original_llm_judge: 1.0
    replay_llm_judge: 1.0
    llm_judge_delta: 0.0
    criteria:
      - id: refund_amount
        original_met: true
        original_score: 1.0
        replay_met: true
        replay_score: 1.0
        met_agrees: true
        score_delta: 0.0
```

* **`agreement_rate`** is the fraction of criteria whose `met` matches, computed
  **only** over `comparable` trials (both the recorded and the replay judge
  produced per-criterion verdicts). Trials in the `original_errored`,
  `original_no_verdict`, or `replay_errored` buckets carry the available side's
  result but are **excluded from the denominator** — a broken grader is never
  counted as a disagreement, and a replay error is never a fabricated `0`.
* **Non-judge components are carried, not recomputed** — the deterministic
  state/transcript/db-probe components stay as recorded; replay only re-runs the
  `llm_judge` component (the aggregate deltas are over that component).
* Not-applicable trials never enter `trials`; the `batch` census counts them,
  alongside every other disposition, and refuses to load when the four
  dispositions do not sum to `discovered`.

## Reading Output Files

```python
from pathlib import Path
import json
import yaml


def load_trial(trial_dir: Path) -> dict:
    """Load every per-trial artifact in a single bundle. The bundle is
    self-contained — no cross-trial sidecar lookup required."""
    data = {}
    for name in (
        "task",
        "trajectory",
        "tool_log",
        "env",
        "metrics",
        "grade",
        "judge_trajectory",
        "judge_inputs",
        "logs",
        "prompts",
        "tools_schemas",
    ):
        path = trial_dir / f"{name}.yaml"
        if path.exists():
            data[name] = yaml.safe_load(path.read_text())
    return data


def analyze_failures(output_dir: Path):
    """Find and analyze failed trials."""
    for grade_file in output_dir.glob("trials/*/*/grade.yaml"):
        grade = yaml.safe_load(grade_file.read_text())
        if grade["binary_pass"]:
            continue
        task_id = grade_file.parent.parent.name
        trial_idx = grade_file.parent.name
        print(f"Failed: {task_id} trial={trial_idx} score={grade['score']:.2f}")
        if (diff := grade.get("state_diff")) and diff["has_diff"]:
            print(diff["diff"])
```

## CLI Flags

### Verbose Mode
Enable DEBUG level logging:

```bash
tolokaforge run --config config.yaml --verbose
```

### Strict Mode
Raise errors immediately on ERROR level logs:

```bash
tolokaforge run --config config.yaml --strict
```

First ERROR log raises `RuntimeError` and stops execution.

## Run-level metric denominators

`per_task_metrics.json` rows and `aggregate.json` carry both counts a rate needs
to be readable:

| Key | Meaning |
|---|---|
| `total_trials` | Every trial the run recorded — one per directory under `trials/<task_id>/`. A trial directory carries no attempt component, so a retried attempt overwrites the one it supersedes and replaces it here rather than being counted beside it |
| `measured_trials` | The denominator the run holds itself accountable for — every rate in the row except `avg_score` is over it |
| `scored_trials` | The measured attempts that produced a grade — `avg_score`'s denominator, and the weight `avg_score_micro` uses. Below `measured_trials` on any run that hit an `ungradeable` attempt, a `trial_lost` one, or one that ended `error` / `timeout` / `failed` with no verdict behind it on a reason that is not an exclusion |
| `infrastructure_aborts` | Per reason, the attempts excluded from that denominator: `{"api_timeout": 0, "provision_error": 0, "rate_limit": 3}`. Every excluded reason's key is always present, zero or not — a zero is a fact about the run, a missing key only a fact about the writer |
| `harness_errors` | Attempts that failed on a defect of ours — a bare `error`, a `trial_lost` registration, a `harness_cli_failed` coding-harness episode, or any attempt that ended `error` / `timeout` / `failed` and reached no verdict on a reason that is not an exclusion. On an excluded reason the provider or the substrate killed it, and it is an `infrastructure_abort` outside the denominator instead. Counted **inside** `measured_trials`; a non-zero value is a run-health signal |
| `ungradeable` | Attempts whose grading refused. Also **inside** `measured_trials`, and a non-pass in `success_rate` / `pass@k`; the cause is in that trial's `trajectory.yaml` under `grading_error`. A non-zero count makes `tolokaforge run` / `worker` exit `1` ([CLI.md § Run and worker exit codes](CLI.md#run-and-worker-exit-codes)), so this is the number to read when a completed run failed its CI step |
| `outcomes_by_reason` | Every termination reason observed, with the class it was counted as: `{"max_turns": {"class": "measured", "count": 7}}`. An ungradeable attempt terminates the way a graded one does, so it is keyed `ungradeable_<reason>`: `{"ungradeable_agent_done": {"class": "ungradeable", "count": 1}}`. An attempt that ended `error` / `timeout` / `failed` and reached no verdict on a reason that is not an exclusion terminates on reasons a graded one reaches too, so it is keyed `unscored_<reason>` with class `harness_error`: `{"unscored_api_error": {"class": "harness_error", "count": 4}}`. On an excluded reason it is keyed bare with class `infrastructure_abort` and counted in `infrastructure_aborts` — exclusion is read first, so a provider- or substrate-killed attempt never takes the `unscored_` prefix. A trial whose runner no longer held it is keyed `trial_lost` with class `harness_error`, and carries no grade — `error` and `trial_lost` take no prefix because they name the fault ours with a grade or without, so their row holds one class already. A runner lost *after* the trial's last tool call instead lands under `ungradeable_<reason>`, because the agent finished and grading refused |

`measured_trials + sum(infrastructure_aborts.values()) == total_trials`,
`0 <= scored_trials <= measured_trials`, and — a trial being classified once —
`0 <= harness_errors + ungradeable <= measured_trials`.

`success_rate`, `avg_latency_s`, `avg_turns`, `avg_tool_calls`, `stuck_rate`,
`pass@k` and `pass_hat@k` — and their `_micro` / `_macro` aggregates — are over
`measured_trials`; `avg_score` and `avg_score_micro` are over `scored_trials`,
because a measured trial can still carry no grade. All of them are `null` when
their denominator is `0`, and a task that measured nothing is excluded from the
run's macro averages. Cost fields, `total_<usage-field>` / `avg_<usage-field>` token
counters and the latency percentiles cover **every** attempt: an aborted trial
really did buy its tokens.

A trial leaves the denominator only when its termination reason was produced from
an exception type — `rate_limit`, `api_timeout`, `provision_error`. A grading
refusal never buys a trial out of it, whatever the trial terminated as: it is
evidence about us, and our own defects stay counted. See
[`docs/GRADING.md`](GRADING.md:1) § Infrastructure aborts produce no grade.

## Schema Version Stamps

| File | Field | Current value | Bumped on |
|---|---|---|---|
| `trajectory.yaml` | `simulator_schema_version` | `4` | Any revision to the LLM user-simulator's built-in prompt body or the conversation context it sees. The context `actors.user.tool_turns: isolated` builds is identified by `user_actor.tool_turns`, not by this stamp; a non-built-in simulator (`actors.user.simulator`) writes its own prompt, recorded in `prompts.yaml` |
| `metrics.yaml` | `schema_version` | `9` | The per-trial bundle's file set or field semantics change |
| `aggregate.json` | `schema_version` | `6` | The meaning of a run-level metric changes — e.g. the denominator its rates are computed over, the `outcomes_by_reason` class vocabulary, or the per-role spend plane. Also whenever trials that already had a row are re-keyed into a different one or move between classes, because the same input then reports different numbers and two files cannot claim one stamp while disagreeing. Also whenever the `infrastructure_aborts` key set changes, because those keys are part of the generation: the stamp is how a reader knows which excluded reasons a file could have reported. Introducing a termination reason that is *not* excluded only adds a new `outcomes_by_reason` key under an existing class and leaves every other row where it was, so it does not bump it |
| `metrics.yaml` (`usage` block) | — (struct-typed) | n/a | Usage fields grow; removal breaks downstream analytics |
| `task.yaml.model_config.*.resolved` | — (struct-typed) | n/a | Policy registry grows; removing a slot is a breaking change |
| `task.yaml.user_actor` | — (struct-typed) | n/a | Mirrors `UserSimulatorConfig`; fields grow, removing one is a breaking change |
| `prompts.yaml` | — | n/a | Three-key mapping: `system_prompt` (agent), `user_system_prompt` (user simulator), and `judge_prompt` (composed judge system prompt the trial's `LLMJudgeConfig` would have graded under) |
| `tools_schemas.yaml` | — | n/a | Format is the litellm tool-schema dict list, post-`schema_sanitizer` |
| `tool_log.yaml` | — (struct-typed) | n/a | Format is the `RecordedToolCall` list; its presence is stamped by `metrics.yaml`'s `schema_version` |
| `metrics.yaml` (`redaction` block) | — (struct-typed) | n/a | Optional; mirrors `RedactionStamp`. Absent unless a redacting artifact-write policy wrote the bundle, so its introduction bumps no version — a reader that does not know the key sees the bundles it always saw |

The `simulator_schema_version` row is mechanical on its first trigger:
[`tests/canonical/test_simulator_prompt_generation.py`](../tests/canonical/test_simulator_prompt_generation.py)
records a sha256 digest of the rendered simulator prompt body per generation, so
a prompt-body edit that skips the bump reds the canonical tier. That manifest is
hand-edited and has no regeneration mechanism — `--update-canon` does not touch
it. A bump made for the second trigger, a conversation-context revision, carries
a row repeating the previous generation's digests.

There is no global version stamp — each subsystem stamps independently so
changes localise.

## See Also

- [LLM_LAYER.md](LLM_LAYER.md) — LLM capability policy layer
- [LOGGING.md](LOGGING.md) — Structured logging system
- [tests/README.md](../tests/README.md) — Test suite documentation
- [REFERENCE.md](REFERENCE.md) — Technical reference
