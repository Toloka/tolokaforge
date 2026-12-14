# Configuration Guide

Tolokaforge uses YAML for three layers of configuration:
- Run configuration (`run.yaml`)
- Task specification (`task.yaml`)
- Grading specification (`grading.yaml`)

For full schemas, see `docs/REFERENCE.md`.

## Run Configuration (`run.yaml`)

```yaml
models:
  agent:
    provider: "openai"
    name: "gpt-4o-mini"
    temperature: 0.0
    max_tokens: 4096
    seed: 42
    # Reasoning / thinking configuration. Must be a struct — see `reasoning:` below.
    reasoning:
      mode: off
    # Optional: override auto-detected model capabilities
    capabilities:
      dict_map_prompt_hints: true
    # Optional: request header carrying a per-conversation id (see the notes below)
    session:
      header: "x-session-id"
  # Required when the run dispatches a user simulator. The orchestrator
  # fails loud if `models.user` is absent — there is no hardcoded provider
  # default, so a run always names the provider it ships user turns to.
  # Project-wide fallbacks live under `project.run_defaults.models.user`
  # (see docs/PROJECTS.md); the loader merges them into each run config.
  user:
    provider: "openai"
    name: "gpt-4o-mini"
    # No temperature: the user simulator does not read it (see the notes below).
  # Optional: read-only rubric judge model. Required only when a selected task
  # grades with `llm_judge` — the run aborts up front if a rubric task is
  # selected but `judge` is absent (no default, no fallback to the agent model).
  # Keep it separate from `agent` to avoid self-grading bias; temperature 0.0
  # for determinism.
  judge:
    provider: "openrouter"
    name: "anthropic/claude-sonnet-4.6"
    temperature: 0.0

orchestrator:
  workers: 4
  repeats: 5
  max_budget_usd: 50.0        # optional hard stop
  max_requests_per_second: 2.0 # optional global throttle across workers
  max_attempt_retries: 1      # optional retries for transient infra failures
  queue_backend: "sqlite"     # "sqlite" (default) or "postgres"
  queue_postgres_dsn: null    # required when queue_backend="postgres"
  # max_turns: 60             # run-level cap (default 50); raise to let
                              # task-authored max_turns above 50 stand
  continue_prompt: "Please proceed to the next step."
  timeouts:
    turn_s: 60                 # declared, not yet enforced — #1147
    episode_s: 1200
    # agent_episode_s: 600     # override the agent tool budget (default: task value)
  rate_limit_probe:            # off by default — see below
    enabled: false
  stuck_heuristics:
    max_repeated_tool_calls: 5
  runtime: "shared"       # deprecated override; any registered backend name
  strict_task_load: false   # true = refuse to start on an adapter task-load failure

evaluation:
  # Optional: external task-pack roots (local paths)
  task_packs:
    - "/abs/path/private-pack-core"
    - "/abs/path/private-pack-mobile"
  # Resolved relative to each task pack root when task_packs is set
  tasks_glob: "**/task.yaml"
  output_dir: "results/run_001"
  cache_images: true
  harness_adapter:
    type: "native"
    params: {}
  # Optional: how strictly the pre-run gate reads each selected pack's grading
  # block. Omit the whole block for the default below.
  grading_validation:
    fail_on: "advisory"       # "advisory" | "error"
```

Notes:
- `models.judge` is the optional run-level read-only rubric judge model (no default); the run fails loud up front if a selected task grades with `llm_judge` but `models.judge` is absent.
- `evaluation.grading_validation.fail_on` (default `advisory`) names the least severe finding class the pre-run gate refuses the run over. `advisory` fails on both classes; `error` fails on errors alone. Before it schedules anything, a run puts every selected task's grading block through the same predicate `tolokaforge validate` applies and aborts naming **every** offending task; the rules and their three classes are in [GRADING.md § What is validated before a run](GRADING.md#what-is-validated-before-a-run). `unchecked` is not a value here: it is a channel rather than a severity, and is logged rather than enforced so a gate that could check nothing does not read as a clean bill of health.
- **A misspelled `grading_validation` block name is silently dropped.** `evaluation` is `extra="ignore"`, so `grading_validaton:` leaves the defaults in place without a word. The block's own fields are `extra="forbid"`, so a misspelled *field* inside a correctly-spelled block does fail loud.
- `models.<role>.temperature` (default `0.0`) is sent as the request's `temperature`; `null` sends none, so the provider's default applies. A preset or override `fixed_temperature` is sent in place of either. A preset that declares `supports_sampling_params: false` sends neither `temperature` nor `top_p` (a `fixed_temperature` is still sent); an explicit value on such a model config earns a warning from `tolokaforge config validate` and at run start, and `capabilities: {supports_sampling_params: true}` sends it again. `ModelConfig` also crosses the grader RPC and the distributed-worker queue, so a run that writes `null` needs workers and a grader image of this engine version or newer; an older one refuses the payload. **`models.user.temperature` is not read**: the built-in user simulator samples at 0.2, and a simulator registered under `actors.user.simulator` at whatever its `simulator_config` says. Setting the key earns a warning from `tolokaforge config validate` and at run start; it has never changed what the simulator sends, and honouring it now would silently change every run config that sets it.
- `models.<role>.session.header` names a request header that carries a conversation id, for backends that route one conversation to one replica (for example a gateway ingress that hashes the header to pick a replica). The engine adds it to the `extra_headers` of every request that model makes, whether or not the gateway transport is on; wire delivery is pinned for litellm's `openai` and `openrouter` transports by [`tests/canonical/test_litellm_extra_headers_contract.py`](../tests/canonical/test_litellm_extra_headers_contract.py). A trial's agent sends `<trace_id>-agent` and its user simulator `<trace_id>-user`, where `<trace_id>` is the trial attempt's trace id ([OBSERVABILITY.md](OBSERVABILITY.md)): one value on every turn, tool round, retry, reply-guard regeneration and fallback hop of that conversation, and a new one when the orchestrator retries the trial. Calls that carry no conversation id (the summarizer, the rubric judge, anchor warm-up, certification) send a fresh UUID per call, the same across its retries; a per-judgment id for the judge is tracked in #1690. The name must be an HTTP header token and not one the engine or litellm sets itself (`Authorization`, `Content-Type`, `Content-Length`, `Host`, `X-Api-Key`, `Api-Key`, `Anthropic-Version`, `Anthropic-Beta`, case-insensitively); a misspelled `session:` key or a misspelled key inside the block is refused at load (see the unknown-key note below). Each model config owns its block: a `fallbacks:` entry does not inherit its parent's, so a fallback without one sends no session header. A name that another header source also sets (case-insensitive) is refused: `LLM_PROXY_HEADERS` keys and `LLM_PROXY_REQUEST_ID_HEADER` for a provider the gateway routes, and the engine's OpenRouter defaults (`HTTP-Referer`, `X-Title`, `X-Data-Collection-Opt-Out`) for an OpenRouter provider. `tolokaforge config validate` reports every such config, `run` / `prepare` / `worker` refuse the first before scheduling anything (fallbacks included), and building an `LLMClient` refuses its own config. `config validate` judges against the gateway variables of the shell it runs in, so the run-start check is the authoritative one; both read those variables only when some model config declares `session`. Worker and grader images released before this engine version drop `session` without a word, so distributed workers must run this version for the header to be sent. Value, merge order and collision detail: [LLM_LAYER.md § Session header](LLM_LAYER.md#session-header).
- `models.<role>.extra_headers` is a map of extra request headers sent on every call that model makes, on the provider-direct and gateway transports alike (for example a provider feature flag such as `anthropic-beta`). Names must be HTTP header tokens; the headers the engine or litellm sets itself (`Authorization`, `Content-Type`, `Content-Length`, `Host`, `X-Api-Key`, `Api-Key`, `Anthropic-Version`, and the OpenRouter defaults `HTTP-Referer`, `X-Title`, `X-Data-Collection-Opt-Out`) and the model's own `session.header` are refused at load, case-insensitively. A gateway's `LLM_PROXY_HEADERS` wins on a name collision. Not inherited by `fallbacks:` entries.
- `models.agent.tool_name_max_length: 64` is the longest tool name the agent's provider accepts (Meta's API and Cohere refuse a name over 64 characters; packs name tools `<task category>_<service>_<tool>`). Only a name over the limit is shortened: first by its `<task category>_` prefix, then, if it still does not fit, by further leading `_`-segments. Names that fit are offered unchanged. The short names exist on the wire only — as the tools' function names, in the tool calls replayed from history, and in message text such as an executor's "Invalid arguments for tool '<name>'" — and each tool call the model returns is mapped back before it is executed, so the trajectory, trace checks and grader read the pack's names. A task with a name that cannot be shortened to fit, or whose shortened names would collide, fails the trial before the first model call. Read from the agent's primary model only: it is accepted but not read on `fallbacks:` entries, `models.user` and `models.judge`. Unset (the default) sends every name as is. `ModelConfig` crosses the grader RPC and the distributed-worker queue, so a run on this engine version needs workers and a grader image of this version or newer; an older one refuses the payload. A board that compares models should footnote a row run with it. Implementation: [`tolokaforge/core/llm/tool_name_alias.py`](../tolokaforge/core/llm/tool_name_alias.py).
- **Unknown keys under `models.<role>` are refused.** A key that `ModelConfig` does not declare, at the role's top level or in a `fallbacks:` entry, and a key outside the `openrouter:`, `session:` or `reasoning:` block's own fields, fails the run config's load. The error is located at the block (`models.agent`, `models.agent.fallbacks.0`, `models.agent.openrouter`, …), names every offending key with the closest declared field, and lists the block's accepted keys; rename or delete the key. The same rule holds wherever a model config is built: the Python API, the trial-spec wire to workers and graders, and the readers of a bundle's recorded model configs. A preset overlay's `openrouter_defaults:` block is refused the same way when the overlay loads.
- `models.agent.capabilities` overrides auto-detected model capabilities. Auto-detection (via `ModelCapabilities.for_model()`) covers most models; use overrides for A/B comparisons or to fix edge cases. The accepted keys are listed under [Model Capability Presets](#model-capability-presets) "Available overrides". Any other key is refused on every model config, fallbacks included, whether or not the run builds that role (a judge on a deterministic-only task set is checked too): `tolokaforge config validate` reports each as an ERROR at `<path>.capabilities`, and `run` / `prepare` / `worker` refuse to start naming every one. A recognised key the matched preset's policies cannot take (`gemini_drop_placeholder_signature` on a GPT-5 name: `OpenAIReasoningCodec() takes no arguments`) is refused the same way, at the same path.
- PyPI wheels exclude `tasks/**`; configure benchmark content via `evaluation.task_packs`.
- `orchestrator.runtime` is a deprecated plan-shape coercion knob. Backend selection is composer-driven — the orchestrator always constructs `SharedStackRuntimeBackend` and the composer sequences the resolved plan's per-scope substrate. `shared` coerces every task's plan to run-scope, `per_trial` to trial-scope; multi-stack packs are refused under either coercion (declare stack-scope explicitly instead). Any other name registered in the `tolokaforge.runtime_backends` entry-point group (`in_memory` in-tree, see [RUNTIME_BACKENDS.md](RUNTIME_BACKENDS.md)) is a legit backend swap, resolved at run start with an actionable error listing the known names on a typo. Legacy `docker` is a retained alias for `shared`. See [RUNTIME_BACKENDS.md](RUNTIME_BACKENDS.md).
- `orchestrator.dispatch` (`{adapter, config}`, default unset) ships each whole trial to a dispatch adapter that owns the substrate, instead of running it on a local backend. `adapter` is a name registered in the `tolokaforge.dispatch_adapters` entry-point group — in-tree `grpc_node` leases one gRPC trial node per trial from the `host:port` addresses under `config.nodes` and requires `auto_start_services: false`. `config` is the adapter's own options block. `orchestrator.runtime: remote` (and `--runtime remote`) is a deprecated alias for `dispatch.adapter: grpc_node` with `config.nodes` taken from `orchestrator.remote.nodes`; set `dispatch` or the alias, not both. See [RUNTIME_BACKENDS.md](RUNTIME_BACKENDS.md).
- `orchestrator.agent_loop` (default `engine-loop`) names the in-process loop that drives the agent's turns, resolved against the `tolokaforge.agent_loops` entry-point group. `engine-loop` is the built-in tool-calling loop; a downstream package registering a loop with a different prompt contract or action format selects it here without a framework PR. An unregistered name is refused at run start with the known names listed. See [ADR-0050](adr/0050-agent-loop-protocol-and-registry.md) and [RUNTIME_BACKENDS.md § Plug-in extension points](RUNTIME_BACKENDS.md#plug-in-extension-points).
- `orchestrator.strict_task_load` (default `false`) controls how the orchestrator handles an adapter exception raised from `get_task()` while `load_tasks` iterates the discovered task ids. Left `false`, the failure is logged at error level and that task is skipped — the run proceeds with the remaining tasks. Set to `true`, the exception propagates with the task id in the message so the run refuses to start rather than proceeding with a silently shorter task list; the bundled `examples/terminal_bench/*.yaml` opt in because a task-pack that fails to materialise is a config error the operator must see. **`--dry-run` is strict regardless of this flag** — it has its own loader (`load_tasks_for_dry_run`) with no exception handling, since surfacing config errors is the whole point of that entry point.
- `orchestrator.runtime_connect.timeout_s` (default `30.0`) and `retry_interval_s` (default `1.0`) budget the runner's health-check retry loop during `runtime_backend.connect()`. Raise `timeout_s` when trials flake with `Runner service at localhost:<port> not healthy after 30.1s` on cold-boot. Env vars `TOLOKAFORGE_RUNNER_CONNECT_TIMEOUT_S` and `TOLOKAFORGE_RUNNER_CONNECT_RETRY_INTERVAL_S` override the block for operational tuning (env → YAML → default). See [RUNNER.md § Health-check timeout on connect](RUNNER.md#health-check-timeout-on-connect).
- `orchestrator.timeouts.agent_episode_s` (int > 0 | null, default `null`) overrides the agent tool's budget in seconds, across every adapter. `null` leaves the task-derived value untouched — each agent tool keeps the `timeout_s` its adapter assigned, which for a vendor-CLI harness is the task's `[agent] timeout_sec`, so an unset override reproduces the shipped behaviour exactly. A value supersedes that per-tool `timeout_s` on every agent tool: it becomes the per-command budget the engine loop enforces and, for a coding-harness trial, the single-exec episode budget the runner (and its in-container watchdog) kills at. Lower it to run a short-capped smoke without editing the task. The `episode_s` floor still governs a harness trial — a value above the effective episode budget (`min(task trial_seconds, run episode_s)`) is refused the same as a task-declared one, so raise `episode_s` (and any task `trial_seconds`) alongside an override that lengthens the budget; a shorter override clears the floor on its own.
- `max_budget_usd` pauses scheduling new trials when cumulative spend across all actor roles (agent + user simulator + rubric judge) reaches the budget. Enforcement is **between trials, not mid-trial**: a trial's spend is recorded only once it finishes, the budget is polled at the "schedule more work" gate, and a hit stops *new* enqueues while in-flight trials run to completion (grading a half-finished trial is not an option). So the final spend overshoots the cap — by the trial that crossed it (even at `workers: 1`) plus every other trial already in flight, i.e. bounded by roughly `workers × per-trial cost`. Size the cap below the hard ceiling you can tolerate, or lower `workers`, to tighten the overshoot. The same semantics apply to the `--cost-limit` CLI flag, which sets this field.
- `max_trial_tokens` (int ≥ 1 | null, default `null`) is an opt-in per-trial ceiling on cumulative model tokens (prompt + completion). `null` leaves trials uncapped on tokens; a value stops a trial that reaches it with termination reason `trial_token_budget`, bounding a runaway that loops without progress before the wall-clock budget is spent. `TaskConfig.max_trial_tokens` overrides this per task.
- `max_requests_per_second` applies a global limiter across worker threads.
- `max_attempt_retries` retries transient failures (`rate_limit`, `api_error`, `timeout`) before marking a trial failed.
- `compute.log_tail` (default `500`, must be `>= 1`) bounds the `docker compose logs --tail` line count captured per service when a multi-service trial fails or grades red on the per-trial backend.
- `compute.capture_logs_on_success` (default `false`) is a debug escape hatch: when `true`, per-service logs are captured for successful trials too, not only failures.
- `compute.grpc_max_message_mb` (default `50`, accepted `4`–`2047`) is the largest gRPC message, in MiB, sent or accepted between the engine, the runner and the grader: a trial's registration (which carries `initial_state` inline), the captured final state (`GetState`), the grader's `Grade` request and its substrate reads of the runner's state. The engine bounds its own channels with it and passes it to every runner container it starts as `TOLOKAFORGE_GRPC_MAX_MESSAGE_MB`; a separately deployed runner or grader sets that variable to the same value. A message above the bound fails the call with an error naming this setting. See [RUNNER.md § gRPC message size](RUNNER.md#grpc-message-size).
- `compute.state_read_timeout_s` (default `20`, any positive number) is how long, in seconds, the runner waits for one read of a trial's live state from the process holding it — an MCP server subprocess or an app world service — before the final-state capture (`GetState`), grading or a substrate read fails with an error naming this setting. Raise it for a state holder that loads a large world on first contact (e.g. `180` for a ~100 s cold load). Every runner deadline waiting on such a read grows with it. The engine passes it to every runner container it starts as `TOLOKAFORGE_STATE_READ_TIMEOUT_S`; a separately deployed runner sets that variable itself. See [RUNNER.md § State read timeout](RUNNER.md#state-read-timeout).
- `compute.trial_data_delivery` (default `inline`, or `mount`) is how a trial's bulk data moves between the engine and the runner — a property of the deployment, not of a task (ADR-0068, ADR-0072). Under `mount` the adapter names a task's files by `pack:` address, SHA-256 and size instead of carrying them base64-encoded in the registration message, and the engine bind-mounts its copy of the task directory read-only into the runner, which copies and verifies every file; and the runner writes the trial's final state to a per-trial directory the engine mounts writable, which the engine copies into the trial bundle as `final_state.json` without parsing it. It applies to a task whose runner a `trial`-scope stack owns; any other task stays inline, with a log line saying why. A run with the `grader_rpc` or `queue` grader, or with snapshot grade bundles, is refused for tasks delivered this way. See [TASK_DESCRIPTION_SCHEMA.md § `tool_artifact_refs`](TASK_DESCRIPTION_SCHEMA.md#tool_artifact_refs-the-tasks-files-by-reference-adr-0068-adr-0072).
- `queue_backend: postgres` enables distributed queue/state using Postgres; set `queue_postgres_dsn`.
- If `evaluation.task_packs` is empty, `tasks_glob` is resolved relative to the working directory.
- If `evaluation.task_packs` is set, relative `tasks_glob` patterns are resolved under each task-pack root and merged.
- If `evaluation.task_packs` is set, `tasks_glob` must be relative (absolute patterns fail fast).
- For Docker runs with external task packs, mount packs into the orchestrator/mock-web containers and set:
  - `TASK_PACKS_DIRS` for orchestrator-visible pack roots
  - `TASKS_DIRS` for mock-web task roots (category directories)
- Recommended: generate compose override from config via
  `uv run python scripts/generate_task_pack_compose_override.py --config examples/native/coding/run_configs/dev.yaml --output docker-compose.taskpacks.override.yaml`
- For long runs, inspect progress with:
  `tolokaforge status --run-dir <output_dir_timestamped>`
- For Postgres queue status (no local `run_queue.sqlite`):
  `tolokaforge status --run-dir <any_existing_dir> --config examples/native/coding/run_configs/dev.yaml`
- For distributed worker mode:
  `tolokaforge prepare --config examples/native/coding/run_configs/dev.yaml --run-dir <run_dir> --reset-queue`
  `tolokaforge worker --config examples/native/coding/run_configs/dev.yaml --run-dir <run_dir>`
- For multi-runner distributed execution (e.g., GitHub Actions matrix), use
  `queue_backend: postgres` with a shared `queue_postgres_dsn`.

### `rate_limit_probe:` — measure a provider's served throughput

Off by default. When enabled, 429s retry at a **fixed** interval until a
generous per-call wall-clock budget is spent, instead of riding the standard
five-attempt exponential backoff. Everything that is not a 429 keeps the
standard bounded path, so a dead upstream cannot inherit the long budget.

The mode also records the **goodput** telemetry the measurement is actually made
from — successful calls, their duration and their tokens, per `(role, model)` and
per fixed-width absolute-time window. See
[OUTPUT_FORMAT.md](OUTPUT_FORMAT.md:1) § `probe_*` for the arithmetic and the
cross-leg summing rule.

```yaml
orchestrator:
  timeouts:
    episode_s: 14400              # 4 h — a probe absorbs 429s by sleeping
  rate_limit_probe:
    enabled: true
    retry_interval_s: 15          # the mean poll interval
    jitter_fraction: 0.2          # +/- 20 % so clients don't poll in lockstep
    per_call_budget_s: 3600       # "effectively infinite" per agent call
    simulator_per_call_budget_s: 600   # shorter: the simulator isn't measured
    bucket_width_s: 30            # goodput window; MUST match across run legs
    max_buckets: 4096             # per-trial window cap (memory bound)
```

| Field | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Arms the mode. Nothing changes while it is `false`. |
| `retry_interval_s` | `15.0` | Mean wait between 429 retries. Constant by design: a blocked client polls `1 / retry_interval_s` times per second, so blocked client-time is recoverable from the 429 count. |
| `jitter_fraction` | `0.2` | Symmetric jitter as a fraction of the interval (`interval x (1 +/- f)`). Without it, every client blocked at the cap retries in lockstep — burst, all rejected, wait, burst — which biases the measurement and is harsher on the provider. The mean interval is unchanged, so the poll-rate inversion still holds in expectation. `0.0` restores the exact fixed interval. |
| `per_call_budget_s` | `3600.0` | Wall-clock budget for one **agent** call's 429 retries. Exhausting it reraises the last 429, which surfaces as `termination_reason: rate_limit`. A *floor*, not an exact ceiling: `stop` is evaluated on an attempt's outcome, so a call overshoots by up to one retry interval plus one attempt's own timeout budget. |
| `simulator_per_call_budget_s` | `600.0` | Same, for the user-simulator client. Deliberately shorter: the simulator shares the agent's quota so it must absorb 429s (otherwise a simulator 429 kills the trial the agent-side probe kept alive), but its throughput is not what the probe measures, so agent-sized wall time here only eats lease headroom. One turn can spend it three times over — the reply guard regenerates a user reply a detector flags instead of editing it — so the per-turn ceiling below multiplies it. |
| `bucket_width_s` | `30` | Width of one goodput window, **whole seconds**. Windows are anchored on the Unix epoch, not on run start, so simultaneous run legs emit the same boundaries and can be summed window by window. **Every leg of one measurement must use the same width** or the series do not align. Whole seconds keep every boundary an exact integer epoch, so the timestamps match byte-for-byte across legs. |
| `max_buckets` | `4096` | Per-trial cap on how many `(role, model, window)` **rows** may be opened, so memory is bounded. A two-role trial consumes two rows per window, so at 30 s this is ~34 h for a single `(role, model)` series and ~17 h for the two-role default. Past the cap a recording still lands in the flat and per-`(role, model)` totals but cannot open a new row; `Metrics.probe_dropped_buckets` counts the refused rows (also rows, not windows), so truncation is never silent. Refusing *new* rows rather than evicting old ones keeps the retained series a contiguous prefix — a series with a hole would let a cross-leg sum silently undercount. The cap is global rather than per series, so a high-volume role can consume all of it. |

Cumulative totals alone are not sufficient, which is why the windows exist:
measured goodput decays at a **constant** offered concurrency while the rejection
rate climbs, and a single average reports neither end. Figures in
[OUTPUT_FORMAT.md](OUTPUT_FORMAT.md:1) § Field observations.

Two invariants are enforced by raising — at config load against
`orchestrator.timeouts.episode_s`, and again per task against the *effective*
episode budget after the `min(task trial_seconds, run episode_s)` clamp:

- `episode_s > 3600` — a probe on a minutes-long episode budget dies on the
  episode timeout instead of measuring anything.
- the whole **per-turn 429 ceiling** must be strictly below `episode_s`:

  ```
  turn_wall_ceiling_s = per_call_budget_s + 3 x simulator_per_call_budget_s
                      + 4 x (retry_interval_s x (1 + jitter_fraction) + 737)
  ```

  The episode timeout is only evaluated *between* turns, and one turn issues the
  agent's `generate` plus up to **three** user-simulator `reply` calls: the reply
  guard discards a reply a detector flags and regenerates it, up to
  `USER_REPLY_MAX_ATTEMPTS` times, and a 429 does not consume one of those
  attempts. `stop` is evaluated on an attempt's *outcome*, so each of those four
  calls can overrun its budget by one jitter-maximum retry interval plus one
  attempt's own ceiling (`737 s` = the client's `6 x 120 s` timeout budget plus
  its inner backoff). Worst-case trial wall time is therefore
  `episode_s + turn_wall_ceiling_s`, and holding the ceiling below `episode_s`
  bounds it under the `max(300, episode_s * 2)` queue lease. At the defaults the
  ceiling is `5400 + 3020 = 8420 s` against a 14400 s budget.

  The attempt count is a module constant rather than a config field
  (`tolokaforge/core/models/run_config.py`): it is a multiplier this invariant
  reads, so a run config able to raise it could defeat the invariant from the
  config file.

  `retry_interval_s` and `jitter_fraction` are part of the invariant on purpose:
  the defaults plus a large `retry_interval_s` alone can blow the lease.

This bounds what the *probe* adds. It does not bound tool execution, grading, or
a runaway upstream stream — the loop has no per-turn timeout, and an attempt's
`timeout` is a per-read httpx timeout unless a model preset sets
`api_call_wall_timeout_s`. Those components behave identically on a probe-off
run, so the guarantee is "enabling the mode cannot be what pushes a trial past
its lease", not "a trial can never outlive its lease".

`episode_s` is the only ceiling that has to move: the queue lease is derived
from it.

The mode reaches the agent client, the user-simulator client, and the
per-trial counters (both censuses). It deliberately does **not** reach the rubric
judge (grading must not probe) or a `--fallback-models` chain — a chain plus
`enabled: true` is rejected, because switching models mid-probe attributes one
model's 429s to another. There is no env override: the config block is the only
activation channel, so a client built without one never probes regardless of the
environment.

**A probe run must never produce a leaderboard number.**
`Metrics.latency_total_s` is trial wall time, so every latency figure on a
probe run is inflated by 429 sleep; `metrics.yaml` records
`rate_limit_retries` / `rate_limit_wait_s` and the per-`(role, model)`
`rate_limit_by_role_model` breakdown as the mechanical marker (see
[OUTPUT_FORMAT.md](OUTPUT_FORMAT.md:1) § `metrics.yaml`).

**What the artifacts do and do not prove.** A non-zero `rate_limit_wait_s`
proves the mode was on. The converse does not hold: a probe run that found
headroom and hit no 429s leaves every 429 counter at zero, which is
indistinguishable from a normal run *on the 429 census alone* — the `probe_*`
goodput census is populated either way and does distinguish them, but it is not a
gate. The engine does not archive the resolved run config into the output bundle,
so a mode-consistency gate has to compare against the config it dispatched — that
gate belongs to whatever dispatches the run, not here.

**Do not trust the 429 census on its own.** It is schedule-dependent (it counts
how often *your* clients chose to poll) and, for some providers, silent — a
provider can throttle by slowing calls down instead of rejecting them, and then
only goodput and latency show the ceiling. That is why the success census is
recorded. Measured figures: [OUTPUT_FORMAT.md](OUTPUT_FORMAT.md:1) § Field
observations.

### `reasoning:` — declarative thinking configuration

`reasoning:` is a **struct**, not a bare string. Bare strings (`reasoning: medium`) are rejected at load time with a migration pointer.

Schema:

```yaml
reasoning:
  mode: off | adaptive | budget       # default: off
  budget_tokens: <int>                 # honoured when mode=budget (Anthropic thinking)
  effort_hint: low | medium | high | xhigh | max   # provider-native effort string
  display: visible | summary | omitted # default: visible
```

`reasoning:` is validated at config load: `mode`, `effort_hint` and `display`
must be declared values, and every field must be its declared type — a quoted
`budget_tokens` is read as the int it names, and a value that is not a number
is refused.

`xhigh` and `max` are OpenAI tiers above `high`. A route that refuses a
level declares it through `param_value_rules`, and the first model call
refuses to build the request, naming the remaining choices and the
evidence — every Gemini preset declares both, since `high` is Gemini's top
tier. A level no route refuses is sent as asked.

Examples:

```yaml
# No reasoning requested (default).
reasoning:
  mode: off

# Adaptive — forward the native effort hint (Claude 4.5/4.6, OpenRouter
# `reasoning.effort` dict, OpenAI `reasoning_effort`). NOT accepted on
# Claude 4.7 — raises ValueError on the `anthropic_claude_4_7` preset.
reasoning:
  mode: adaptive
  effort_hint: medium

# Budget (Anthropic-native) — send the canonical litellm `thinking` kwarg
# with a concrete token budget. REQUIRED for Claude 4.7 (it ignores the
# adaptive effort dict). `budget_tokens` is mandatory unless the preset
# declares `reasoning_budget_default`; the `anthropic_claude_4_7` preset
# ships `reasoning_budget_default: 8000`, so the bare form is valid for
# Claude 4.7:
reasoning:
  mode: budget
  budget_tokens: 8000   # explicit — wins over preset default

# Claude 4.7 shortcut — uses the preset-level default (8000 tokens):
reasoning:
  mode: budget

# Budget on non-Anthropic presets (OpenAI GPT-5, Grok, Qwen) falls back to
# the effort-kwarg path — `budget_tokens` is silently unused because no
# cross-provider canonical budget kwarg exists. Provide `effort_hint` when
# going through these presets:
reasoning:
  mode: budget
  budget_tokens: 8000
  effort_hint: high
```

Preset-driven routing summary (see `docs/LLM_LAYER.md` § `params_policy`
for the full matrix):

| Preset family | `mode=adaptive` emits | `mode=budget` emits | Sampling dropped when thinking |
|---|---|---|---|
| `anthropic_claude_4_7` (Opus/Sonnet 4.7) | **`ValueError`** | top-level `thinking={type, budget_tokens}` | ✅ (`temperature` / `top_p` / `top_k`) |
| `anthropic` (Claude ≤ 4.6) | `extra_body.reasoning.effort` | effort fallback | ❌ |
| `openai_gpt5` / `xai_grok` / `qwen` | `reasoning_effort` or `extra_body.reasoning.effort` | effort fallback | ❌ |
| `default` / `aws_nova` | *(nothing)* | *(nothing)* | ❌ |

Semantics are mapped per-provider by
[`tolokaforge/core/llm/params_policy.py`](../tolokaforge/core/llm/params_policy.py);
see [`docs/LLM_LAYER.md`](LLM_LAYER.md) for the full translation table.

### Model Capability Presets

Model capabilities are auto-detected from model name/provider using preset definitions in `tolokaforge_models/data/model_presets.yaml`. A route prefix (`openrouter/`, `litellm_proxy/`, `self-hosted/`) does not change the preset a bundled glob picks, except for presets that route by `match_provider` (`aws_nova`); a route-prefixed name that resolves to `default` while its last segment matches a preset earns a warning from `tolokaforge config validate` and at run start (see [TROUBLESHOOTING.md](TROUBLESHOOTING.md#a-route-prefixed-model-name-resolves-to-the-default-preset)). To pin a name to a preset other than the one the bundled table picks for it, for example to keep the preset a recorded run used, declare an overlay preset whose `match` names it (`match: ["<name>"]`) and that carries that preset's axes; overlay presets are matched first (see [Preset overlay file](#preset-overlay-file-no-engine-release-required)). Override auto-detected capabilities via the `capabilities` field in model config:

```yaml
models:
  agent:
    name: openai/gpt-5.4
    capabilities:
      dict_map_prompt_hints: true  # Inject hints for typed dict-map parameters
```

Available overrides:
- `api_call_timeout_s` (positive number) — per-call read/connect timeout for this model; use it to bound one judge attempt without changing other roles.
- `dict_map_prompt_hints` (bool) — enables the `DictMapHints` prompt policy which appends explicit hints to the system prompt about dict-map parameters (`additionalProperties: {schema}`). When enabled together with `StrictSchema` (auto-enabled for GPT-5 models), both schema-level enriched descriptions AND system prompt hints are applied. Dict-map detection uses the shared `detect_dict_maps()` utility in [`tolokaforge/core/llm/dict_maps.py`](../tolokaforge/core/llm/dict_maps.py).
- `supports_typed_dict_maps` (bool) — whether model handles typed dict-map schemas natively (without `StrictSchema` rewriting)
- `supports_schema_extras` (bool) — whether model accepts `title`, `examples`, `minProperties`
- `fixed_temperature` (float | null) — force specific temperature; sent even when sampling parameters are declared unsupported
- `supports_seed` (bool) — whether model accepts seed parameter
- `supports_sampling_params` (bool) — `false` sends no `temperature` / `top_p` / `top_k` from the config or the caller; `true` sends them on a model whose preset declares `false`
- `unwrap_input_key` (bool) — unwrap Nova/Bedrock `{input: args}` wrapper
- `tool_content_format` (`"anthropic"` | `"openai"`) — selects the content policy that formats tool results; any other value leaves the preset's in place. A preset whose policy already has that format keeps its own policy (the Gemini presets' `gemini` is OpenAI-shaped, so `"openai"` leaves it, and its `$ref` wrap, in place). Otherwise the first registered policy with that format and the preset policy's `$ref` wrap setting is selected; when none exists (`"anthropic"` on a Gemini preset) the override is refused with the gap named rather than applied without the wrap
- `supports_tool_images` (bool) — `true` selects a content policy that sends image blocks in tool results (`anthropic`); `false` a text-only one (`openai`). A preset whose policy already matches the value keeps it (`false` on a Gemini preset leaves `gemini` in place, and on `aws_nova` leaves `nova`, so the recorded `resolved.content_policy` stays the preset's name). The selection keeps the preset policy's `$ref` wrap setting, so `true` on a Gemini preset is refused until a policy offering both is registered
- `gemini_drop_placeholder_signature` (bool) — passed to the preset's reasoning codec as `drop_placeholder_signature`: whether the `gemini` codec drops OpenRouter's short placeholder `thought_signature` blocks before replaying them (on by default). A codec that takes no such argument refuses it
- `reasoning_history` (`"auto" | "all" | "none" | "last"`) — how many assistant turns replay their reasoning on the wire. The codec decides what *shape* replayed reasoning takes; this decides how many turns carry it, which is what costs input tokens on every later turn. `last` keeps only the most recent turn that carries any. A turn carries reasoning when the route's codec would put a payload on the wire for it, so opaque blocks — Gemini's `reasoning.encrypted`, Anthropic's `redacted_thinking` — count like readable thinking and `none` drops them too. `auto` (the default) defers to the route. A route that *requires* replay — Anthropic needs thinking blocks back alongside tool results — overrides this, so setting `none` there is ignored rather than producing a provider error. Recorded messages keep their reasoning either way; only the wire copy changes
- `observation_window` (int | null) — how many of the most recent `role=tool` observations stay full-length on the wire. `tool_output_max_chars` bounds one observation once; this bounds what every later turn re-sends, which in a long trial is the larger number. Older observations keep their place and their order, with content replaced by a line naming how much was dropped. `null` (the default) sends every observation in full. A negative value or a non-integer is refused, not rounded. Recorded messages keep their full content either way; only the wire copy changes
- `observation_window_polling` (int) — how many turns the window boundary holds still before it advances. Collapsing an observation rewrites the wire history at that position, so a boundary that advances every turn rewrites the prefix every turn and the provider's cached prefix never survives; holding it still makes that rewrite occasional, at the cost of carrying up to `polling - 1` extra observations. Defaults to `1`, must be positive, and is ignored when `observation_window` is `null`
- `tool_output_max_chars` (int | null) — the most characters of one tool result the agent's model reads. A longer result reaches the model as its head and tail with a line between them naming how many characters were dropped and asking for a narrower request; the trial's tool-call record and the grader read the full result either way. It composes with the cap a task declares ([TASKS.md § Capping tool output](TASKS.md#capping-tool-output)) and a tool's own bound, and the tightest wins. Overrides the cap a preset names (`moonshot_kimi_k3` names `32768`); `null` clears it. Zero, a negative value or a non-integer is refused. Use it as a run-wide safety net when a task pack's tools can return payloads larger than the model should read in one turn: `models.agent.capabilities.tool_output_max_chars: 200000`. See [LLM_LAYER.md § Tool-output truncation](LLM_LAYER.md#tool-output-truncation)
- `reasoning_via_extra_body` (bool) — send reasoning via `extra_body` (OpenRouter)
- `reasoning_via_thinking_kwarg` (bool) — send `reasoning.mode: budget` as litellm's top-level `thinking={"type": "enabled", "budget_tokens": N}` (direct Anthropic transport); `reasoning_via_extra_body` wins when both are set
- `drop_sampling_when_thinking` (bool) — drop `temperature` / `top_p` / `top_k` from a request that carries a reasoning kwarg
- `reasoning_budget_default` (int | null) — the `budget_tokens` sent when `reasoning.mode: budget` names none

GPT-5, GPT-6 and the o-series presets declare `supports_sampling_params: false`, so these models get no `temperature` / `top_p` from any config. A direct-OpenAI config that wants its temperature honoured takes it back for itself:

```yaml
models:
  agent:
    provider: openai
    name: gpt-5.2
    temperature: 0.7
    capabilities:
      supports_sampling_params: true
```

or, for every `provider: openai` config of a run, in an operator overlay: `providers: {openai: {params: {supports_sampling_params: true}}}`. Both are for direct-OpenAI transports only. Do not set it on a `provider: openrouter` config, and do not flip it on the `openai_gpt5`, `openai_gpt6` or `openai_o_series` preset itself in an overlay: a gateway's resolved route for an OpenRouter-namespaced name goes out through litellm's `openai` transport, which refuses the `temperature` for the GPT-5 and o-series names before sending (`UnsupportedParamsError`); for GPT-6, no OpenRouter endpoint applies it (see [LLM_LAYER.md § litellm OpenRouter routing caveat](LLM_LAYER.md#litellm-openrouter-routing-caveat)).

#### Prompt caching (preset-driven only)

Prompt caching (Anthropic ephemeral `cache_control`) is preset-driven, **not**
a `capabilities:` override in Stage 6. Anthropic-family presets
(`anthropic`, `anthropic_claude_4_7`) default to
`cache_policy: anthropic_ephemeral`; every other preset carries `cache_policy: none`.
To disable caching for an ablation study, edit
[`tolokaforge_models/data/model_presets.yaml`](../tolokaforge_models/src/tolokaforge_models/data/model_presets.yaml:22)
and set `cache_policy: none` on the preset. Observe cache-hit rates via
`Metrics.usage.cache_read_input_tokens` + `cache_creation_input_tokens` in
`metrics.yaml`.

To add support for a new model, add an entry to
`tolokaforge_models/data/model_presets.yaml`. Nine slots exist today —
`schema_sanitizer`, `prompt_policy`, `content_policy`, `response_policy`,
`reasoning_codec`, `cache_policy`, `params_policy`,
`message_assembly_policy`, `assistant_text_policy` — each mapping 1:1 to
a class registry in
[`tolokaforge/core/llm/presets.py`](../tolokaforge/core/llm/presets.py).
The overlay validator rejects unknown slot names (`ValueError` with a
`difflib.get_close_matches` suggestion), unknown nested `params:`
keys inside a slot block, and unknown `openrouter_defaults:` keys (refused
in the same words as an unknown key under `models.<role>`). See
[ADR-0030 § Extension-point surface](adr/0030-tolokaforge-models-split.md#extension-point-surface-new--widening).

Each slot value takes one of two shapes:

1. **Bare `name` (legacy).** Deprecated since v0.17.0; removed in
   v0.18.0. Works for slots whose class takes no constructor kwargs.
2. **`{name, params}` mapping (recommended).** The `params` dict is
   forwarded to the class constructor, so a policy configurable at YAML
   level (e.g. Gemini's placeholder-signature filter, Nova's alternate
   filler string) needs no engine code change.

```yaml
presets:
  my_new_model:
    match: ["my-provider/my-model*"]
    schema_sanitizer: strict                     # bare name — no ctor kwargs needed
    prompt_policy: dict_map_hints
    cache_policy: none
    reasoning_codec: {name: gemini, params: {drop_placeholder_signature: true}}
    message_assembly_policy: {name: nova, params: {empty_assistant_filler: "Sure."}}
    # Top-level `params:` is the `GenerationParams` shorthand — its keys must
    # match `GenerationParams.KNOWN_KEYS`:
    params:
      supports_seed: true
      reasoning_via_extra_body: true
```

**Deprecation window.** `_RECOGNISED_OVERRIDE_KEYS` (the
`capabilities:` bespoke override keys landing on
`ModelConfig.capabilities`) follows the same v0.17.x → v0.18.0 window
as bare `name` slot values and is removed together in v0.18.0 — see
[#1017](https://github.com/Toloka/tolokaforge/issues/1017).

**Mutex on the `params_policy` slot.** A preset may declare **either** a
top-level `params: {…}` shorthand (the historical form; treated as
`params_policy: {name: generation_params, params: {…}}`) **or** a
slot-nested `params_policy: {name: …, params: {…}}` — never both.
Overlay load raises `ValueError` naming both source keys and the preset;
merging or picking one silently would produce a fingerprint that
disagrees with the actual constructor kwargs.

**Legacy `capabilities:` overrides — modern equivalents.** The
per-`ModelConfig` `capabilities:` block still accepts the historical
bespoke keys (`gemini_drop_placeholder_signature`,
`dict_map_prompt_hints`, `supports_typed_dict_maps`, …). The modern
equivalent lives in the preset overlay under the appropriate slot: e.g.
`capabilities: {gemini_drop_placeholder_signature: true}` is equivalent
to a preset overlay that declares
`reasoning_codec: {name: gemini, params: {drop_placeholder_signature: true}}`.
The legacy keys stay accepted through v0.17.x and go away in v0.18.0
alongside `_RECOGNISED_OVERRIDE_KEYS`.

### Provider bindings (`providers.yaml`)

Provider transport knobs — endpoint URL, credential env-var names, routability
under an `LLM_PROXY_BASE_URL` gateway, rotation env-var, rate-limit text
patterns, and Nova-shaped slug rewrite / per-attempt transport pinning —
ship as data in
[`tolokaforge_models/data/providers.yaml`](../tolokaforge_models/src/tolokaforge_models/data/providers.yaml).
Six entries today: `openrouter`, `openai`, `anthropic`, `gemini`, `nova`,
`mock`. Loaded once at `LLMClient` construction via
[`get_provider_binding`](../tolokaforge/core/llm/providers.py). Onboarding a
new provider or adjusting a shipped provider's transport is one YAML edit —
no `client.py` / `proxy.py` change.

Schema fields (see
[`ProviderBinding`](../tolokaforge/core/llm/providers.py) and
[`docs/LLM_LAYER.md`](LLM_LAYER.md#provider-bindings) for the full contract):

| Field | Meaning |
|---|---|
| `endpoint` | Provider base URL (informational; may be pinned per-attempt when `kwargs_pin_transport=true`). |
| `api_base_env` | Env-var name a deployment may set to override `endpoint` — the client `os.environ.setdefault(api_base_env, endpoint)` at init. Nova's `NOVA_API_BASE`. |
| `api_key_env` | Primary credential env-var name; read via `SecretManager`. The env var `_rotate_key` republishes into `os.environ` after picking the next key on the direct-provider path (OpenRouter's `OPENROUTER_API_KEY`). |
| `api_keys_env` | Rotation-list env-var name (comma-separated). `None` disables rotation. OpenRouter's `OPENROUTER_API_KEYS`. |
| `unroutable` | The `LLM_PROXY_*` gateway rejects the provider at config time even when named explicitly in `LLM_PROXY_PROVIDERS`. `mock` and `nova`. |
| `custom_llm_provider` | Value pinned into `kwargs["custom_llm_provider"]` — Nova: `"openai"`; OpenRouter: `"openrouter"`. When `None`, compound providers (`openrouter/google`) fall back to `provider.split("/")[0]`. |
| `rate_limit_patterns` | Regex strings compiled once at construction and consulted by `LLMClient._is_rate_limit_exception`'s tier-3 text fallback and by `LLMClient.classify_loop_error`. Every shipped non-mock provider carries the same `DEFAULT_RATE_LIMIT_PATTERNS` list; onboarding a provider whose rate-limit prose differs is a YAML edit. |
| `slug_rewrite` | Two-step per-attempt rewrite of `kwargs["model"]`: `strip_prefix` then `ensure_prefix`. Nova: `nova/` → `openai/`. |
| `format_model_name_bare` | When `true`, `litellm_model_id` (the model string `LLMClient` sends) returns `config.name` as-is. Nova only. |
| `kwargs_pin_transport` | When `true`, `endpoint` and `api_key_env` are read fresh per attempt and pinned into `kwargs["api_base"]` / `kwargs["api_key"]` (fails loud when `api_key_env` resolves empty). Nova only. |

`providers.yaml` ships inside the `tolokaforge-models` wheel at
`tolokaforge_models/data/providers.yaml`. Its bytes contribute to
`engine_run_state.json`'s `models_fingerprint.content_sha256` alongside
`pricing.json` and `model_presets.yaml` — see [`OUTPUT_FORMAT.md`](OUTPUT_FORMAT.md)
and [ADR-0030 § "Fingerprinting for auditability"](adr/0030-tolokaforge-models-split.md#fingerprinting-for-auditability).

### Preset overlay file (no engine release required)

For models that reuse existing policy classes, you don't need to release the
engine to add or adjust a preset. Point TolokaForge at a second YAML file that
gets merged onto the bundled `model_presets.yaml` at startup. See
[ADR 0002 — External model registry](adr/0002-external-model-registry.md)
for the rationale and [`docs/ADD_NEW_MODEL.md`](ADD_NEW_MODEL.md) for a
walkthrough.

Set the overlay path two ways; precedence is **CLI flag > config field**:

1. CLI flag: `--presets-file overlay.yaml` on `run`, `prepare`, `worker`, and
   `config validate`. Use this for one-off overlays — smoke-eval iterations,
   ablations, anything you don't want to commit alongside the run config.
2. Run-config field — commit the overlay path next to the run definition
   when an overlay is part of *what this benchmark is*:

   ```yaml
   engine:
     presets_file: ./overlay.yaml   # relative to the working directory
   ```

The overlay file uses the schema of `model_presets.yaml` (`default:`,
`presets:`, `providers:`) plus one block the bundled file has no use for:

```yaml
litellm_models:                    # models litellm's own map does not carry
  meta/muse-spark-1.2:
    supports_function_calling: true
    supports_reasoning: true       # needed when the config sets models.agent.reasoning
    evidence: "2026-08-10, litellm 1.96.0: no entry, so meta refused tools
      before sending; admitting them returns a correct tool call."
```

Each entry declares what a model accepts on the wire, with the observation
behind it, and admits exactly the parameters its flags name for that model's
calls. Nothing else changes, and nothing is written into litellm's global
map. The key is a full `<provider>/<model>` litellm id, where `<model>` is the
config `name` verbatim, slashes included: `provider: openai` + `name:
self-hosted/qwen3.6-35b-a3b` is keyed `openai/self-hosted/qwen3.6-35b-a3b`. An
entry stored under the raw `name` instead, whose first segment names no
provider (`self-hosted/qwen3.6-35b-a3b`), is an ERROR in `config validate` and
stops `run` / `prepare` / `worker`, with a message naming the key found and the
key to rename it to; the check covers every role in `models:` and every
fallback. A raw key whose first segment names a provider (`anthropic/<model>`
for `provider: openrouter`) is that provider's config's key: it is left alone,
admits nothing for this config, and `config validate` reports it as an INFO.
See [`docs/LLM_LAYER.md`](LLM_LAYER.md#when-litellm-has-never-heard-of-the-model).

`config validate` treats a model absent from litellm's map as an *unknown*,
not a refusal — it emits an INFO with the exact `litellm_models:` entry to
declare, and does not exit non-zero. A `False` from a *mapped* entry stays an
ERROR (WARNING for `openrouter/` providers).

Overlay
presets are prepended to the iteration order so first-match-wins lets you
shadow a bundled preset. Same-named overlay presets *replace* the bundled
entry (logged at INFO so the replacement is visible). Policy-name strings
(`schema_sanitizer`, `prompt_policy`, etc.) must resolve to a class already
shipped in the engine — overlays can compose existing policies but cannot
introduce new classes. Unknown names raise `ValueError` at startup naming
both the overlay file and the offending key.

#### Distributed-worker propagation

`tolokaforge prepare --presets-file overlay.yaml ...` persists the resolved
overlay path into `engine_run_state.json` alongside the run queue, together
with the `models_fingerprint` of the fully-resolved preset + pricing +
certificate state (see [`docs/OUTPUT_FORMAT.md`](OUTPUT_FORMAT.md#engine_run_statejson)
for the on-disk schema). The overlay is folded into the fingerprint's
`content_sha256`, so two runs that resolve to different preset tables record
different digests — a completed run identifies both the overlay path and the
exact model-data snapshot it was scored against. Worker subprocesses launched
later from the same `--run-dir` pick up the overlay path automatically — you
don't have to thread the flag through every `tolokaforge worker` invocation.
A worker-side `--presets-file` flag still wins over the persisted value when
both are set.

## Task Specification (`task.yaml`)

```yaml
task_id: "browser_simple_navigation"
name: "Simple Browser Navigation"
category: "browser"
description: "Navigate to the mock Example Domain page"
initial_user_message: "Open example.com and tell me the page title."   # optional — pinned opener, delivered verbatim as turn 1

initial_state:
  json_db: "initial_state.json"          # required when db_query or db_update is enabled
  filesystem:
    copy:
      - from: "fixtures/file.txt"
        to: "/env/fs/agent-visible/file.txt"
  mock_web:
    base_url: "http://mock-web:8080"
  rag:
    corpus_dir: "rag/corpus"
    # backend: "rag_service"     # which registered search backend serves the corpus: rag_service | bm25 | a registered name
    # backend_config: {}         # opaque config for that backend (bm25: see below)
    # tool:
    #   name: "search_kb"        # the agent's search tool
    #   description: "..."       # default: the rag-service tool's description

system_prompt: null

agent_prompt_contract: null           # optional — a shipped contract name or a file beside the task

interaction_mode: "conversational"   # or "agent_only" — see below

tools:
  agent:
    enabled: ["browser", "read_file", "write_file", "db_query", "search_kb"]
  user:
    enabled: []

actors:
  user:
    mode: "scripted" # "scripted" or "llm"
    persona: "cooperative"
    backstory: ""
    scripted_flow:
      - if_assistant_contains: "done"
        user: "Thanks!"
      - default: "Please continue."
    # simulator: "builtin"      # which registered simulator produces the dialogue
    # simulator_config: {}      # opaque config for a non-builtin simulator
    stop_tokens: ["###STOP###"]  # tokens that end the dialogue (see docs/TASKS.md)
    stop_with_text: "deliver"    # "deliver" or "end"
    tool_turns: "shared"         # "shared" or "isolated" (see docs/TASKS.md)
    # max_tool_steps: 10         # isolated only
    # first_agent_message: "Hi! How can I help you today?"  # the agent's opening line

policies:
  guidance:
    - "Use the browser tool to navigate"
  disallowed_actions: []

metadata:
  complexity: "medium"                # optional analytics slice
  expected_failure_modes: ["tool_arguments", "timeout_or_resource"]
  tags: ["onboarding", "browser-basics"]

grading: "grading.yaml"
```

### `agent_prompt_contract:` — how the agent is asked to reply

Names the *reply contract* placed ahead of the task's own prompt: how to answer
each turn, as opposed to what the work is. A bare name selects a contract the
engine ships (`reasoning_agent` today); anything else is read as a path relative
to the task directory, the same rule `system_prompt` follows, so a pack may ship
its own. An unknown name is refused at run start rather than ignored. `null`
(the default) leaves the prompt exactly as it was.

The contract is composed, not substituted — it opens the prompt and the task's
own document follows it. An inline `policies.agent_system_prompt` still wins
outright and is reproduced byte for byte, so byte-exact replay is unaffected.

The shipped `reasoning_agent` contract asks the agent to write, in the same turn
as its tool call, what the last output showed, what remains, and what it expects
the next command to produce, and to finish by replying with no tool call once it
has verified the work. It is written for a task the agent works alone, where the
grader reads the container and never the transcript, and for models that stop
narrating when nothing rewards it. A model preset can supply it by default for
`agent_only` tasks — see [LLM_LAYER.md](LLM_LAYER.md) § Preset-level reply
contract. Background and the measurements behind the text:
[ADR-0052](adr/0052-agent-reply-contract.md).

Selecting a contract changes what the model is told, so it changes what a score
means: runs with and without one are not comparable. The field is written into
each trial's `task_config.json` for that reason.

### `interaction_mode:` — turn-loop shape

Selects whether the trial dispatches a user simulator alongside the agent.
Two values today, room for future values (e.g. `multi_actor`) as new
`TurnPolicy` implementations register in the `tolokaforge.turn_policies`
entry-point group. See [ADR-0028](adr/0028-multi-actor-turn-policy.md).

- **`conversational`** (default) — user simulator dispatched every turn.
  τ-bench and every existing pack expects this shape; leaving the field
  unset keeps that behavior byte-for-byte.
- **`agent_only`** — no user turn dispatched after the initial message.
  The agent runs until it takes a turn without calling a tool (routed to
  `TerminationReason.AGENT_DONE`), or to `max_turns` or `episode_timeout_s`.
  The user simulator is never constructed. Matches agent-driven eval shapes
  (code migration, autonomous tool-use) where the task lives entirely in the
  system prompt.

Both shapes read the same field for turn 0. `initial_user_message` is the
task's pinned opener: its text is delivered verbatim as the first user
message, whitespace included, and no simulator dispatch produces that turn.
`agent_only` **requires** it — that shape has no simulator to synthesize a
bootstrap message, so a task declaring it without an opener fails loud at
run-start. `conversational` treats it as optional: unset, the user simulator
writes turn 1. Under either mode, declaring the key with an empty or
whitespace-only value is refused at load.

**A non-empty `tools.user.enabled` needs a user turn that can call it.** The
declaration reaches the runner like the agent's — the tools are registered for
the trial — so a pack whose user turn can never make a call fails nothing at run
time and grades a `requestor: user` action, or an `executor: user` matcher,
against a call that could not have happened. Two shapes reach that state and each
is refused at load naming which one it is and the fix: `interaction_mode:
agent_only`, which dispatches no user turn at all, and a user simulator resolving
to `mode: scripted`, whose reply is text and never a tool call. `tools.user.enabled: []`
loads under both — the declaration is what is refused, not the key.

### `actors.user.simulator:` / `actors.user.simulator_config:` — which simulator produces the dialogue

`actors.user.simulator` (default `builtin`) names the implementation that
produces the user's turns, resolved against the `tolokaforge.user_simulators`
entry-point group. `builtin` is the engine's own simulator (`mode`, `persona`,
`backstory`, `scripted_flow` above configure it); a downstream package registers
an alternative — one with its own system prompt, sampling or turn structure — and
selects it here without a framework PR. Because the simulator is actor-scoped,
different tasks in a run may name different simulators; a project sets it once in
`task_defaults.actors.user.simulator` so a whole pack inherits one. An
unregistered name is refused at run start, naming the registered simulators and
the task that asked for it.

`actors.user.simulator_config` is an opaque mapping the engine passes to the
selected simulator untouched — a non-built-in simulator declares its own fields
there and validates them itself; the built-in ignores it. See
[ADR-0051](adr/0051-user-simulator-protocol-and-registry.md) and
[RUNTIME_BACKENDS.md § Plug-in extension points](RUNTIME_BACKENDS.md#plug-in-extension-points).

### `initial_state.rag:` — the knowledge base, its search backend and the agent's tool

| key | default | meaning |
|---|---|---|
| `corpus_dir` | none | Directory of the corpus, relative to the task dir. Its `.md` / `.txt` / `.json` files travel with the task and the runner builds the trial's index from them (`rag_service` indexes the `.md` / `.txt` ones; `bm25` reads all three, `.json` as `{id, title, content}` documents). Declaring it requires an actor to enable the search tool. |
| `backend` | `rag_service` | The search backend that serves the corpus, resolved against the `tolokaforge.search_backends` entry-point group. `rag_service` is the engine's hybrid rag-service (BM25 + dense, one index per trial; a run with such a task starts rag-service, see [RUNNER.md § Which engine services start](RUNNER.md#which-engine-services-start-dockerservices)). `bm25` is Okapi BM25 in the runner process: deterministic, no stack service, so its tasks start no rag-service. `typesense` is reserved: that plane is declared by an adapter that indexes host-side, not by a native task. |
| `backend_config` | `{}` | An opaque mapping handed to the backend's factory verbatim; the engine never reads its keys. `rag_service` takes none and refuses a non-empty one; `bm25` validates it into the table below. |
| `tool.name` | `search_kb` | The agent's search tool. It goes to whichever actor's `tools.<actor>.enabled` names it, and the runner binds it to the trial's index by this name. |
| `tool.description` | the rag-service tool's description | What the agent reads about the tool. Its parameters come from the backend (`rag_service`: `query`, `top_k`, `alpha`; `bm25`: `query`, and `top_k` when `agent_parameters` exposes it). |

A task that writes no `rag` block and enables `search_kb` gets the defaults. Unknown
keys in the block (a misspelt `backend`, `tool: {nme: …}`) are refused, and a
malformed block refuses the run even under `orchestrator.strict_task_load: false`
rather than dropping the task. An unregistered `backend` is refused at run start, naming the registered backends and
the task that asked for it. The typed block dumps only the keys the author wrote,
so `TaskConfig` dumps of a task declaring `corpus_dir` alone are unchanged.
`task_defaults` has no `initial_state`, so the backend is chosen per task. See
[ADR-0054](adr/0054-search-backend-protocol-and-registry.md) and
[RUNTIME_BACKENDS.md § Plug-in extension points](RUNTIME_BACKENDS.md#plug-in-extension-points).

#### `backend: bm25` — `backend_config`

Okapi BM25 over the corpus, in the runner process (`tolokaforge/core/search/bm25.py`).
The scores are bit-identical to `rank_bm25` 0.2.2's `BM25Okapi` without numpy. Every
key is optional; unknown keys and out-of-range values are refused at run start, naming
the task.

| key | default | meaning |
|---|---|---|
| `documents.format` | `auto` | `json`: each `.json` file is one `{id, title, content}` document (strings; `id` and `content` non-empty; other keys ignored). `text`: each `.md` / `.txt` file is one document, `id` and `title` its file stem. `auto`: both, by extension. Files of other extensions are skipped. |
| `documents.order` | `filename` | Documents load in sorted file-name order — the corpus order ties are broken by. |
| `documents.skip_prefix` | `"_"` | Files whose name starts with it are not documents (a `_README.md` beside the corpus). `""` skips nothing. |
| `documents.fields` | `[content]` | Which fields are indexed, joined by a space: `[content]`, `[title]` or `[title, content]`. A document whose indexed fields are blank (a blank `title` under `[title]`) refuses the trial, naming the file. The agent and the judge always read the whole `content`. |
| `tokenizer` | `whitespace_lower` | `text.lower().split()`, applied to documents and queries. The only registered tokenizer. |
| `bm25` | `{k1: 1.5, b: 0.75, epsilon: 0.25}` | `rank_bm25`'s constants: saturation, length normalisation (`0..1`), and the floor for a negative IDF as a fraction of the average IDF. |
| `ranking.top_k` | `5` | Hits per search, `min(top_k, N)`. A zero score is a hit: a query touching nothing returns the first `top_k` documents in corpus order. |
| `ranking.min_score` | `null` | Keep only hits scoring at least this much. `0.0` still keeps zero scores; a positive threshold drops the untouched documents. |
| `ranking.tie_break` | `corpus_order` | Equal scores rank in corpus order (sort key `(-score, corpus_index)`). The only rule. |
| `empty_query` | `no_results` | A blank query (empty or whitespace) renders the no-hits text; `error` renders the error text instead. Either way the agent reads text and nothing raises. |
| `render.kind` | `json` | `json`: `{"results": [{doc_id, title, source, score, text}], "total", "query"}`, `text` being the whole document; no hits: `{"message": <empty_text>, "results": [], "query"}`; an error: `{"error": <error_text>, "results": []}`. `text`: the keys below. |
| `render.empty_text`, `render.error_text` | `No relevant documents found.` / `Query is required` (json); `No results found.` / `Error: the query must not be empty.` (text) | The texts a no-hits search and an `empty_query: error` render. |
| `render.item_template` (text) | `"{index}. {title}\n   ID: {id}\n   Score: {score}\n   Content: {content}\n"` | One hit, as a `str.format` template over `{index}` (1-based), `{id}`, `{title}`, `{score}` (already formatted with `score_format`), `{content}` and `{source}` (the file name). A format spec may follow a name: `{content:.300}` cuts the document to 300 characters. |
| `render.separator` (text) | `"\n"` | Joins the hits. |
| `render.score_format` (text) | `".4f"` | How `{score}` is formatted. |
| `render.timing_suffix` (text) | `off` | `measured` appends `timing_template` after the hits (or the no-hits text; never the error text). |
| `render.timing_template` (text) | `"\n\n[Timing: retrieval={retrieval_ms}ms, total={total_ms}ms]"` | Formatted with measured integer milliseconds: `{retrieval_ms}` (scoring and ranking), `{total_ms}` (the whole call), and `{reranking_ms}`, always `0` — this backend reranks nothing; the field lets a template carry that segment. |
| `agent_parameters` | `[query]` | Which of `query` and `top_k` the agent's tool schema exposes; `query` is mandatory. An exposed `top_k` overrides `ranking.top_k` per call; an argument the schema does not expose is ignored. |

A corpus that cannot be loaded or scored refuses the trial at `RegisterTrial`,
naming the trial and, where one file is at fault, the file: a duplicate `id`, a
blank document or blank indexed fields, a malformed JSON document, an empty corpus,
or indexed text that tokenizes to no term at all.

The judge's `search_kb` reads the same index with the same ranking and gets whole
documents as `SearchHit.text`, with their titles; how much of each it shows is
`grading.llm_judge.customization.evidence.knowledge_search.snippet_chars` (200
characters by default, `null` for whole documents). A built corpus is cached in the runner process by the
corpus files' content and the config, so the trials of one task share one index.

```yaml
initial_state:
  rag:
    corpus_dir: "kb"               # {id, title, content} JSON files, or .md / .txt
    backend: "bm25"
    backend_config:
      ranking: {top_k: 5}
      render:
        kind: text                 # "1. <title>\n   ID: <id>\n   Score: 0.1234\n   Content: <content>\n" per hit
        timing_suffix: measured    # + "\n\n[Timing: retrieval=Xms, total=Zms]"
    tool:
      name: "search_kb"
      description: "Search the knowledge base."
```

## Grading Specification (`grading.yaml`)

```yaml
combine:
  method: "weighted"
  weights:                                 # one entry per component the pack configures
    state_checks: 0.4
    transcript_rules: 0.2
    trace_checks: 0.2
    llm_judge: 0.1
    custom_checks: 0.1
  pass_threshold: 0.8

state_checks:
  jsonpaths:
    - path: "$.db.orders[0].status"
      equals: "completed"

transcript_rules:
  must_contain: ["confirmed"]
  disallow_regex: ["(?i)password"]
  max_turns: 40
  tool_expectations:                       # one sub-check per declared tool,
    required_tools: ["browser"]             # graded on both substrates —
    disallowed_tools: []                    # see docs/GRADING.md § Transcript Rules

trace_checks:                              # ordering / absence / counting over the timeline
  constraints:                             # see docs/GRADING.md § Trace Checks
    - id: searched_before_answering
      description: "the policy corpus is searched before the reply is sent"
      require:
        before:
          left:  { quantifier: any,  match: { kind: tool_call, tool: { equals: search } } }
          right: { quantifier: last, match: { kind: assistant_message } }

custom_checks:                             # author-written Python, see docs/custom_checks.md
  enabled: true                            # required; false (default) disables the block

llm_judge:                                 # the judge MODEL is set once per run
                                           # under models.judge — NOT here
  judge_kind: single_shot_rubric           # optional str; picks the JudgeKind seam
                                           # entry-point name — must resolve in
                                           # tolokaforge.judge_kinds. Defaults to
                                           # single_shot_rubric. Unknown names are
                                           # refused at parse time with a message
                                           # naming the registered set.
  kind_config:                             # optional dict[str, Any] | null;
                                           # per-kind opaque options — each kind
    threshold: 0.75                        # validates its own slice inside
                                           # JudgeKind.evaluate. The framework
                                           # performs no shape checks and never
                                           # walks expand_secret_refs over it.
  customization:                           # optional; sibling of rubric
                                           # system_prompt (optional str | null):
                                           # replace the judge's default grading-stance
                                           # body; the marker contract is always
                                           # appended by the harness
    system_prompt: |
      Grade strictly against the policy.
    evidence:                              # what the judge is shown; each part is
                                           # false (off), true (on, default options)
                                           # or a mapping (on, with options)
      agent_policy: false                  # default true: the agent's policy in the
                                           # judge's opening message (agent untouched)
      knowledge_search:                    # default true: the agent's KB tools
        snippet_chars: null                # int >= 1 | null (default 200): how much
                                           # of each hit search_kb shows; null = whole
      state_diff: true                     # default true: the initial → final diff
      db: true                             # default true: get_db_state / query_db
      workspace: true                      # default true: read_file
      tool_results: false                  # default false; true == {max_chars: 2000}:
                                           # number results [call N], cut, show_call
      state_changing_calls: false          # default false: list the agent's calls
                                           # that can change state
  rubric:                                  # structured Rubric (NOT free text)
    reference: |                           # optional author-written ground truth
      The correct order total is $42.50 with apple_pay.
    criteria:
      - id: task_complete
        description: "Order was placed with the correct total and payment method"
        kind: binary
        required: true
        weight: 1.0
      - id: clarity
        description: "Confirmation message is clear and complete"
        kind: graded
        weight: 0.5
```

A whole-state hash is read only where the flag turns it on: `state_checks.hash`
carrying a `golden_actions` or `expect_initial_state` under an `enabled` that is not
truthy is rejected at load wherever the adapter grading the task answers the
hash-source question at all — both substrates test the flag before reading any
source, so a source the block declares and nothing reads is the author's defect
whatever the adapter supplies. The refusal is addressed at the source the pack
declared; where no adapter answers — the declared `adapter_type` names an adapter
this environment has not installed, or one that has not implemented the hook — the
same shape is reported unchecked at the same address. Every other authoring rule this file's
grading block is checked against — tool names, argument names, `regex` compilation —
is in [GRADING.md](GRADING.md#what-is-validated-before-a-run).

`state_checks.comparison_view` (optional) shapes both sides of that hash before it is
computed: a `version` and a list of `rules`, each an `exclude_records`, `exclude_tables`
or `normalize_ids` entry. It drops the records that do not count and re-keys generated
ids by their records' content, together with the references to them:

```yaml
state_checks:
  hash: { enabled: true, golden_actions: [...] }
  comparison_view:
    version: 1
    rules:
      - { kind: exclude_tables, tables: [lookup_log], reason: written by the read tools }
      - { kind: exclude_records, table: documents, where: { status: superseded } }
      - kind: normalize_ids
        table: documents
        key: [client_id, source_id]
        references: [{ table: corrections, field: document_ref }]
```

The block is validated when the task loads, against the tables it seeds and the masks
the hash applies after it. A pack without the block dumps, crosses the wire and hashes
byte-identically to a pack graded by an engine without the key. The rule vocabulary, the order of the pre-hash steps, the record
a grade carries and the load-time refusals are in
[GRADING.md § Comparison view](GRADING.md#comparison-view).

The rubric is a structured `Rubric` (per-criterion scoring + a required gate),
not a free-text blob; a free-text `rubric: "<text>"`, an `output_schema` field,
or a per-task judge-model field is rejected at load with a migration message.
The judge **model** is a run-level role (`models.judge`, see above) — separate
from the agent under test, with no default and no fallback.

`judge_kind` (optional `str`, default `single_shot_rubric`) picks the
`JudgeKind` seam entry-point name; the value must resolve in the
`tolokaforge.judge_kinds` group (read the current set with
[`available_judge_kinds()`](../tolokaforge/core/plugin_registry.py)). Unknown
names are refused at parse time with a message naming the registered set.
`kind_config` (optional `dict[str, Any]` or `null`) is an opaque per-kind
options bag; the framework performs zero shape checks on it and never walks
`expand_secret_refs` inside it — each `JudgeKind` implementation validates its
own slice inside `evaluate`.

`customization` is an optional block, sibling of `rubric`, holding judge-side
settings. `system_prompt` (`str | None`) replaces the judge's default grading-stance
body; the harness always appends the marker contract, so a custom prompt can never
break `submit_report` validation. `evidence` is what the judge is shown, as seven
named parts; each is `false` (off), `true` (on with its default options) or a mapping
(on with those options), and the defaults are the judge over the final state:

| part | default | what it shows the judge |
|---|---|---|
| `agent_policy` | `true` | the agent's policy / system prompt in the opening message |
| `knowledge_search` | `true` | the knowledge-search tools the agent had (rag `search_kb`, the `search_policy` passthrough, any future KB backend); `{snippet_chars: N}` is how much of each hit `search_kb` shows (default `200`, `null` for whole documents — not for `search_policy`, which renders the agent's own tool output verbatim) |
| `state_diff` | `true` | the `initial → final` diff of the database state |
| `db` | `true` | `get_db_state` / `query_db` over the final database state |
| `workspace` | `true` | `read_file` over the agent's workspace, when one exists |
| `tool_results` | `false` | every tool result numbered `[call N]` and cut at `{max_chars: N}` (default `2000`), with `show_call` returning it in full |
| `state_changing_calls` | `false` | the agent's calls that can change state, by each tool's `mutates_state`: declared by the tool's author (an MCP server's `readOnlyHint` or `_meta` read rule, a builtin's `ToolPolicy`), and by the task only where the author is silent or to tighten it to `true` (see [TASKS.md § Declaring which calls change state](TASKS.md#declaring-which-calls-change-state), [MCP_INTEGRATION.md § A read rule](MCP_INTEGRATION.md#a-read-rule)); on without `tool_results`, the results are numbered and not cut |

Turning a part off removes it — a tool is absent from the judge's schema, not
stubbed — and the *agent's* tools are untouched. A judge from the transcript alone is
`{state_diff: false, db: false, workspace: false, tool_results: true,
state_changing_calls: true}`; see [GRADING.md § Judge evidence](GRADING.md#judge-evidence).
Omitting the block leaves the judge over the final state. Every judge kind receives
these settings resolved as one `JudgeTrialOptions` (see
[JUDGE_KINDS.md](JUDGE_KINDS.md#protocol-contract)). All fields layer project → task →
run → replay, key by key and part by part: a project default under
`grading_defaults.llm_judge.customization`, the task's own block over it
(`system_prompt: null` resets a project prompt; `knowledge_search: true` resets a
project's `snippet_chars`, see [PROJECTS.md](PROJECTS.md#task-override-semantics)), the
run-level `grader.judge` block of the `judge_only` grader over that (see
[GRADER_SERVICE.md](GRADER_SERVICE.md)), and a `tolokaforge rejudge --grading`
document over the recorded result (see [JUDGE_REPLAY.md](JUDGE_REPLAY.md#judge-customization)).
A key a layer sets wins, `null` included; a key it leaves out inherits. The
effective customization a trial was graded under is recorded as
[`judge_inputs.yaml customization`](OUTPUT_FORMAT.md#trialstask_idtrial_indexjudge_inputsyaml). A malformed value,
an empty/whitespace-only `system_prompt`, or an unknown key or part under
`customization` is rejected loudly at load, and so is a key `evidence` replaced, with
a message naming its replacement:

| written | replaced by |
|---|---|
| `disable_knowledge_search: true` / `false` | `evidence.knowledge_search: false` / `true` |
| `include_agent_system_prompt: false` / `true` | `evidence.agent_policy: false` / `true` |
| `judge_snippet_chars: N` / `null` | `evidence.knowledge_search: {snippet_chars: N}` / `{snippet_chars: null}` |

A `disable_knowledge_search` or `include_agent_system_prompt` holding `null` reads as
absent; any other value of a removed key is refused, naming its replacement.

See [GRADING.md](GRADING.md#llm-judge-rubric-grading) for the judge mechanism, the
two weighting layers, and the fail-loud ERRORED status.

## Environment Variables

Common keys:
- `OPENAI_API_KEY`
- `ANTHROPIC_API_KEY`
- `OPENROUTER_API_KEY`
- `GOOGLE_API_KEY`
- `AZURE_API_KEY`, `AZURE_API_BASE`
- `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`
- `OLLAMA_API_BASE`

Routing calls through an LLM gateway (a LiteLLM proxy or equivalent) instead of
calling providers directly (`LLM_PROXY_BASE_URL`, `LLM_PROXY_API_KEY`,
`LLM_PROXY_HEADERS`, `LLM_PROXY_REQUEST_ID_HEADER`, `LLM_PROXY_PROVIDERS`) is
documented in [`docs/LLM_LAYER.md` § proxy](LLM_LAYER.md#proxy--routing-calls-through-an-llm-gateway),
including how a value may reference a secret as `${secret:NAME}`.

### Writing `.env` by hand or from a script

`DotEnvProvider` accepts `KEY=value`, `KEY="value"` and `KEY='value'`. The
unquoted form is `[^\s#]*`, so **an unquoted value containing whitespace or `#`
does not parse and the whole line is dropped.** Anything that depended on that
key then reads as unset. The provider logs a warning naming the key (never the
value) when it drops a line, so check the log if a variable you are sure you set
appears missing. Quote the value, or keep it free of whitespace.

This bites hardest with JSON values such as `LLM_PROXY_HEADERS`: pretty-printed
JSON is dropped, compact JSON is fine. A workflow that writes one should pipe it
through `jq -ce` and refuse outright if a name or value still contains whitespace,
since a silently header-less gateway call bills to nobody or fails admission far
from the cause. `.github/workflows/integrate-model.yml` does both.

Two shell notes for the same case. A `${secret:NAME}` reference survives being
written through a shell **variable**, because bash does not rescan the result of a
parameter expansion. Inlined into script text instead, bash reads `${secret:X}` as
substring syntax and silently yields an empty string, so the engine never sees the
reference and cannot raise on it.

## Output Structure

```
output_dir/
├── aggregate.json
├── failure_attribution.json
├── per_task_metrics.json
├── metadata_slices.json
├── run_queue.sqlite
└── trials/
    └── <task_id>/<trial_index>/
        ├── task.yaml
        ├── trajectory.yaml
        ├── env.yaml
        ├── metrics.yaml
        ├── grade.yaml
        └── logs.yaml
```

See `docs/OUTPUT_FORMAT.md` for details.
For runner operations and queue workflows, see `docs/RUNNER.md`.
For metrics and attribution interpretation, see `docs/ANALYTICS.md`.

## Preflight opt-outs

Two checks run before a coding-harness run spends anything, and each has an
environment-variable escape hatch for the case it cannot judge.

| Variable | Turns off | When you want it |
|---|---|---|
| `TOLOKAFORGE_SKIP_PROVIDER_PREFLIGHT` | Probing that the CLI's provider endpoint answers an authorised caller before the run starts. | An air-gapped or record-replay run, or a gateway reachable only from inside the trial container. |
| `TOLOKAFORGE_SKIP_PRICING_FRESHNESS` | Comparing the bundled pricing table's rates against the source it names, when the table is older than its staleness window. | A run not being compared on spend, or one deliberately pinned to a historical table. |

Both refuse the run when they find a problem rather than warning, because
neither failure has a reading under which the run's numbers mean anything: a
dead endpoint produces trials scored against untouched tasks, and a drifted
rate produces a cost comparison computed from prices nobody charges. Neither
refuses when it *cannot* form an opinion — an unreachable source, a scheme the
probe does not speak, or a model neither side prices all leave the run alone.
