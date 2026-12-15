# Runtime backends — how a trial actually runs

This document walks through the `RuntimeBackend` seam end-to-end: what the
Protocol demands, how each production implementation satisfies it, what
happens over the lifetime of a single trial, and how per-trial isolation
composes with the compose-as-source-of-truth manifest.

Companion reading: ADR-0007 (`RuntimeBackend` Protocol), ADR-0010 (per-trial
provisioning contract), ADR-0013 (per-trial RPC methods on the backend),
ADR-0009 (`EnvironmentManifest`), ADR-0011 (Pattern B addendum — typed
wrapper over an external artifact).

## The seam

`RuntimeBackend` is the orchestrator's execution surface. A single Protocol,
ten methods, three concerns:

| Group | Methods | Called when |
|---|---|---|
| Run-level lifecycle | `connect`, `close`, `health_check` | Once per orchestrator run |
| Per-trial provisioning (ADR-0010) | `provision`, `await_ready`, `endpoints`, `teardown`, `capture_service_logs` | Around every trial body |
| Per-trial RPC (ADR-0013) | `register_trial`, `execute_tool`, `grade_trial`, `get_state`, `reset_trial`, `cleanup_trial` | Inside the trial body |

Every implementation ships all ten. The orchestrator holds one backend
instance for the whole run; the conductor calls it per-trial.

A runtime backend answers one question: **how is a trial's sandbox built?** A
second question — **where is the whole trial sent to run?** — is a separate axis,
the **dispatch adapter** ([ADR-0064](adr/0064-dispatch-adapter-seam.md)). The two
choices are independent.

A `DispatchAdapter` (`connect` / `close` / `run_trial_node(inputs) -> TrialResult`)
is selected by the `orchestrator.dispatch` config block. When it is set,
`build_trial_execution_unit` routes trials through `RemoteTrialExecutor` and the
orchestrator builds no substrate backend — the node owns the substrate. When the
block is absent, the run takes the substrate path below with
`ProvisioningTrialExecutor`, so `shared`, `per_trial` and `in_memory` are
untouched. The in-tree `local` and `grpc_node` adapters are described under
[Dispatch adapters](#dispatch-adapters); the full dispatch story is in
[DETACHED_EXECUTION.md](DETACHED_EXECUTION.md).

```mermaid
graph TB
    subgraph Process["Orchestrator process"]
        Orch[Orchestrator]
        Cond[Conductor]
        Orch --> Cond
        Cond --> RB{"RuntimeBackend<br/>Protocol"}
    end

    RB -.implements.-> DR["SharedStackRuntimeBackend<br/>(shared stack)"]
    RB -.implements.-> LRB["PerTrialRuntimeBackend<br/>(per-trial)"]
    RB -.implements.-> IMB["InMemoryRuntimeBackend<br/>(tests only)"]

    subgraph Docker["Docker daemon"]
        SS[["Shared stack<br/>one project<br/>db + runner + rag"]]
        T1[["Per-trial stack #1<br/>own project<br/>db + runner"]]
        T2[["Per-trial stack #2<br/>own project<br/>db + runner"]]
    end

    DR -->|"one shared<br/>GrpcRunnerClient"| SS
    LRB -->|"one client per trial<br/>keyed by trial_id"| T1
    LRB -->|"one client per trial<br/>keyed by trial_id"| T2
```

Backend selection is composer-driven. The orchestrator always constructs `SharedStackRuntimeBackend` in the automatic path; the composer sequences the resolved composition plan's per-scope substrate at `connect` (run-scope stacks) and `provision` (task-scope + trial-scope stacks). Backend names still resolve through the `tolokaforge.runtime_backends` entry-point registry — a name is looked up against the registered factories at run start, and an unknown name raises an actionable error listing the registered names (see "Plug-in extension points") — but the automatic path routes to the `shared` factory regardless of a task's isolation labels.

The deprecated `orchestrator.runtime` field is a plan-shape coercion knob, not a backend selector:

- **`shared` / `per_trial`** coerce every task's plan-shape to run-scope or trial-scope respectively (single-stack packs only — a multi-stack pack refuses coercion loudly). Both still resolve to `SharedStackRuntimeBackend`; the composer sees the coerced scopes when it walks each task's manifest. Setting the field emits a `DeprecationWarning`.
- **Any other registered name** (only `in_memory` in-tree today) is a legit backend swap and routes through the entry-point loader unchanged — the coercion knob does not apply.
- **CLI override**: `tolokaforge run --runtime <name>` overrides the config for a single invocation with the same semantics.

Legacy `orchestrator.runtime: docker` is accepted as a deprecated alias for `shared` with a `DeprecationWarning` at config load; it is coerced to `shared` before the registry lookup, since the registry has no `docker` name.

## Composition-plan seams

The compose-mode runtime is factored into three detachable adapter Protocols the composer stitches together per [ADR-0044 § 2](adr/0044-composition-plan-runtime.md). Each Protocol has one shipped implementation; new substrates (K8s, remote sandboxes) slot into the same seams by implementing the Protocol.

- **`ComposeMaterialiser`** (`tolokaforge/core/composition_runtime.py`) — brings one `StackDecl` up as a live compose project and tears it down. `materialise(decl, ctx)` runs the copy-context / network-policy / credential-inject / docker-socket-mount / `.start()` sequence and returns an opaque `StackHandle`; `resolve_endpoint(handle, service, port)` returns `(host, host_port)` or `None`; `teardown(handle)` reverses the sequence idempotently. Shipped impl: `DockerComposeMaterialiser` (`tolokaforge/core/docker_compose_materialiser.py`).
- **`ServiceLifecycleDispatcher`** — cycles one service between trials for a given `ServiceIsolation` label. One dispatcher per closed label — `SharedDispatcher` (no-op), `ResetDispatcher` (delegates to `RECIPE_REGISTRY.dispatch`), `EphemeralDispatcher` (targeted `docker compose rm -f -v <svc>` + `docker compose up -d --wait <svc>`). The composer resolves by `service_spec.isolation` at cycle time via `DISPATCHER_REGISTRY` in `tolokaforge/core/service_lifecycle_dispatchers.py`.
- **`SubstrateComposer`** — the sequencer. `materialise_run(plan, ctx)` walks run-scope stacks and enforces INV-12 (exactly one stack across the plan sets `runner_service`); `provision_trial(plan, spec, run_sub)` walks task-scope and trial-scope stacks and applies reset recipes on newly-materialised stacks; `cycle_between_trials(run_sub, spec)` dispatches every service through the lifecycle registry; `teardown_trial` / `teardown_run` walk the handles in reverse scope order. Shipped impl: `DefaultSubstrateComposer` (`tolokaforge/core/default_substrate_composer.py`).

`SharedStackRuntimeBackend`'s compose-mode path walks a composition plan via the injected `SubstrateComposer`: `connect()` calls `materialise_run` for run-scope stacks, `provision(spec)` calls `provision_trial` for task-scope and trial-scope stacks, per-trial RPCs route through `runner_client_for`, and `close()` hands the substrate to `teardown_run`. The composer/materialiser/dispatcher triple is the only path — the backend carries no inline materialisation code. Byte-parity between the shipped triple and the frozen single-stack-shape baseline (the observable output today's built-in flows produced) is locked at `tests/canonical/test_composition_baseline_parity.py`; the baseline fixture under `tests/canonical/fixtures/composition_parity_baseline/` is the eternal reference, and CI never regenerates it.

## Concrete backends

**`SharedStackRuntimeBackend`** — composer-driven. In built-in-stack mode
(`env_manifest is None`), `connect()` wires a `GrpcRunnerClient` to the
`runner_address` the orchestrator's built-in `EngineStack` already
brought up; per-trial `provision` / `teardown` are no-ops on the
run-wide stack. In env_manifest mode, the backend delegates every
substrate operation to the injected `SubstrateComposer`: `connect()`
materialises run-scope stacks, `provision(spec)` materialises the
trial's task-scope and trial-scope stacks via
`SubstrateComposer.provision_trial`, per-trial RPCs route through
`SubstrateComposer.runner_client_for` (with a deferred-connect gate
that connects a trial-owned runner client on its first RPC call), and
`close()` hands the substrate to `SubstrateComposer.teardown_run`.
Every trial in the run shares the run-scope substrate; cross-trial
isolation lives in whichever service labels declare it via
`ServiceLifecycleDispatcher`.

**`PerTrialRuntimeBackend`** — thin preset over `SharedStackRuntimeBackend`
configured for trial-scope-only composition plans. Its constructor
kwargs (`seeds`, `log_capture`, `mount_docker_socket`, `expose_substrate`,
`readiness_probe_loader`, `connect_timeout`, `connect_retry_interval`)
flow onto an internal `SharedStackRuntimeBackend` whose `_per_trial_mode`
flag routes `provision(spec)` through
`SubstrateComposer.provision_trial` with an empty run substrate —
each call materialises the trial's own compose stack via
`DockerComposeMaterialiser`, brings up an isolated network + host-side
port, and returns a `ComposedEnvHandle` whose per-trial stack handles
carry the compose project, temp dir, and log routers. Concurrent trials
each get independent containers, networks, and volumes. Every
`RuntimeBackend` method is a straight delegation onto the internal
backend — the class body is a dataclass, not a re-implementation.

**`InMemoryRuntimeBackend`** — test-only. Records every method call on a
`RuntimeBackendCallLog`; no Docker daemon required. Used by canonical
contract tests.

## Dispatch adapters

Where a *whole trial* runs is a separate axis from how its sandbox is built
([ADR-0064](adr/0064-dispatch-adapter-seam.md)). A `DispatchAdapter` takes one
trial's `TrialNodeInputs` and returns its graded `TrialResult`. Adapters register
under the `tolokaforge.dispatch_adapters` entry-point group and report failures
with three transport-neutral errors (`tolokaforge/core/dispatch/errors.py`):
`DispatchRefused` (a deterministic refusal the orchestrator does not retry),
`DispatchProvisionError` (a deterministic placement/start fault — bad compose,
missing image, bad manifest — also not retried), and `DispatchTransient` (an
infrastructure fault, including "no capacity now", that the orchestrator retries).

On a dispatch run the orchestrator's trial-level retries
(`orchestrator.max_attempt_retries` / `compute.max_attempt_retries`, default 0)
are what re-run a trial after a `DispatchTransient` fault — they *are* the
transient-retry path, not a second layer stacked on the adapter. A backend that
performs its own trial-level retries should set `max_attempt_retries` to 0 so a
failed trial is not executed twice.

The `orchestrator.dispatch` block names the adapter and its options. When it is
set, the orchestrator builds the adapter, runs the trial loop through
`RemoteTrialExecutor`, and starts no local substrate backend — the node owns the
substrate. When it is absent, the run takes the single-box substrate path above,
unchanged.

```yaml
orchestrator:
  auto_start_services: false
  dispatch:
    adapter: local
    config:
      mode: subprocess
      workers: 2
```

**`local`** — runs each whole trial on the machine the orchestrator runs on. It
is the native dispatch path and the single-box test bed for distributed
dispatch: it needs no external dispatch service. `config.mode` picks between two
modes, and `config.workers` (default 1) is the trial concurrency in both.

- `thread` (the default) runs each trial in-process on a thread pool of
  `config.workers` threads, calling the same whole-trial entry a node runs. It
  spawns no process and opens no socket.
- `subprocess` spawns `config.workers` local `tolokaforge trial-node` worker
  processes, each on its own loopback port, and dispatches to them exactly as
  `grpc_node` dispatches to configured nodes. `config.lease_timeout_s`
  (default 300) bounds how long a trial waits for a free worker, and
  `config.grpc_max_message_mb` (defaulted from `compute.grpc_max_message_mb`) is
  set on each worker and its client so both ends share one bound. The adapter
  spawns the workers when it connects and tears them down when it closes; each
  worker's trial artifacts are written under an adapter-owned temporary directory
  that is discarded on close.

Both modes run the same trial unit as a real node, so a run reads the same
whichever it picks. `thread` mode shares the process's secret manager across its
trials, as the single-box worker pool already does; `subprocess` mode gives each
worker its own process, matching a node.

**`grpc_node`** — hands each whole trial to a trial node leased from an in-process
node registry ([ADR-0063](adr/0063-whole-trial-node-service-and-dispatch-seam.md),
[`TRIAL_NODE_SERVICE.md`](TRIAL_NODE_SERVICE.md)). `config.nodes` seeds an
`InMemoryNodeRegistry` with the `host:port` addresses of nodes started with
`tolokaforge trial-node`. `config.lease_timeout_s` (default 300) bounds how long a
trial waits for a free node, and `config.grpc_max_message_mb` (defaulted from
`compute.grpc_max_message_mb`) bounds each node channel.

For each trial, `run_trial_node` leases one node, connects within the run's
connect budget (which also checks protocol and message-size skew), ships the
serialized `TrialNodeInputs` over the `RunTrial` RPC, and releases the lease
whatever the outcome — translating every node failure into the neutral dispatch
vocabulary. The node runs the conductor, the agent loop, the grader and the
trial's substrate itself. The control plane builds no grader or conductor; it
writes a reduced bundle (`trajectory.yaml`, `tool_log.yaml`, `metrics.yaml`,
`grade.yaml`) from the returned trajectory. Each node serves one trial at a time,
so the node count bounds trial concurrency.

Run shapes a dispatch run refuses at run start rather than degrading. Every
dispatch adapter — the `local` thread/subprocess path and `grpc_node` alike —
hands each whole trial to a node that rebuilds its run config from the trial
inputs, so the settings and adapter refusals below apply to **every** dispatch
adapter. Only the manifest-hosting refusal (first bullet) is `grpc_node`-specific:
it alone ships the task pack to a remote node.

- (`grpc_node` only) A task `environment_manifest` the node cannot host, named by task: more than one stack, a service with `isolation: reset` (reset-isolation seeds are not yet shipped to the node), or a compose file outside the task's own directory (project-level or shared compose does not ship with the pack). Run those under `shared` or `per_trial`. A single-stack, non-reset manifest whose compose file is in the task directory is accepted: the node rebases the compose path onto its task-pack mount and materialises the stack once for its trial (see [TRIAL_NODE_SERVICE.md](TRIAL_NODE_SERVICE.md)).
- An adapter that is not node-runnable (it does not implement `register_preloaded_task`), or coding-harness mode (`models.agent.harness`): a dispatch node runs the native loop without harness mode. A non-native adapter is accepted as long as it is node-runnable.
- `grader_rpc` and `queue` graders (they need a static runner address); `runner_rpc` only.
- `grader.snapshot.enabled`: the node grades in-process and produces no control-plane grade bundle.
- `auto_start_services: true`: no local stack is started; set it to `false`.
- `engine.presets_file`: the model-presets overlay is installed process-globally on the control plane and is not carried to a node, so a node would run without it; set it on the node instead, or run under the `shared` or `per_trial` substrate.
- Run settings the node does not carry, named in one error: `max_requests_per_second` (a run-level throttle is global across trials; a node runs one trial and cannot enforce a shared limit), the `orchestrator.typesense` search plane (a control-plane-local container bridged onto the runner's Docker network; a dispatch node has no such bridge), a custom `conductor_factory`, a custom `agent_client_factory` (set `models.agent.fallbacks` instead; the node carries it), and a fallback chain together with an enabled `orchestrator.rate_limit_probe`.
- Carried to the node, so accepted at any value: `orchestrator.timeouts`, `max_turns`, `max_trial_tokens`, `stuck_heuristics`, `agent_loop` (the loop must be registered on the node), `compute.log_tail` / `compute.capture_logs_on_success`, and the agent's `fallbacks` chain.
- Worker mode (`run_worker`): each process would build its own node registry.

A configured `observability.tracing` exporter does not refuse: it logs a warning, because the node emits no live traces and the exporter sees only the reduced bundle.

`orchestrator.runtime: remote` (and `--runtime remote`) is a one-release deprecated alias for `dispatch.adapter: grpc_node` with `config.nodes` taken from `orchestrator.remote.nodes`; it emits a `DeprecationWarning`. Migrate to the `dispatch` block.

## Network posture

Egress policy is a function of **composition** (built-in vs task-declared
stack), not of lifecycle:

- **Built-in stack (Case A — no `environment_manifest`).** `EngineStack` brings
  up the engine's built-in services (runner + db-service ± mock-web ±
  rag-service) on `runner-net`, a bridge network that is **not** `internal`.
  This is `full_internet` **by construction**: the runner needs LLM-provider
  egress for in-container LLM-as-judge grading, and every service on the stack
  is first-party/trusted, so there is nothing untrusted to isolate. A Case A run
  has no `network_policy` surface — that field lives on `EnvironmentManifest`,
  which a Case A run does not have. Locked by
  `tests/unit/test_network_internal.py`.
- **Task-declared stack (Case B / Case C — `environment_manifest` set).** The
  task's compose stack is the untrusted surface, so it carries the enforceable
  posture: `EnvironmentManifest.network_policy` (default `no_internet`) is
  applied by `enforce_network_policy` during materialisation. Under
  `no_internet`, task services join an injected `internal: true` network while
  the runner keeps a non-internal edge network for control-plane and grading
  egress. A per-service opt-out, `services.<name>.network_access: restricted`,
  excludes the named service from the injected shared internal network (and,
  under `limited_internet`, from the proxy-env injection) so it sees only the
  networks its compose entry declares.

See [ADR-0018](adr/0018-multi-container-under-shared-runtime.md) § "Network
policy enforcement" for the enforcement table and [SECURITY.md](SECURITY.md)
for the threat model.

## A trial's lifecycle on `PerTrialRuntimeBackend`

The following sequence covers one trial end-to-end. `PerTrialRuntimeBackend`
delegates every method to an internal `SharedStackRuntimeBackend` in
per-trial mode; the composer stitches
`DockerComposeMaterialiser`, a runner-client factory, and the
readiness-probe loader together. Each arrow is a real method call on the
class instances named at the column headers.

```mermaid
sequenceDiagram
    autonumber
    participant Orch as Orchestrator
    participant Cond as Conductor
    participant LRB as PerTrialRuntimeBackend
    participant Comp as SubstrateComposer
    participant Mat as DockerComposeMaterialiser
    participant GRC as GrpcRunnerClient<br/>(this trial's)
    participant Docker as Docker daemon

    Note over Orch,LRB: Run start (once)
    Orch->>LRB: connect()
    Note right of LRB: no-op — no run-scope stacks<br/>to materialise

    Note over Cond,LRB: Per trial (each call ↓)
    Cond->>LRB: provision(spec)
    LRB->>Comp: provision_trial(plan, spec, run_sub=empty)
    Comp->>Mat: materialise(trial-scope decl, ctx)
    Mat->>Mat: make per-trial temp dir<br/>+ copy compose context<br/>+ transforms
    Mat->>Docker: docker compose up -d --wait
    Docker-->>Mat: containers up + healthchecks pass
    Mat-->>Comp: _DockerComposeStackHandle
    Comp->>Comp: apply reset recipes on newly-materialised stacks
    Comp->>Mat: resolve_endpoint(runner_service, 50051)
    Comp->>Comp: run readiness gate<br/>(grpc on runner + per-service probes)
    Comp->>GRC: runner_client_factory(host:port, events)
    Note right of GRC: constructed — NOT connected
    Comp-->>LRB: ComposedEnvHandle<br/>(trial_stack_handles, trial_runner_client)
    LRB-->>Cond: ComposedEnvHandle

    Cond->>LRB: endpoints(handle)
    LRB->>Comp: endpoints_for(run_sub, env_handle)
    Comp-->>LRB: env_handle.trial_endpoints
    LRB-->>Cond: EnvEndpoints (pure read)

    Note over Cond,GRC: First RPC — connect happens now
    Cond->>LRB: register_trial(trial_id, ...)
    LRB->>Comp: runner_client_for(run_sub, env_handle)
    Comp-->>LRB: env_handle.trial_runner_client
    LRB->>GRC: .connect(timeout=30)
    GRC->>Docker: gRPC health check loop
    Docker-->>GRC: healthy
    LRB->>LRB: add trial_id to _connected_trials
    LRB->>GRC: .register_trial(...)
    GRC->>Docker: RegisterTrial RPC
    GRC-->>LRB: result
    LRB-->>Cond: result

    Note over Cond,GRC: Subsequent RPCs — client already connected
    Cond->>LRB: execute_tool(trial_id, ...)
    LRB->>GRC: .execute_tool(...)
    Cond->>LRB: get_state(trial_id, ...)
    LRB->>GRC: .get_state(...)
    Cond->>LRB: grade_trial(trial_id, ...)
    LRB->>GRC: .grade_trial(...)

    Note over Cond,Docker: Teardown (finally block)
    Cond->>LRB: teardown(handle)
    LRB->>Comp: teardown_trial(env_handle)
    Comp->>GRC: .close()
    Comp->>Mat: teardown(stack_handle)
    Mat->>Docker: docker compose down -v (waited on for at most COMPOSE_DOWN_TIMEOUT_S)
    Mat->>Mat: shutil.rmtree(temp_dir)<br/>(a down still running keeps it until it ends)
    LRB->>LRB: pop env_handle from cache,<br/>discard trial_id from connected set

    Note over Orch,LRB: Run end
    Orch->>LRB: close()
    Note right of LRB: closes any leftover<br/>trial handles + clients
```

Every step above is a single method call in
`tolokaforge/core/per_trial_runtime.py` (delegating),
`tolokaforge/core/shared_stack_runtime.py`,
`tolokaforge/core/default_substrate_composer.py`, or
`tolokaforge/core/docker_compose_materialiser.py`.

## Trials whose task brings its own agent

The `execute_tool` step above normally repeats once per tool call the LLM turn
loop decides to make. Some tasks instead ship a **coding-harness CLI** — an
agent that runs inside the trial's container and does its own planning,
editing, and tool use. Driving the engine's turn loop over one of those stacks
a second agent on the first: two planners, two token bills, and a trajectory
that describes neither.

`InProcessConductor._run_agent_loop` takes a different branch for such a task.
The signal is one metadata key:

```python
harness_command = spec.task.metadata.get("agent_harness_command")
if harness_command:
    return self._run_harness_trial(spec, task_config, setup, harness_command)
```

`_run_harness_trial` calls `TrialRunner.run_harness`, which makes exactly one
`execute_tool` call carrying that command, records it, and finalises the
trajectory — no `ToolCallingLoop`, no LLM generation, no user turn. The
trajectory holds the task instruction as the user message and the CLI's output
as the agent's single reply; `tool_log` carries the invocation so a post-mortem
can read back what ran.

A harness whose CLI routes through a request middleware adds one *unrecorded*
execution after that call — the engine reading the proxy's token-usage records
out of the container before anything tears it down (see
[`docs/OUTPUT_FORMAT.md`](OUTPUT_FORMAT.md) § `harness_usage_source`). It is
engine instrumentation, not agent action: it reaches neither `tool_log` nor
`metrics.tool_calls`, and every way it can fail leaves the trial as it was.

Two properties make this a narrow branch rather than a second execution model:

- **The engine names no CLI.** The command string arrives fully formed on
  `TaskDescription.metadata`, built by whichever adapter owns the task format.
  Adding a harness is an adapter change, never an engine change.
- **Grading is untouched.** `_grade` reads the trajectory and the trial's env
  state, not how they were produced, so the same graders score harness and
  turn-loop trials alike. For terminal-bench that is `test_execution` — the
  reference test suite run in the container.

The deadline is the target tool's own `timeout_s`, which the runner applies to
*both* governing timers — the RPC (`asyncio.wait_for` in the runner service)
and the `subprocess.run` behind the compose-exec wrapper. They must agree:
abandoning the RPC does not stop the subprocess thread, so a shorter run-level
budget would record the trial as `TIMEOUT` and then grade a container the CLI
is still writing to. Rather than take the shorter of the two,
`_run_harness_trial` **refuses** when the effective episode budget
(`min(task trial_seconds, orchestrator.timeouts.episode_s)`) is below the
harness budget, naming both knobs.

The task's sole agent tool is the one the command runs through; a task
registering more than one is refused, since one exec is the whole trial.

The terminal-bench adapter is the first producer of this metadata — see
[`external_adapters/tolokaforge-adapter-terminal-bench/README.md`](../external_adapters/tolokaforge-adapter-terminal-bench/README.md)
§ "Harness mode" for the image layering and credential wire that make the CLI
runnable inside the container.

## Deep-dive — `provision()`

`PerTrialRuntimeBackend.provision(spec)` delegates to the internal
`SharedStackRuntimeBackend`, which reads `spec.task.environment_manifest.stacks`
and hands the composition plan to `SubstrateComposer.provision_trial`.
The composer runs these steps in order; failure at any step raises
`ProvisionError` and cleans up whatever ran successfully before the raise.

1. **Guard on manifest presence.** `spec.task.environment_manifest is None` → the composer raises `ProvisionError(stage="provision")`. Tasks without a manifest belong on built-in-stack `SharedStackRuntimeBackend`, not this preset.
2. **Reject reserved-prefix `stack_inputs`.** Any key in `manifest.stack_inputs` that starts with `TOLOKAFORGE_` raises `ProvisionError(stage="provision")` naming the offending key. The check runs **before** the materialisation `try` block so the reason reads as a manifest error, not `docker compose up failed`.
3. **Walk the composition plan.** For each task-scope stack (not already materialised for this task) and each trial-scope stack, hand the `StackDecl` to `DockerComposeMaterialiser.materialise` with the trial's `MaterialiseContext` — the same context carries the network policy, credential-injection instructions, docker-socket-mount flag, substrate-exposure flag, log-capture destination, events sink, and component-id prefix (`trial/<trial_id>`).
4. **Materialiser: make a per-trial temp directory.** Path like `/tmp/tolokaforge-<sanitised-scope-key>-<random>/`. The basename is what Docker Compose reads for its auto-generated project name — encoding the trial id here is what gives each concurrent trial its own project.
5. **Materialiser: copy the compose context.** Everything in the compose file's parent directory (compose YAML, adjacent bind-mount source files, initial-state fixtures, and any task-authored `.env`) copies into the temp dir. Bind mounts declared as relative paths resolve inside the copied context; safety validators (ADR-0009) already reject `..` and absolute paths, so the copy is closed and complete.
6. **Materialiser: write the per-trial compose `.env`.** `<temp_dir>/.env` is (re)written with any task-authored `.env` content first, then `manifest.stack_inputs`, then the engine-reserved block (currently `TOLOKAFORGE_TRIAL_SLUG=<sanitised trial id>`). Docker Compose reads this file automatically, so `${VAR}` slots in the compose file resolve to the manifest's values. Later entries win, so the reserved block overrides any earlier collision.
7. **Materialiser: transform + start.** Apply the network-policy transform, inject runner credentials (only when the stack declares a `runner_service`), mount the docker socket into the runner if requested, set `RUNNER_EXPOSE_SUBSTRATE=true` on the runner if `expose_substrate` is set, set `TOLOKAFORGE_GRPC_MAX_MESSAGE_MB` and `TOLOKAFORGE_STATE_READ_TIMEOUT_S` on the runner from `compute.grpc_max_message_mb` and `compute.state_read_timeout_s` unless the compose file declares them, then call `compose.start()` — `docker compose up -d --wait`, which blocks until every service's compose `healthcheck:` reports healthy. On failure, the materialiser captures per-service compose logs and raises `ProvisionError`; the composer tears down any sibling stacks already materialised in this trial before re-raising.
8. **Composer: apply reset recipes.** For every newly-materialised stack, `SubstrateComposer` walks the manifest's `services.<name>.isolation == "reset"` entries and dispatches each via `DISPATCHER_REGISTRY["reset"]`. A recipe failure raises `ProvisionError(stage="reset_recipe")`; the composer tears down every newly-materialised stack before re-raising.
9. **Composer: resolve the runner endpoint.** For the plan's runner-owning stack (the trial-scope stack whose decl carries `runner_service`), host + port come from `materialiser.resolve_endpoint(handle, runner_service, manifest.runner_port)`; runner-missing raises `ProvisionError`.
10. **Composer: run the host-side readiness gate.** Probe the runner endpoint for gRPC channel-readiness, plus every service that declares a `readiness:` spec by that spec's kind on its first published port. A not-ready endpoint raises `ProvisionError(stage="provision")` — see [Readiness gate](#readiness-gate).
11. **Composer: construct the runner client.** `runner_client_factory(f"{host}:{port}", run_sub.events)` returns a fresh `GrpcRunnerClient`. **The client is not connected here** — `connect()` is deferred to first RPC use (see [Lazy runner-client connect](#lazy-runner-client-connect)).
12. **Return a `ComposedEnvHandle`.** The composer packs the trial-scope stack handles (each carrying its compose object, temp dir, log routers, and service-name snapshot), the resolved endpoints, and the trial-owned runner client into a `ComposedEnvHandle`. The delegate caches it under `spec.trial_id` in `_env_handles`. Callers treat the handle as an opaque token.

### Readiness gate

`docker compose up --wait` (step 5) blocks only until each service's *in-container* `healthcheck:` reports healthy — and a container's healthcheck typically probes its own loopback. A service can therefore be Docker-`Healthy` yet unreachable from the orchestrator process on its published host port: it bound `127.0.0.1` only, or bound an IPv6 address the IPv4 published-port DNAT never reaches. The compose `--wait` gate cannot see that gap.

The host-side readiness gate (step 7) closes it. Before the handle is returned, the backend probes each gated endpoint *from the orchestrator process* within the `connect_timeout` budget:

- **The runner substrate is always probed with the `grpc` kind** on its resolved host port — its default client-invocability contract (see [RUNNER.md](RUNNER.md)).
- **Each service that declares a `readiness:` spec** is additionally probed by that spec's `kind` (`grpc` / `http` / `tcp`) on its first published host port. A declared-readiness service that exposes no resolvable published port fails the gate — the contract cannot be honoured. (Under `no_internet` only the runner joins the egress-capable edge network and gets a host-published port; non-runner services are internal-only, so declaring readiness on them requires `full_internet` or `limited_internet`.)

A not-ready probe raises `ProvisionError(stage="provision")` carrying a `DiagnosticPayload` — the probed `service`/`kind`/`endpoint`, the `ReadinessResult`, and a best-effort docker-side view of where the service *actually* listens (published-port map, container listen addresses from `/proc/net/tcp[6]`, per-network IPs). That converts a downstream 30 s client-connect hang into a fast provisioning failure that names the mechanism. The probe seam is swappable per kind — see [Plug-in extension points](#plug-in-extension-points).

### Slow-dependency start order

Step 5's `--wait` is the whole start-order contract: it blocks until every service's compose `healthcheck:` reports healthy, and each service's `depends_on: {condition: service_healthy}` gates the start sequence. So `PerTrialRuntimeBackend` blocks on the full dependency chain before the trial's first RPC — a service never starts against a dependency that is not yet accepting connections.

The `examples/native/multi_service_slow_start` pack stress-covers this against a deliberately slow dependency. Its `app-db` runs a trailing `SELECT pg_sleep(25)` in a `docker-entrypoint-initdb.d` init script (which postgres executes on a socket-only temp server, so TCP :5432 is genuinely refused for the window) and a TCP-probing healthcheck (`pg_isready -h`) with `start_period` sized above the sleep. `app-service` (PostgREST) declares `depends_on: {app-db: {condition: service_healthy}}`, so `--wait` holds it — and the trial's first tool call — until postgres is TCP-reachable. A passing grade proves the chain held: had it not, PostgREST would start against a refused connection and the first runner → app-service → postgres call would fail. `tests/integration/test_startup_order_stress.py` asserts the provision takes ≥20 s and the grade passes.

## Endpoint resolution

`endpoints(handle)` is a **pure read** — it returns `handle.endpoints`, resolved once at provision time. This is a deliberate departure from an earlier design where `endpoints()` re-queried the compose stack every call: a method named `endpoints` mutating state on missing-service was surprising.

Where each URL comes from:

| Field | Service (manifest override) | Port (manifest override) | Required? |
|---|---|---|---|
| `runner_url` | `runner_service` (default `"default"`) | `50051` (`runner_port`) | Yes — missing raises `ProvisionError` |
| `db_url` | `db-service` (`db_service`) | `8000` (`db_port`) | Best-effort — absent leaves `db_url = None` |
| `rag_url` | `rag` or `rag-service` (`rag_service`) | first published port (`rag_port`) | Best-effort |

Each source and port is a **convention default the task author overrides from the manifest's `stack:` block** — `runner_port`, `db_service`, `db_port`, `rag_service`, `rag_port`. A task whose runner listens on a non-standard port, or whose state backend is a differently-named service, points the engine at it without touching this backend. An explicitly-set `db_service` or `rag_service` naming a service absent from the compose file raises `ValidationError` at manifest load. See [`MULTI_CONTAINER_GUIDE.md`](MULTI_CONTAINER_GUIDE.md#endpoint-overrides) for the authoring surface and [ADR-0009](adr/0009-environment-manifest.md) for the design.

`db_url` is best-effort because the runner-side `DBServiceClient` binds to `DB_SERVICE_URL` from its own container env (task compose files set it on the `runner` service), and the `db_query` / `db_update` builtins reach db-service through that client. A task compose file that omits `db-service` still provisions; the `db_url` field on the wire is populated only for callers that need to reach the state backend from outside the runner container.

All three are resolved via `compose.get_service_host_and_port(name, port)`, which returns the host-assigned port that maps to a service's container port. Two concurrent trials of the same task get **different** host-assigned ports for the same container port — that is what makes concurrent stacks not clash.

## Per-trial isolation

Testcontainers' `DockerCompose` does not accept a `project_name` parameter. Docker Compose derives the project name from the context directory basename by default. `PerTrialRuntimeBackend` leverages that: each trial's compose file is copied into a temp directory whose name embeds the trial id, so each trial's `DockerCompose` instance sees a unique project name.

```mermaid
graph TB
    subgraph Trial1["Trial task-1:0"]
        TD1["temp dir<br/>tolokaforge-task-1_0-abc123"]
        DC1["DockerCompose<br/>project=tolokaforge-task-1_0-abc123"]
        C1a["container:<br/>db"]
        C1b["container:<br/>runner"]
        N1["network:<br/>_default"]
        V1["volumes"]
        TD1 --> DC1
        DC1 --> C1a
        DC1 --> C1b
        DC1 --> N1
        DC1 --> V1
    end
    subgraph Trial2["Trial task-1:1"]
        TD2["temp dir<br/>tolokaforge-task-1_1-def456"]
        DC2["DockerCompose<br/>project=tolokaforge-task-1_1-def456"]
        C2a["container:<br/>db"]
        C2b["container:<br/>runner"]
        N2["network:<br/>_default"]
        V2["volumes"]
        TD2 --> DC2
        DC2 --> C2a
        DC2 --> C2b
        DC2 --> N2
        DC2 --> V2
    end
    subgraph Docker["Docker daemon"]
    end
    Trial1 -.-> Docker
    Trial2 -.-> Docker
```

Same compose file → two independent projects → independent networks (no cross-trial reachability), independent volumes (no cross-trial state), independent host ports (no port collision).

## Lazy runner-client connect

`GrpcRunnerClient.connect()` runs a gRPC health-check retry loop (up to 30s
by default). For a run-wide backend like `SharedStackRuntimeBackend`, that cost is
amortised — one connect at run start covers every trial. For a per-trial
backend, connecting eagerly at `provision()` time would add the connect cost
to every trial's provisioning latency, even for trials that never actually
call an RPC (e.g., a trial that fails inside the provision path but not
inside the runner).

The industry pattern is lazy: gRPC channels connect on first RPC call; boto3,
`kubernetes-client`, and the Docker SDK all construct lazily; Testcontainers
itself separates "container up" (via `--wait`) from "application-level
connect" (caller's problem).

`PerTrialRuntimeBackend` follows suit:

- `provision()` returns a `ComposedEnvHandle` whose `trial_runner_client` was constructed by the composer's `runner_client_factory` but not connected.
- The delegate's `_connected_trials: set[str]` tracks which trials' clients have already been through their connect health check.
- The delegate's `_runner_client_for(trial_id)` — invoked by every per-trial RPC method — asks the composer for the client and, if the trial isn't already in `_connected_trials`, calls `.connect()` once and adds it. Subsequent calls to the same trial's RPCs skip the connect.
- `teardown(handle)` hands the handle to `SubstrateComposer.teardown_trial`, which closes the trial-owned runner client and tears the trial-scope stacks down. `close()` walks any leftover cached env handles the same way.

The deferred client connect is distinct from the [readiness gate](#readiness-gate): the gate opens a throwaway probe channel to prove the runner's host port is reachable and closes it immediately, adding milliseconds — it does not stand in for, or warm, the per-trial client. So `provision()` adds two bounded costs beyond the compose CLI: the compose `--wait` gate (blocks until every container reports healthy) and the readiness probe (fast reachability check). The first RPC call still pays the client connect cost; subsequent calls hit a warm client.

## Reporting component status

Runtime backends can — and, for user-facing runs, should — report the status of every independently-monitored runtime entity they own (docker services, gRPC clients, containers, future k8s pods) through the [Components monitoring seam](adr/0021-component-monitoring-seam.md). This is what makes the panel's status board work; without it, infrastructure health becomes free-form log lines that scroll into the general stream.

Every reporter follows the same three-step contract:

```python
from tolokaforge.core.run_display_events import (
    ComponentSnapshot,
    RunDisplayEvents,
    build_component_id,
)

class MyBackend:
    def __init__(self, *, events: RunDisplayEvents | None = None) -> None:
        self._events = events if events is not None else _NULL_EVENTS

    def start_service(self, name: str) -> None:
        cid = build_component_id("engine", "docker.service", name)
        # 1. Register at first-sight.
        self._events.component_registered(snapshot=ComponentSnapshot(
            id=cid, kind="docker.service", phase="starting",
            detail="waiting for health probe", owner="engine",
        ))
        try:
            self._probe_health()
            # 2. Terminal status.
            self._events.component_status_changed(snapshot=ComponentSnapshot(
                id=cid, kind="docker.service", phase="healthy",
                detail="port 50051 reachable", owner="engine",
            ))
        except HealthProbeFailed as exc:
            # 3. Unhealthy → auto-expand log tail.
            self._events.component_status_changed(snapshot=ComponentSnapshot(
                id=cid, kind="docker.service", phase="unhealthy",
                detail=str(exc), owner="engine",
            ))
            self._events.component_log_appended(
                component_id=cid, level="ERROR",
                message=f"health probe failed: {exc}", ts=time.time(),
            )
            raise
```

Guidelines:

- **One row per `id`.** Reuse the same id string on every update — the panel keys on it and updates the row in place. Per-attempt polling loops fire `component_status_changed` with a fresh `detail` string; no log line scrolls.
- **Tag existing `logger.*` calls with `extra={"component_id": ...}`.** This is the generic escape hatch — any subsystem that already emits log records (including WARNING / ERROR ones) can opt into the component-tail visualisation by adding the tag. `_LogSink` inspects `record.component_id` and routes tagged records to the component's tail buffer instead of the general ring + `print_above` channel. The log record keeps its real level (external log processors, `-v` inspection, post-mortem artefacts all see it correctly); only the panel-side visualisation is switched.
- **Docker containers stream their stdout/stderr into the component tail automatically via `LogRouter`** — see `tolokaforge/docker/logging.py`. Reporters that own docker containers attach one router per container and set `component_id` to the same id the status snapshot uses — `engine/docker.service/<name>` for engine services, `trial/<trial_id>/container/<service>` for per-trial containers. The router emits each stdout/stderr line through Python `logging` tagged with that `component_id`, and `_LogSink` routes it into the tail like any other tagged record. `Container.start(log_router=…)` and `Container.attach_log_router(...)` are the wiring surfaces; `EngineStack` and `DockerComposeMaterialiser` are the reference callers (`DockerComposeMaterialiser` uses the `MaterialiseContext.component_id_prefix` — `engine` for run-scope stacks, `trial/<trial_id>` for trial-scope stacks — to key each container's router).
- **Use `component_log_appended` for records not already on the `logging` bus.** Direct-Python events (probe outcomes, correlation ids from a third-party SDK) that never went through `logger.*` can be pushed straight into the tail via the event method.
- **Namespace by ownership.** `engine/…` for run-level infrastructure; `trial/<trial_id>/…` for per-trial substrate; `worker/<n>/…` for future worker-thread components. Any transport-native namespace (e.g. `k8s/<pod-name>`) is up to the reporter.
- **`events=None` is legal.** Backends constructed outside the orchestrator (tests, scripts) fall through to `_NULL_EVENTS` and behave as pre-M11.2 — no events, no reporting overhead.

The reference wiring lives in `tolokaforge/core/shared_stack_runtime.py`. `GrpcRunnerClient.connect()` reports the retry loop as one `engine/grpc.client/runner` row that transitions `starting → healthy` (or `starting → unhealthy` on timeout). Every `logger.*` call in the retry loop and `health_check()` carries `extra={"component_id": "engine/grpc.client/runner"}`, so `_LogSink` compacts the per-attempt ERROR / INFO records into the tail beneath that row instead of scrolling them above the panel. Legacy callers that only fire `phase_changed(services=[…])` populate the widget via the adapter shim in `tolokaforge/dx/live_panel.py:_service_to_component`.

## Teardown + cleanup

`teardown(handle)` is idempotent, per ADR-0010. It hands the
`ComposedEnvHandle` to `SubstrateComposer.teardown_trial`, which:

1. Closes the trial-owned runner client (best-effort; logs on failure).
2. Walks each trial-scope stack handle and calls `DockerComposeMaterialiser.teardown` — stops the log routers first, then runs `shutdown_compose(handle.compose, context_dir=handle.temp_dir)` (`docker compose down -v` under the hood, in a daemon thread) to remove containers, network, and anonymous volumes, and waits for it at most `COMPOSE_DOWN_TIMEOUT_S` (300 s, `tolokaforge/core/compose_materialisation.py`). A `down` that ends in time is followed by `shutil.rmtree(handle.temp_dir, ignore_errors=True)` on the per-trial context directory. A `down` still running when the wait ends is logged as an error and the teardown goes on without it: the stack's containers may still exist, and the context directory, which is the `down`'s working directory and holds its compose file, stays until that `down` ends, when its thread removes it. `DockerCompose.stop` has no deadline of its own, so without the wait a `down` against a dockerd that stopped answering holds the teardown, and the run, for as long as it hangs.

The delegate then pops the env handle from its cache and discards the
trial id from `_connected_trials`. A second `teardown(handle)` call
raises `TypeError` if the handle is not a `ComposedEnvHandle` — the
composer path rejects foreign handle families explicitly so a caller
mis-routing surfaces rather than being silently ignored.

`close()` (run-level) walks every cached env handle and hands each to
`teardown_trial`, then clears `_env_handles` and `_connected_trials`.
Rarely necessary in practice because the conductor calls
`teardown(handle)` in a `finally`; `close()` catches trials that leaked
past that (e.g., a caller that forgot to teardown).

## Isolation enforcement

Isolation is declared **per service** on the resolved `EnvironmentManifest` via `services.<name>.isolation`. Three values (per ADR-0018 amendment):

- **`shared`** — the service is long-lived across trials; all trials in the run see the same container instance.
- **`reset`** — a fresh container per trial, plus the recipe named by `reset.seed` runs at each provision to reapply the seed state.
- **`ephemeral`** — a fresh container per trial, no seed applied. This is the default for any service declared in the compose file without an explicit `isolation` entry.

Backend construction is **composer-driven**: the orchestrator always constructs `SharedStackRuntimeBackend`, and the composer walks each task's resolved plan to sequence per-scope substrate. Every service's `isolation` label is honoured at its stack's `stack_scope` — the composer materialises the stack's compose project at the scope's bracket and dispatches per-service lifecycle between trials via the registered `ServiceLifecycleDispatcher`. An `orchestrator.runtime` coercion knob (`shared` → run-scope, `per_trial` → trial-scope) rewrites every stack's scope on the manifest before the composer reads it; multi-stack packs refuse coercion loudly. The isolation-compatibility guard refuses labels the backend's composer has no registered dispatcher for.

```mermaid
flowchart TD
    Start[Orchestrator.run] --> Coerce{{"orchestrator.runtime<br/>coercion knob set?"}}
    Coerce -->|shared| CoerceRun[Rewrite each stack.stack_scope = run]
    Coerce -->|per_trial| CoerceTrial[Rewrite each stack.stack_scope = trial]
    Coerce -->|None| Passthrough[Plan-declared scopes stand]
    CoerceRun --> Backend[SharedStackRuntimeBackend]
    CoerceTrial --> Backend
    Passthrough --> Backend
    Backend --> Composer{{"Composer walks the plan:<br/>materialise per stack_scope"}}
    Composer -->|run-scope| ConnectPhase[connect() → materialise_run]
    Composer -->|task-scope + trial-scope| ProvisionPhase[provision() → provision_trial]
    ConnectPhase --> Trials[Run trials]
    ProvisionPhase --> Trials
```

`SharedStackRuntimeBackend` accepts every plan — the composer handles per-service isolation via its dispatcher registry, and the isolation-compat guard refuses labels the composer has no registered dispatcher for. The backend's `advertised_capabilities` is computed from the same plan shape the `isolation_mode` posture reads:

- `plan_shape=SINGLE_RUN` → `{"shared_stack"}` + the two network-isolation capabilities.
- `plan_shape=TRIAL_SCOPED_ONLY` → `{"per_trial_stack"}` + the four shipped reset-recipe capabilities (`sql_dump`, `filesystem_dir`, `redis_dump`, `bare`) + the two network-isolation capabilities.
- `plan_shape=TASK_SCOPED_ONLY` or `MULTI_SCOPE` → `{"composed_stack"}` + the four reset-recipe capabilities + the two network-isolation capabilities.

The two `env_manifest=None` construction modes fall back on the `_per_trial_mode` flag: the built-in-stack default matches `SINGLE_RUN`; the per-trial-delegate mode `PerTrialRuntimeBackend` sets matches `TRIAL_SCOPED_ONLY`.

### Per-scope invariants

**INV-1 (cross-task run-scope agreement).** Every task's ordered `run`-scope stack sequence must canonicalise to the same signature — matching `stack_id`, canonical compose bytes, `runner_service`, and `inputs`. `task`- and `trial`-scope stacks may diverge freely across tasks; the composer materialises those per-task at `provision_trial` time. `Orchestrator._extract_run_env_manifest` builds each task's signature and refuses (`RuntimeError` naming the offending task ids and stack ids) when they disagree. Every task's signature is empty (or the `TRIAL_SCOPED_ONLY` short-circuit fires) → no run-scope stack to materialise → the composer's `materialise_run` no-ops and the built-in engine address stands.

**INV-2 (per-service dispatcher admission).** Every service's `isolation` label must have a registered dispatcher on the backend's composer. `Orchestrator._verify_isolation_compatibility` walks every task's every stack and raises `RuntimeError` naming `(task_id, stack_id, service_name, isolation, stack_scope)` when the composer has no dispatcher for the label. The three built-in dispatchers (`shared`, `reset`, `ephemeral`) cover every label the closed `ServiceIsolation` vocab defines — the refusal fires only when a composer is constructed with a partial registry (a test double, or a downstream backend that drops a label deliberately). `IsolationMode` values (`SHARED_STACK`, `PER_TRIAL_STACK`, `COMPOSED_STACK`) reflect the plan-shape branch the backend takes; the injected `PER_TRIAL_STACK` short-circuit at the top of the check covers backends that materialise every stack per trial regardless of stack scope.

See [`RESET_RECIPES.md`](RESET_RECIPES.md) for the four seed kinds (`sql_dump`, `filesystem_dir`, `redis_dump`, `bare`) that `isolation: reset` binds to via `services.<name>.reset.seed`.

### Environment identity

`resolve_environment_identity(env, seed_digests=None)` returns a `sha256:<hex>` digest over the manifest's composition plan, per-service isolation map, and referenced seed digests. Two manifests with matching inputs produce equal identities regardless of YAML formatting; any change to a compose byte, an input, a service label, a stack scope, or a seed's digest flips the digest. Emitted for observability at run start.

The digest's payload shape depends on plan cardinality:

- **Single-stack (`len(env.stacks) <= 1`).** Top-level `"compose"` (canonical bytes of the sole stack's compose file) and `"inputs"` (sorted `stack_inputs`) alongside the shared `"services"` and `"seeds"` sub-payloads — byte-identical to the pre-ADR-0044 scalar-form digest. A legacy scalar-form manifest coerced into a single synthesised `StackDecl` produces the same digest as one directly constructed from the scalar fields. This is a HARD invariant locked at `tests/unit/test_env_identity.py::TestByteParityWithLegacy`.
- **Multi-stack (`len(env.stacks) > 1`).** Top-level `"stacks"` list in plan order, each entry carrying `stack_id`, `stack_scope`, canonical compose bytes, `runner_service`, and sorted `inputs`, alongside the shared `"services"` and `"seeds"` sub-payloads. Plan order, scope, runner service, inputs, and per-stack compose bytes each flip the digest independently — locked at `tests/unit/test_env_identity.py::TestMultiStackDigest`.

The two shapes cannot collide: the multi-stack payload carries a `"stacks"` key that the single-stack payload never emits. `describe_environment_identity` (the human-readable descriptor emitted into every trial's `final_env_state`) still walks the scalar compose file today; its multi-stack extension is a follow-up (see [#1396](https://github.com/Toloka/tolokaforge/issues/1396)).

## Failure modes

| Where | What is raised | What is cleaned up before the raise |
|---|---|---|
| `provision` — no manifest | `ProvisionError(stage="provision")` | Nothing to clean |
| `provision` — compose start fails | `ProvisionError(stage="provision")` wrapping the compose error | Per-service logs captured before teardown (see below); per-trial temp dir removed |
| `provision` — reset recipe fails | `ProvisionError(stage="reset_recipe")` | Per-service logs captured before teardown (see below); compose stack torn down + temp dir removed |
| `provision` — runner host/port unresolvable | `ProvisionError(stage="provision")` | Compose stack torn down + temp dir removed |
| `provision` — readiness gate: a gated endpoint not host-reachable | `ProvisionError(stage="provision")` carrying a `DiagnosticPayload` (probed service/kind/endpoint, `ReadinessResult`, docker-side listen view) | Per-service logs captured before teardown; compose stack torn down + temp dir removed |
| `provision` — endpoint resolution (missing `db-service`) | Not a failure — `EnvEndpoints.db_url` stays `None`; the runner reads `DB_SERVICE_URL` from its container env | — |
| `await_ready` | Never raises today (`--wait` gates during provision); reserved for future backends | — |
| `endpoints` — foreign handle | `TypeError` | — |
| `endpoints` — everything else | Never raises (pure read on the handle's snapshot) | — |
| Any per-trial RPC — trial not provisioned | `KeyError` on the delegate's `_env_handles` lookup (cleanup_trial is idempotent and returns `{"success": True, "error": None}` instead) | — |
| `execute_tool` — the runner holds no registration for the trial, or cannot be reached (gRPC `UNAVAILABLE`) | A `TrialLostError`: `TrialNotRegisteredError` or `RunnerUnreachableError`; the trial ends as `trial_lost` | — |
| Any other per-trial RPC failure | Not raised: `GrpcRunnerClient` returns it as a failed result | — |
| `teardown` — foreign handle | Silent no-op (idempotency contract) | — |
| `teardown` — compose down fails | Silent, logged | Whatever succeeded before the failure |
| `teardown` — compose down outlives `COMPOSE_DOWN_TIMEOUT_S` | Not raised; logged as an error | Log routers; the `down` keeps running, and its context directory is removed when it ends |

The provisioning contract (ADR-0010) requires provisioners to make a
best-effort teardown of anything partially materialised before raising.
`PerTrialRuntimeBackend` honours that at every failure point above — no
half-provisioned resources leaked to the daemon — with one bounded exception:
where a row says the temp dir is removed, a `down` that outlives
`COMPOSE_DOWN_TIMEOUT_S` keeps it, and its containers, until that `down` ends,
and the error log names the directory.

On the `provision` / `reset_recipe` / `await_ready` failure rows, after
teardown the executor also writes the per-trial bundle — `trajectory.yaml` +
`metrics.yaml` + `grade.yaml` — to
`{output_dir}/trials/{task_id}/{trial_index}/`, so cost aggregation and
post-mortem tooling see a consistent trial-directory shape (see
[`OUTPUT_FORMAT.md`](OUTPUT_FORMAT.md) § "Provision-failure bundle").

## Per-service log capture on failure

When a multi-service trial fails, the moment an operator needs to know *why*
postgres / PostgREST went sideways is exactly the moment the containers are
about to be torn down. `PerTrialRuntimeBackend` captures each declared
service's `docker compose logs` output — one `<service>.log` per service —
into the trial bundle **before** the stack comes down, under:

```
<output_dir>/trials/<task_id>/<trial_index>/services/<service>.log
```

**What counts as diagnostics-worthy.** Capture fires on a `ProvisionError`
(the provision-stage path), an execution failure (`trajectory.status` in
`{ERROR, TIMEOUT}`), or a completed-but-red grade (`trajectory.status`
`COMPLETED` with `grade.binary_pass=False`) — the last is the case where a task
author needs postgres / PostgREST output to diagnose why the agent's mutations
did not land. A `COMPLETED` trial that passes, or one with no grade, does not
trigger capture. The `compute.capture_logs_on_success` debug flag overrides
this and captures on success too.

**Capture surfaces.** Two are per-trial (`PerTrialRuntimeBackend`); the third is
run-level (`SharedStackRuntimeBackend`).

- **Provision-failure path** — `DockerComposeMaterialiser` captures the
  per-service compose logs before `cleanup_partial_materialisation` in
  its own failure branch (compose `up --wait` failure); on the composer
  side, a reset-recipe failure walks `_teardown_handles_best_effort` on
  every newly-materialised stack, which triggers the same log capture
  before removing the temp dirs. No `metrics.yaml` exists yet
  (the conductor never ran), so the durable record is a `services/_capture.yaml`
  manifest written alongside the `.log` files:
  `{"tail": int, "capture_reason": "provision_error", "services": {"<name>": {"bytes": int}}}`.
- **Trial-body path** — the [`TrialExecutor`](#per-trial-substrate-bracket-trialexecutor)
  drives this surface: after `conductor.run` returns and before teardown it
  computes whether the outcome is diagnostics-worthy (execution failure or a
  completed-but-red grade) and calls `capture_service_logs(handle, *,
  capture_worthy)`, the Protocol hook that writes the per-service `.log` files
  for a still-live trial stack (the `service_names` snapshot taken at provision
  time) and returns a `{service: bytes_written}` map. On a non-empty map the
  executor emits the `trial.service_logs_captured`
  summary log line and amends the trial's existing `metrics.yaml` with a
  top-level `captured_service_logs` mapping — the durable record on this path
  (the hook writes only the `.log` files). See
  [`docs/OUTPUT_FORMAT.md`](OUTPUT_FORMAT.md:1) § `captured_service_logs`.
- **Shared-stack materialise-failure path** — `SharedStackRuntimeBackend`
  in env_manifest mode hands the run's composition plan to
  `SubstrateComposer.materialise_run` at `connect()` time. The composer's
  materialiser is what stands the compose stacks up; on failure it
  captures the run-wide per-service logs before cleanup to a
  **run-level** location, `<output_dir>/services/<name>.log`, with a
  `services/_capture.yaml` durable record carrying
  `capture_reason: "materialise_error"` (distinguishing it from the
  per-trial `"provision_error"`). The run then aborts with the same
  `ProvisionError`; a run with no `log_capture` configured writes no
  `services/` dir.

On every trial that provisions successfully, the executor also amends the
trial's `metrics.yaml` with a top-level `provisioning_duration_s` — the
monotonic-clock wall-clock of the `provision → await_ready → endpoints` bracket,
measured before `provision()` and stopped at `endpoints()` return. See
[`docs/OUTPUT_FORMAT.md`](OUTPUT_FORMAT.md:1) § `provisioning_duration_s`.

Every surface is best-effort: capture runs *because* a failure was already
decided, so a per-service fetch error is logged at debug and that service is
omitted — capture never raises and never masks the original error. On the
shared-stack run-level surface the whole capture is additionally wrapped in a
fail-safe boundary so a compose-parse or manifest-write error cannot mask the
`ProvisionError`.

**`--tail` mechanism.** Testcontainers' `DockerCompose.get_logs` has no tail
bound, so the helper drives the compose CLI directly
(`docker compose … logs --no-color --no-log-prefix --tail=<N> <service>`),
deriving the base command from the `DockerCompose` instance and running the
subprocess with `cwd=<context>` so Compose resolves the per-trial project from
the context-dir basename. `compute.log_tail` (default 500) sets `N`.

**Shared-stack surfaces.** `SharedStackRuntimeBackend.capture_service_logs`
(the per-trial hook) returns `{}` in built-in-stack mode and for a
run-scope-only composer plan: its stack is run-wide, not trial-scoped,
and the per-trial `teardown` is a no-op there, so capturing the same
containers on every trial would be meaningless. Under a plan that
declares trial-scope stacks, the per-trial hook walks those stacks via
the composer's materialiser and returns the aggregated
`{service: bytes_written}` map. Run-scope capture happens once, on the
materialise-failure path (see the run-level surface above): if the
task-declared compose stack fails to come up at `connect` time, the
run-wide per-service logs are written to `<output_dir>/services/<name>.log`
plus a `services/_capture.yaml` (`capture_reason: "materialise_error"`)
before the partial stack is torn down.

## `SharedStackRuntimeBackend` vs `PerTrialRuntimeBackend` side-by-side

See also: [ADR-0016](adr/0016-runtime-backend-comparison.md) — resource-use, grading equivalence (with A/B numbers), failure-mode differences, and the decision rubric (**lifecycle axis**: shared vs per_trial). And [ADR-0018](adr/0018-multi-container-under-shared-runtime.md) — end-to-end sequence diagrams and 2×2 decision flow (**composition axis**: built-in stack vs task-declared stack).

| Concern | `SharedStackRuntimeBackend` | `PerTrialRuntimeBackend` |
|---|---|---|
| Compose scope | One project per **run** | One project per **trial** |
| Container lifetime | Whole run | Bracketed by `provision` / `teardown` |
| Cross-trial state | Shared DB, shared runner state | Isolated per trial |
| Concurrency ceiling | One trial per stateful service | Bounded by host resources (memory, CPU, docker daemon throughput) |
| Runner client | One `GrpcRunnerClient` for the whole run | One `GrpcRunnerClient` per trial, keyed by `trial_id` |
| Client connect timing | Eager, at `connect()` | Lazy, at first RPC call |
| Network isolation | Trial ids in URL paths | Docker network per trial (no cross-project reachability) |
| Volume isolation | None (shared) | Docker anonymous volumes per trial; removed on `teardown` |
| Startup cost | Build engine images + start engine containers | Build engine images only; engine containers not started (`build_and_prepare`) |
| Per-trial latency overhead | None (containers already up) | ~5–15 s per trial for compose up + healthcheck; scales with the task's declared service count |
| Docker daemon load | Constant | Bounded by worker count × per-trial compose service count |
| Grading equivalence | Same code path as per_trial — grader dispatches through the mode-specific runner but the runner-side grading algorithm is mode-blind | Same code path as shared — see ADR-0016 for the A/B confirmation |
| Backwards compat | Yes — default backend | Yes — opt-in via task's `environment_manifest` |
| Config gate | Always available | Task declares an `environment_manifest`; orchestrator selects the backend based on config |

Both satisfy the same `RuntimeBackend` Protocol. Callers depend only on the Protocol — swapping backends is a construction-time choice, not a callsite change.

## Adapter compatibility with per-trial substrate

Per-trial substrate is opt-in per task, gated on `TaskConfig.environment_manifest`. An adapter opts a task into orchestrator-driven per-trial substrate by populating that field on the `TaskConfig` it produces; a manifest whose resolved plan is fully trial-scoped (`PlanShape.TRIAL_SCOPED_ONLY`) sees the composer materialise the plan per trial at `provision_trial` time. Tasks without a manifest run against the built-in engine; asking the composer to materialise a trial-scoped stack for a task that declares none raises `ProvisionError("… task did not declare one")` at provision time — fail-loud by design, no silent fallback.

| Adapter | Populates `environment_manifest` | Composer routes to per-trial substrate |
|---|---|---|
| `native` | Yes — reads it from the task's `task.yaml` when declared. | Yes. Tested end-to-end with `coding_public_example_01`. |
| `terminal_bench` | Yes — synthesises the compose file (task services + injected `runner` + `db-service`) into a staging directory, then emits an `EnvironmentPatch(stack=StackPatch(compose_file=…, runner_service="runner"))` on `TaskConfig`. `project_loader.resolve` fills every service with `ServiceSpec(isolation="ephemeral")`, so the synthesised plan is fully trial-scoped. | Yes. The `terminal_bench` adapter emits an all-`ephemeral` manifest, so the resolved plan is `PlanShape.TRIAL_SCOPED_ONLY` and the composer provisions per trial. `TrialExecutor`'s bracket, per-trial network isolation, and `PROVISION_ERROR` attribution all apply. |

## Extending to new substrates

The manifest is **substrate-neutral by design**: `EnvironmentManifest` points at a Docker Compose file, but compose is the *vocabulary* the manifest speaks — every backend owns the *translation* from compose to its own substrate. Adding a new substrate means adding a new `RuntimeBackend` implementation; task manifests do not change.

Concretely, when the next substrate lands (e.g. Kubernetes):

- Write a new class that satisfies the ten-method `RuntimeBackend` Protocol.
- Inside `provision`, translate `manifest.load_compose()` into that substrate's shape (a k8s backend would use `kompose` or a small owned translator to render Pod / Service specs, then `kubectl apply`; a Modal / E2B backend would render into its SDK's spec type).
- Advertise the backend's isolation posture on the `isolation_mode: IsolationMode` attribute — `SHARED_STACK` if every trial shares one substrate materialisation, `PER_TRIAL_STACK` if each trial gets its own, `COMPOSED_STACK` if the composition plan spans more than one scope (each scope's stacks stay live for their bracket). A backend that picks its posture off the plan may compute the attribute per instance (as `SharedStackRuntimeBackend` does from `EnvironmentManifest.plan_shape`); a backend that pins one posture may keep it class-level. The orchestrator's isolation-compatibility check reads this attribute, not the class name, so a `KubernetesPerTrialRuntimeBackend` (or whatever it's called) slots into the enforcement path with zero orchestrator changes.
- Register the backend under a name in the `tolokaforge.runtime_backends` entry-point group in your package's `pyproject.toml`; the orchestrator discovers it after `pip install`, with no in-tree edit. See "Plug-in extension points" for the factory + group-table shape.

The isolation axis (shared vs per-trial) and the substrate axis (docker compose vs kubernetes vs hosted sandbox) are orthogonal — a substrate can support either isolation mode, or specialise in one. Class names today collapse the substrate axis (both current backends are docker-compose-based) because there is only one substrate; when a second substrate arrives, the naming can grow to make the substrate explicit alongside the mode.

## Plug-in extension points

Twelve swappable seams are each exposed as an `importlib.metadata` entry-point group. A downstream package registers an implementation under a name in its own `pyproject.toml`; the orchestrator discovers it after `pip install`, with no edit to tolokaforge. An entry point resolves in one of two shapes, one per seam: a **factory callable** that adapts divergent constructors behind a factory (seven seams pass a per-group frozen-dataclass context, `Callable[[<Context>], <Impl>]`; the readiness probe seam is arg-less, `Callable[[], ServiceReadinessProbe]`), or the **impl class** itself — the three composition-plan adapter seams (ADR-0044) are arg-less-constructible with their own optional injection seams, so the caller instantiates the returned class. tolokaforge's own built-ins register through the same mechanism.

| Group | Factory type | Context |
| --- | --- | --- |
| `tolokaforge.runtime_backends` | `Callable[[RuntimeBackendBuildContext], RuntimeBackend]` | `runner_address`, `env_manifest`, `run_id`, `seeds`, `log_capture`, `events` |
| `tolokaforge.trial_graders` | `Callable[[TrialGraderContext], TrialGrader]` | `runtime_backend`, `logger` |
| `tolokaforge.conductors` | `Callable[[ConductorContext], Conductor]` | per-run deps (adapter, writer, config, agent client, runtime backend, grader, …) |
| `tolokaforge.service_readiness_probes` | `Callable[[], ServiceReadinessProbe]` | *no context* |
| `tolokaforge.turn_policies` | `Callable[[TurnPolicyContext], TurnPolicy]` | `user_simulator` (the resolved user :class:`Actor`; ``None`` for policies that dispatch no user) |
| `tolokaforge.agent_loops` | `Callable[[AgentLoopContext], AgentLoop]` | the trial's loop dependencies (LLM client, tool executor + schemas, loop budget, metrics sink, termination + user-turn seams, tool-call recorder, call-id assigner, logger, observation sinks) |
| `tolokaforge.user_simulators` | `Callable[[UserSimulatorContext], UserSimulator]` | the resolved `actors.user` fields (`mode`, `persona`, `backstory`, `scripted_flow`), the trial deps the built-in needs (`tool_schemas`, `llm_config`, `rate_limit_probe`), the opaque `simulator_config` mapping the engine passes through untouched for a non-built-in simulator to read, and `task_dir`, the task's directory that paths in `simulator_config` resolve against |
| `tolokaforge.search_backends` | `Callable[[SearchBackendContext], SearchBackend]` | the task's opaque `backend_config`, its declared search tool (`tool_name`, `tool_description`), a `logger`, and — at `RegisterTrial` only — the `trial_id`, the knowledge base's `domain_name` and the runner's handles on the declared stack services it reaches (`stack_services`, a `StackServices`) |
| `tolokaforge.compose_materialisers` | `type[ComposeMaterialiser]` | *no context* — class is instantiated by the composer |
| `tolokaforge.service_lifecycle_dispatchers` | `type[ServiceLifecycleDispatcher]` | *no context* — one class per `ServiceIsolation` label; the class's `isolation` ClassVar names the label the composer looks it up by |
| `tolokaforge.substrate_composers` | `type[SubstrateComposer]` | *no context* — the backend instantiates the composer and injects its own materialiser + dispatcher registry |
| `tolokaforge.tool_libraries` | the `ToolLibrary` object itself (`name`, `version`, `bundle(apps) -> {relative path: bytes}`) | *no context* — a task pins it by name and version; `BaseAdapter.describe_task` merges its bundle into `tool_artifacts` ([ADR-0060](adr/0060-shared-tool-libraries-through-tool-artifacts.md)) |

A factory ignores the context fields its implementation does not read — except where a seam's own contract names a field as an obligation (the agent-loop seam does; see `AgentLoopContext`). The runtime-backend, trial-grader, readiness-probe, turn-policy, and agent-loop context/factory types are imported from `tolokaforge.core.plugin_registry` (`AgentLoop`, `AgentLoopContext` and `AgentLoopFactory` are re-exported there from `tolokaforge.core.loop`, which is also importable directly); the conductor context is imported from `tolokaforge.core.conductor` (as shown in the conductor example below) since it reuses the pre-existing `ConductorContext` seam. Keep the factory module free of any `tolokaforge.core.orchestrator` import so `.load()` stays independent of the orchestration engine.

**Runtime backend** — `mypkg/runtime.py`:

```python
from tolokaforge.core.plugin_registry import RuntimeBackendBuildContext

def my_backend_factory(ctx: RuntimeBackendBuildContext) -> "MyRuntimeBackend":
    return MyRuntimeBackend(run_id=ctx.run_id, seeds=ctx.seeds)
```

```toml
[project.entry-points."tolokaforge.runtime_backends"]
my_backend = "mypkg.runtime:my_backend_factory"
```

Selectable afterwards via `tolokaforge run --runtime my_backend` or `orchestrator.runtime: my_backend`.

**Trial grader** — `mypkg/grading.py`:

```python
from tolokaforge.core.plugin_registry import TrialGraderContext

def my_grader_factory(ctx: TrialGraderContext) -> "MyTrialGrader":
    return MyTrialGrader(runtime_backend=ctx.runtime_backend, logger=ctx.logger)
```

```toml
[project.entry-points."tolokaforge.trial_graders"]
my_grader = "mypkg.grading:my_grader_factory"
```

**Conductor** — `mypkg/conductor.py`:

```python
from tolokaforge.core.conductor import ConductorContext

def my_conductor_factory(ctx: ConductorContext) -> "MyConductor":
    return MyConductor(**vars(ctx))
```

```toml
[project.entry-points."tolokaforge.conductors"]
my_conductor = "mypkg.conductor:my_conductor_factory"
```

**Service-readiness probe** — `mypkg/readiness.py`. A probe answers, from the calling process, whether a resolved `host:port` is reachable and protocol-ready within a timeout budget, returning a `ReadinessResult`. Register it under a **kind name** (`grpc` / `http` / `tcp`, or a custom kind); the substrate picks it up by kind with no substrate edit. The factory is arg-less — probes carry no build context:

```python
from tolokaforge.core.service_readiness import ReadinessResult, ResolvedEndpoint

class MyReadinessProbe:
    def probe(self, endpoint: ResolvedEndpoint, *, timeout: float) -> ReadinessResult:
        ...  # cheap reachability check; ok=True on success, detail set on failure

def my_probe_factory() -> MyReadinessProbe:
    return MyReadinessProbe()
```

```toml
[project.entry-points."tolokaforge.service_readiness_probes"]
mykind = "mypkg.readiness:my_probe_factory"
```

tolokaforge ships `grpc`, `http`, and `tcp` built-ins under this group.

**Turn policy** — `mypkg/turn_policy.py`. A turn policy choreographs the loop's turn cycle: `bootstrap` decides how the dialogue's opening user message is delivered, and `next_actor` picks the actor to speak next (or returns `None` to end the turn cycle for an agent-monologue task). The policy is looked up by `TaskConfig.interaction_mode`, so a policy name in this group is a valid `interaction_mode` value:

```python
from tolokaforge.core.plugin_registry import TurnPolicyContext

def my_policy_factory(ctx: TurnPolicyContext) -> "MyTurnPolicy":
    return MyTurnPolicy(user_simulator=ctx.user_simulator)
```

```toml
[project.entry-points."tolokaforge.turn_policies"]
my_shape = "mypkg.turn_policy:my_policy_factory"
```

tolokaforge ships `conversational` (two-party user-plus-agent) as a built-in under this group.

**Agent loop** — `mypkg/loop.py`. An agent loop drives one trial's turn cycle: generate, act, observe, decide whether to continue. It appends to the caller-owned `messages` list in place and returns a `LoopOutcome`. The loop is looked up by `orchestrator.agent_loop`:

```python
from tolokaforge.core.plugin_registry import AgentLoopContext
from tolokaforge.core.loop import LoopOutcome
from tolokaforge.core.models import Message

class MyAgentLoop:
    def __init__(self, context: AgentLoopContext) -> None:
        self.context = context

    def run(self, system_prompt: str, messages: list[Message], start_time: float) -> LoopOutcome:
        ...

def my_loop_factory(ctx: AgentLoopContext) -> MyAgentLoop:
    return MyAgentLoop(ctx)
```

```toml
[project.entry-points."tolokaforge.agent_loops"]
my_loop = "mypkg.loop:my_loop_factory"
```

The `AgentLoop` docstring carries the four obligations the type checker does not: every call id comes from `context.call_ids.assign(...)` and is used identically on the assistant `Message`, in `recorder.record(...)` and in `tool_executor.execute(...)`; a failed tool call's message content carries `tolokaforge.core.tool_message_format.TOOL_ERROR_MESSAGE_PREFIX`; `metrics`, `should_terminate` and a supplied `user_turn` are fed, not optional; and a termination reason that excludes the trial from the measured denominator (`RATE_LIMIT`, `API_TIMEOUT`, `EMPTY_COMPLETION`, `PROVISION_ERROR`) is emitted only with typed evidence named in `LoopOutcome.excluding_reason_evidence` — otherwise the loop emits `ERROR`, which is counted, and an unevidenced claim is downgraded to `ERROR` by the caller. Routing the exception through `context.classify_error` discharges this: the `TerminationDecision` it returns carries `excluding_reason_evidence` on exactly the typed branches, so a loop copies it onto the outcome beside the reason it takes from the same decision. A loop with a text action format normalises each parsed action into a `ToolCall` before appending. See [ADR-0050](adr/0050-agent-loop-protocol-and-registry.md).

When the trial's user takes isolated tool steps (`actors.user.tool_turns: isolated`), `context.agent_view` is set. The user turn records those steps in `messages`, and they are not the agent's to read, so a loop that builds its request from `messages` passes them through `context.agent_view` first.

Route every tool call through `ToolCallFunnel` and the first two are discharged for you — it is the same implementation the built-in loop runs on:

```python
from tolokaforge.core.plugin_registry import AgentLoopContext, ToolCallFunnel

class MyAgentLoop:
    def __init__(self, context: AgentLoopContext) -> None:
        self.context = context
        self.funnel = ToolCallFunnel.from_context(context)

    def _turn(self, result, messages: list[Message]) -> None:
        # Key the turn's calls, then append the assistant message carrying them.
        calls = self.funnel.assign_ids(result.tool_calls)
        messages.append(assistant_message_with(calls))

        def append_tool_message(message: Message) -> int:
            messages.append(message)
            return len(messages) - 1

        self.funnel.execute_all(calls, append_tool_message, result.text)
```

`assign_ids` returns the calls the assistant message must carry; `execute` / `execute_all` run each one, record it, word a failure with the error prefix, cap the output, tick metrics and notify the observer. `execute` raises `UnassignedToolCallError` on a call whose id did not come from `assign_ids`, so the two steps cannot be inverted and the id cannot be minted elsewhere.

tolokaforge ships `engine-loop` (the built-in `ToolCallingLoop`) as a built-in under this group; it resolves through the registry like any third-party loop.

**Run the conformance suite against your factory.** Breaking one of those obligations does not raise — it produces a complete, plausible trajectory and a wrong grade. `tolokaforge.testing.agent_loops` ships the suite that catches it, plus `InMemoryAgentLoop`, the shortest loop that satisfies every obligation and the worked example to copy — it routes every honoured tool call through `ToolCallFunnel` and carries the classifier's evidence onto its outcome, which is what makes copying it safe. Subclass and supply one fixture:

```python
import pytest
from tolokaforge.testing.agent_loops import AgentLoopConformanceSuite

class TestMyLoopConformance(AgentLoopConformanceSuite):
    @pytest.fixture
    def loop_factory(self):
        return my_loop_factory
```

The suite drives scripted episodes through your factory and asserts on what grading reads: the id join holds and `build_trial_timeline` builds; two calls to the *same* tool with different arguments keep their own results; a failed call's `role: tool` message carries the error prefix and round-trips identically with and without a `tool_log.yaml` sidecar; every generation reaches `metrics`; `should_terminate` runs once per turn, after the assistant message is appended and before the tools execute; a supplied `user_turn` runs on a tool-call-free turn; and `config.max_turns` and `config.episode_timeout_s` both bound the episode — nothing outside the loop enforces either.

**Termination honesty is a rule, not just an assertion.** The reasons in `tolokaforge.core.failure_attribution.EXCLUDED_TYPED_REASONS` (`API_TIMEOUT`, `EMPTY_COMPLETION`, `PROVISION_ERROR`, `RATE_LIMIT`) remove the trial from the measured denominator. A loop may emit one only on **typed** evidence — an exception type, an HTTP status, or a typed empty-completion observation (`GenerationResult` with empty `text` and no `tool_calls`). Never from matching prose against an exception message: a context-window overflow and a malformed tool schema both read as "an API error", and excluding a trial the agent actually failed inflates every benchmark number with nothing in the output to show it. Route raised exceptions through `context.classify_error` rather than naming a reason yourself. The suite pins the half it can see — a clean episode must not claim an excluded reason, and a raised exception must be classified by the context — but a loop that reaches its own provider and classifies by text is beyond what any in-process suite can check.

**User simulator** — `mypkg/simulator.py`. A user simulator produces the user's turns in a `conversational` trial: it satisfies the `Actor` reply contract and adds `last_system_prompt`. It is looked up per task by `actors.user.simulator`, and reads any configuration of its own from the opaque `actors.user.simulator_config` mapping the engine passes through untouched:

```python
from tolokaforge.core.plugin_registry import UserSimulatorContext, UserSimulator

def my_simulator_factory(ctx: UserSimulatorContext) -> UserSimulator:
    return MySimulator(ctx.simulator_config)  # validate the mapping into your own model
```

```toml
[project.entry-points."tolokaforge.user_simulators"]
my_sim = "mypkg.simulator:my_simulator_factory"
```

tolokaforge ships `builtin` (the `BuiltinUserSimulator`) under this group; it resolves through the registry like any third-party simulator, and ignores `simulator_config`. An unregistered name is refused at run start, naming the registered simulators and the task that asked for it. See [ADR-0051](adr/0051-user-simulator-protocol-and-registry.md).

**Search backend** — `mypkg/search.py`. A search backend is the retrieval behind a task's knowledge-base search tool. It is looked up per task by `initial_state.rag.backend` (carried on the wire as `search.plane`) and reads its own configuration from the opaque `initial_state.rag.backend_config` mapping:

```python
from tolokaforge.core.plugin_registry import SearchBackend, SearchBackendContext

class MyBackend:
    name = "my_search"
    stack_service = None                      # or the stack service it needs, e.g. "rag_service"

    def __init__(self, ctx: SearchBackendContext):
        self.config = MyConfig.model_validate(ctx.backend_config)   # your own model
        self.ctx = ctx

    def tool_parameters(self):                # the agent tool's JSON-schema `parameters`; must declare `query`
        return {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}

    async def build_index(self, corpus_dir):  # the trial's work; a corpus with no documents raises SearchIndexBuildError
        return MyIndex(load(corpus_dir), self.config)   # search(query, arguments, *, budget_s) -> SearchOutcome; knowledge_search()

def my_backend_factory(ctx: SearchBackendContext) -> SearchBackend:
    return MyBackend(ctx)
```

```toml
[project.entry-points."tolokaforge.search_backends"]
my_search = "mypkg.search:my_backend_factory"
```

The factory is called in two places: orchestrator-side with a trial-less context (no `trial_id`, no stack-service handles) so the native adapter can build the agent's schema from `tool_parameters()` and the stack rule can read `stack_service`, and by the runner at `RegisterTrial` with the trial's context, before `build_index`. So a factory does no trial work, and `tool_parameters()` / `stack_service` may depend on `backend_config` but not on the trial. The index's `search` returns a `SearchOutcome`: the hits (`SearchHit`) and the text the agent reads, which the backend renders itself; a failed search raises. `knowledge_search()` hands the judge a `KnowledgeSearch` over the same index, or `None` to give it nothing — the runner binds it only when an agent tool searched that index.

A backend that needs a stack service declares one of the names `tolokaforge.core.search.stack_services` declares (`DECLARED_STACK_SERVICES`; today `"rag_service"`) and reads the runner's handle with `ctx.stack_services.get(RAG_SERVICE)`, typed by the service's Protocol (`RagServiceHandle`: `base_url`, `timeout`, `index_documents`, `search` — the only members a backend may use). That surface is versioned by `STACK_SERVICES_API_VERSION`: every change to the declared names or a handle's members bumps it and is recorded in ADR-0054 § Stack services, and a canonical test pins the surface to the version. A backend declaring an undeclared name is refused at run start, and the runner builds a trial's index only when it reaches the declared service, refusing the trial otherwise with the service's name and how a runner reaches it.

tolokaforge ships two backends, each resolving through the registry like any third-party backend: `rag_service` (the hybrid rag-service, `stack_service = RAG_SERVICE_STACK_SERVICE` (`"rag_service"`), which takes no `backend_config`) and `bm25` (Okapi BM25 in the runner process, `stack_service = None`, so its tasks keep the core stack; pure Python, bit-identical to `rank_bm25` 0.2.2; `backend_config` selects the document format, tokenizer, BM25 constants, fixed top-k with corpus-order ties, the blank-query rule, a JSON or templated-text rendering and which parameters the agent sees — see [CONFIG.md § `backend: bm25`](CONFIG.md#backend-bm25--backend_config)). `typesense` is reserved — the runner serves that plane itself — so a registration under it fails every lookup into the group. At run start each searching task's backend is built from the trial-less context, so an unregistered name or a factory refusing the task's `backend_config` is one refusal naming the task and the backend; `RegisterTrial` refuses again for a trial whose backend fails to build. The context hands a backend a read-only deep copy of `backend_config`. A backend runs in the runner process: the runner image installs only the subset wheel, so a backend the engine does not ship reaches a containerised runner only through a runner image built with the package. `tolokaforge.testing.search_backends` ships the conformance suite (`SearchBackendConformanceSuite`: subclass it and supply the factory and `make_searches_fail`, how your search fails in production) and the in-memory reference to copy; the suite runs a backend the way the runner does, calling the judge's synchronous search from another thread while the event loop keeps running, so a judge search that bridges to a coroutine is certified either way it bridges. See [ADR-0054](adr/0054-search-backend-protocol-and-registry.md).

**Composition-plan adapter seams** — `mypkg/k8s.py`. ADR-0044 splits the compose-mode runtime into three detachable adapter Protocols (see [Composition-plan seams](#composition-plan-seams) above for the shape). Each entry-point group targets an impl class directly; the caller instantiates with the class's own optional injection seams:

```python
from tolokaforge.core.composition_runtime import (
    ComposeMaterialiser,
    MaterialiseContext,
    StackHandle,
)
from tolokaforge.runner.models import StackDecl

class KubernetesMaterialiser:
    name: str = "kubernetes"

    def materialise(self, decl: StackDecl, ctx: MaterialiseContext) -> StackHandle:
        ...  # translate compose_file → k8s manifests, kubectl apply, return handle
    # (resolve_endpoint, get_containers, capture_logs, teardown — full Protocol)
```

```toml
[project.entry-points."tolokaforge.compose_materialisers"]
kubernetes = "mypkg.k8s:KubernetesMaterialiser"

[project.entry-points."tolokaforge.service_lifecycle_dispatchers"]
snapshot = "mypkg.k8s:SnapshotDispatcher"

[project.entry-points."tolokaforge.substrate_composers"]
kubernetes = "mypkg.k8s:KubernetesComposer"
```

A `ServiceLifecycleDispatcher` class carries an `isolation: ClassVar[ServiceIsolation]` naming the label it cycles (`shared` / `reset` / `ephemeral` are the closed built-in vocab); a downstream dispatcher registers under a new name in the group but must match the label it targets. A `SubstrateComposer` is looked up by name from the backend's constructor; the backend injects the materialiser + dispatcher registry into the composer instance it constructs.

tolokaforge ships `docker_compose` (materialiser), `shared` / `reset` / `ephemeral` (dispatchers), and `default` (composer) as built-ins under these three groups.

**Fail-loud resolution.** Names resolve lazily and are cached per group. Discovery enumerates names and distributions **without importing any target**, which gives the policy two distinct shapes:

- **Unknown name** — a lookup for an unregistered name raises `UnknownImplementationError`, whose message lists every known registered name in the group.
- **Duplicate name** — two entry points sharing a name within one group are an unresolvable ambiguity, so *any* lookup into that group raises `DuplicateRegistrationError` naming both providing distributions. Uninstall or rename one to resolve it.
- **Broken import** — a target that raises on import fails **only when its own name is requested**; a broken third-party plug-in never breaks resolution of a healthy sibling (including a built-in), and the import error propagates loudly rather than being swallowed.

### In-process library consumer — `tolokaforge.runner.run_trial`

`tolokaforge.runner.run_trial(...)` runs a single trial in-process and consumes these same registries: its `runtime`, `grader`, and `conductor` arguments accept any registered name in the respective group, resolved through the same fail-loud loader. `runtime="auto"` is a reserved value (not a registrable name) that mirrors the CLI's task-driven default — `per_trial` when the task's manifest requires per-trial isolation, else `shared` — intercepted before the registry lookup. See [`docs/API.md`](API.md#run_trial) for the signature, return type, and error contract.

### Subprocess consumer — `tolokaforge run-trial`

`tolokaforge run-trial` wraps `run_trial` as a subprocess a harness in any language drives over a pipe, and selects the same seams from the same registries — the `start` message's `runtime`, `grader`, and `conductor` fields accept any registered name in the respective group, resolved through the same fail-loud loader (an unknown name comes back as a typed `error` message with `error_type: "UnknownImplementationError"` listing the known names). Selection travels on the wire, so a harness picks a backend without a second CLI flag or config source. See [`docs/API.md`](API.md#tolokaforge-run-trial) for the wire contract.

## Per-trial substrate bracket (`TrialExecutor`)

The orchestrator brackets each `conductor.run` call with the substrate contract through a dedicated seam: the `TrialExecutor` Protocol (ADR-0015). The production concrete `ProvisioningTrialExecutor` composes a `RuntimeBackend`, a `Conductor`, and a `StructuredLogger`, and owns exactly this shape:

```python
handle = runtime_backend.provision(spec)
try:
    runtime_backend.await_ready(handle)
    real_endpoints = runtime_backend.endpoints(handle)
    final_spec = spec.model_copy(update={"env_endpoints": real_endpoints})
    return conductor.run(final_spec, task_config)
except ProvisionError as e:
    return synthesize_failed_result(spec, e)
finally:
    runtime_backend.teardown(handle)
```

`build_trial_execution_unit` (`tolokaforge.core.trial_node`) composes one per run; both dispatch sites (`Orchestrator.run()` and `Orchestrator.run_worker()`) submit `trial_unit.execute` to their worker pools in place of `conductor.run`. Provisioning parallelism = worker count. Both backends now uniformly source per-trial endpoints from `endpoints(handle)`, so the `env_endpoints` substitution is substrate-agnostic — a no-op for the shared-stack path (same value across trials, resolved once at backend construction) and load-bearing for the per-trial path (real per-trial URLs).

`ProvisionError` at any provisioning stage synthesises a failed `TrialResult` with `TerminationReason.PROVISION_ERROR`; `attribute_failure()` classifies it as `provision_failure` (deterministic=True) in `DETERMINISTIC_CLASSES`, so retry logic and dashboards can distinguish substrate failures from tool / grader / model-reasoning failures.

The Protocol boundary is what future variants slot into — a `RemoteTrialExecutor` (gRPC client to a trial-plane worker per CLOUD_RUNTIME §6.4) replaces `ProvisioningTrialExecutor` behind the same interface, and neither the Orchestrator nor the Conductor changes.

## Referencing the runner image from task manifests

`PerTrialRuntimeBackend` materialises each trial's compose stack via Testcontainers. When a task's `environment_manifest.compose_file` declares a `runner` service, the compose entry needs an `image:` ref — a *pinned* name (the manifest validator rejects floating tags like `:latest`, `:main`, `:edge` for reproducibility).

The tolokaforge runner + db-service images are built locally on every run (content-hash-tagged, cache-hit-driven). To give task-pack authors stable names to reference, the orchestrator applies **`:local` aliases** on top of each content-hash build: right after the images are built and the shared network created, `Orchestrator._ensure_engine_image_local_aliases()` runs `docker tag tolokaforge-runner:<content-hash> tolokaforge-runner:local` (and the same for `tolokaforge-db-service`) — same images, two names each. In `--runtime shared` this happens right after `ServiceStack.start_all()`; in `--runtime per_trial` it happens right after `ServiceStack.build_and_prepare()` (build + network only — the shared containers are not started, since the conductor talks to the per-trial runner). Task compose files reference the aliases:

```yaml
services:
  runner:
    image: tolokaforge-runner:local
    ports:
      - "50051"
  db:
    image: postgres:16.6-alpine3.21@sha256:...
    environment: {...}
    ports:
      - "5432"
```

`:local` is a legal pinned tag (not one of the floating names — `latest` / `main` / `master` / `edge` / `stable` / `dev` / `develop` / `nightly` / `head` — that the validator rejects) and is decoupled from the tolokaforge release version, so task compose files don't rotate on every package bump.

The `:local` image is the slim multi-stage runner (see [RUNNER.md](RUNNER.md#runner-image-contents)). Its dependency surface is `tolokaforge[runner]` — the `runner` extra in `pyproject.toml` carries the domain-tool drivers (SQL, JWT, HTTP-server tools) that task tool code needs at grade time, so a compose file referencing `tolokaforge-runner:local` runs SQL- and JWT-backed task packs with no change. The docker CLI is **not** baked into the default image: the orchestrator reads the adapter class's `requires_docker_cli_in_runner` capability flag — terminal-bench flips it to `True` — and also inspects the tasks for a shipped tool routed through the compose variant, then builds `:local` with `INSTALL_DOCKER_CLI=true` if either trips, so terminal-bench task packs that shell out to docker keep working while every other run's image stays slim. The same predicate mounts `/var/run/docker.sock` into the per-trial runner so the runner-side CLI can reach the host daemon — an image with the CLI and no socket, or a socket and no CLI, are both useless, so the two flags are one decision.

Alongside the `:local` alias step, the orchestrator honours any `ComposeImageBuild` entries the adapter declares on `DockerStackRequirements.image_builds` — `docker compose -f <compose_file> build <service>` per entry, skipped when the pinned image already resolves locally. Adapters emit these for task-side services whose compose files carry a local `build:` context (as terminal-bench task packs do), so a broken Dockerfile aborts the run at prep time rather than surfacing as a per-trial `PROVISION_ERROR` naming compose. Each entry's `timeout_sec` bounds its own build — a build that outlives it raises `ImageBuildTimeout` naming the image ref and the budget, instead of stalling the run on a mirror that never answers. See [ADAPTER_INTERFACE.md](ADAPTER_INTERFACE.md#docker-stack-requirements) for the field's contract.

For structuring the *task-side* images a compose file references — the base → environment → instance layering that lets Docker's cache share build work across a task family — see [`IMAGE_LAYERING_GUIDE.md`](IMAGE_LAYERING_GUIDE.md).

The alias step is best-effort and logged, not raise-and-fail — the shared-stack path still works with the content-hash tag whether or not the alias applies. Only per-trial task compose files referencing `tolokaforge-runner:local` would then fail, at which point the operator sees the aliasing warning from run start and knows what to fix.

The runner and db-service images are also published to Docker Hub (see [STANDALONE_RUNNER.md § Published images](STANDALONE_RUNNER.md#published-images)); a task compose file may reference a published tag (e.g. `image: docker.io/tolokasoft1/tolokaforge-runner:X.Y.Z`) instead of `:local` — a task-side edit, not an engine change. `:local` stays as the local-dev alias for repo-built runs.

## Follow-up work

- **No perf optimisations.** Image pre-pull, postgres template-DB, container pool, orphan sweep, resource caps, benchmark harness — all filed as a follow-up umbrella ticket.

## Where to read next

- `tolokaforge/core/per_trial_runtime.py` — the preset (delegates every method onto the composer-driven `SharedStackRuntimeBackend`).
- `tolokaforge/core/runtime.py` — the `RuntimeBackend` Protocol + `InMemoryRuntimeBackend`.
- `tolokaforge/core/dispatch/` — the dispatch-adapter seam ([ADR-0064](adr/0064-dispatch-adapter-seam.md)): `adapter.py` (Protocol), `errors.py` (neutral vocabulary), `grpc_node.py` (the `grpc_node` adapter). `tolokaforge/core/node_registry.py` — its node registry ([ADR-0059](adr/0059-remote-runtime-backend.md), [ADR-0063](adr/0063-whole-trial-node-service-and-dispatch-seam.md)); `tolokaforge/trial_node/` — the node service ([`TRIAL_NODE_SERVICE.md`](TRIAL_NODE_SERVICE.md)).
- `tolokaforge/core/shared_stack_runtime.py` — `SharedStackRuntimeBackend` + `RunnerClient` Protocol + `GrpcRunnerClient`.
- `tolokaforge/core/default_substrate_composer.py` — the sequencer that walks the composition plan and stitches materialiser + dispatchers together.
- `tolokaforge/core/docker_compose_materialiser.py` — the docker-compose materialiser (compose lifecycle, log routing, per-service capture).
- `tests/canonical/test_per_trial_runtime_backend.py` — the unit tests exercise every lifecycle branch documented above with fakes injected through the composer seam.
- `tests/integration/docker/test_per_trial_runtime_backend_integration.py` — the real-daemon lifecycle smoke.
- `docs/adr/0010-runtime-backend-provisioning-contract.md` — the contract this document implements.
- `docs/adr/0044-composition-plan-runtime.md` — the composition-plan seams the backend delegates through.
