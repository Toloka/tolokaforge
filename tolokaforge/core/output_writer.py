"""Output writer for split trial files

This module handles writing trial results to multiple focused YAML files
instead of a single large trajectory file.
"""

from pathlib import Path
from typing import Any

import yaml

from tolokaforge.core.logging import StructuredLogger
from tolokaforge.core.models import Grade, ToolExecutionStatus, Trajectory
from tolokaforge.core.models.grade import GradingStateSnapshots
from tolokaforge.core.redaction import (
    NoRedaction,
    RedactionPolicy,
    RedactionPolicyName,
    RedactionStamp,
)
from tolokaforge.core.streaming_yaml import dump_mapping_streaming
from tolokaforge.runner.final_state_file import FINAL_STATE_FILENAME as RUNNER_FINAL_STATE_FILENAME
from tolokaforge.runner.final_state_file import StateFile, copy_state_file

TRIAL_BUNDLE_SCHEMA_VERSION = 9
"""The per-trial bundle generation stamped into ``metrics.yaml``.

Version 9 bundles of a trial the run delivers by reference
(``compute.trial_data_delivery: mount``, ADR-0069) carry the final database state as ``final_state.json`` beside
``env.yaml``, which references it under ``final_state`` (``file``, ``sha256``,
``size``) instead of recording ``agent``, ``user`` and ``db``; under a
redacting policy the file is withheld and named in the stamp's ``omitted``.
Every other bundle is shaped as in version 8.

Version 8 bundles record each tool's ``mutates_state`` declaration (ADR-0061) as a
top-level ``mutates_state`` on its ``tools_schemas.yaml`` entry, left out where the
tool declares none — what an offline replay of a transcript-only judge reads to
tell the agent's state-changing calls from its reads — and the judge customization
the trial was graded under, after every layer, as ``judge_inputs.yaml customization``.

Version 7 bundles carry what became of the reasoning the run was billed for:
``reasoning_recovered_by_fallback`` on ``metrics``, ``reasoning_channel_unknown``
beside it, ``reasoning_replay_dropped``, and ``capture_only`` on any
``StructuredReasoning`` a reader rather than a codec produced.

Version 6 bundles stamp each ``usage.calls[*]`` record with the ``role`` of the
actor whose loop issued the call and the ``model`` slug it was served by, so
per-role cost/token attribution reads off the per-call record rather than a
bespoke per-actor channel.

Version 5 bundles report a coding-harness trial's ``turns`` and ``usage`` from
the CLI's own totals where the CLI prints them, rather than leaving the
single-tool-call artefacts (``turns: 1``, a null cost, an empty usage block) a
version-4 reader would see on every such trial. ``harness_stdout_dialect``
names the parser those numbers came from and is ``null`` whenever they are the
engine's own, so the two are never conflated. ``api_calls`` stays ``0`` on that
path — the engine issues no LLM request when a CLI drives the trial.

A CLI that prints no usage at all leaves its ``usage`` to be recovered from
the provider traffic instead, where the harness routes through a request
middleware that records one usage block per response. ``harness_usage_source``
names that tap and is ``null`` on every other path, including the trials whose
tokens the CLI printed — ``harness_stdout_dialect`` is that answer, and the
two say different things (which CLI grammar was parsed, versus which tap
measured the tokens). The CLI's printed totals take precedence where both
exist.

``cost_usd`` on that path is the engine's own price for those tokens, from the
same pricing table the engine loop falls back to, so a harness arm and an
engine-loop arm of one comparison are priced by one authority rather than by
two vendors' billing. The new ``harness_reported_cost_usd`` carries what the
CLI said it billed, where it said anything — the cross-check, not the reported
cost. A model the pricing table cannot price leaves the CLI's own figure in
``cost_usd`` rather than zeroing it.

Version 4 bundles carry the trial's tool-call record as ``tool_log.yaml`` beside
the message view in ``trajectory.yaml``, so a bundle re-grades to the verdict its
live run produced.

They omit ``grade.yaml`` for two different trials — one the infrastructure aborted
before the agent ran, and one whose grading refused to produce a verdict. The
discriminator is ``trajectory.yaml``'s ``grading_error``: populated for the second,
``null`` for the first. An absent grade alone does not say which happened.
"""

TOOL_LOG_FILENAME = "tool_log.yaml"
"""The bundle's tool-call record. Read back with
:func:`tolokaforge.core.output.artifacts.read_recorded_tool_log`."""

METRICS_FILENAME = "metrics.yaml"
"""The bundle's header — what it carries, alongside the metrics themselves.
:func:`tolokaforge.core.output.artifacts.bundle_redaction` reads its
``redaction`` key."""

TRAJECTORY_FILENAME = "trajectory.yaml"
"""The bundle's message trace."""

ENV_FILENAME = "env.yaml"
"""The trial's final environment state."""

FINAL_STATE_FILENAME = RUNNER_FINAL_STATE_FILENAME
"""The trial's final database state as a JSON object, beside ``env.yaml``, for a
trial the run delivers by reference (``compute.trial_data_delivery: mount``,
ADR-0069). Withheld under a redacting policy: the engine copies the Runner's
bytes and never parses them, so a key-name rule cannot reach inside."""

FINAL_STATE_REF_KEY = "final_state"
"""The ``env.yaml`` key that references :data:`FINAL_STATE_FILENAME` —
``{file, sha256, size}`` — in place of the ``agent``, ``user`` and ``db`` keys
an inline capture records."""

TASK_FILENAME = "task.yaml"
"""The trial's task snapshot. Not the task pack's own ``task.yaml`` — that one is
a task definition an adapter reads, and shares nothing but the name."""

GRADE_FILENAME = "grade.yaml"
"""The trial's verdict. Absent where nothing graded the trial."""

GRADING_STATE_SNAPSHOTS_FILENAME = "grading_state_snapshots.yaml"
"""Optional initial/golden/final states reconstructed by a host grader."""

LOGS_FILENAME = "logs.yaml"
"""The trial's structured log records."""

TOOLS_SCHEMAS_FILENAME = "tools_schemas.yaml"
"""The trial's declared tool surface, in the dialect the provider was handed."""

JUDGE_TRAJECTORY_FILENAME = "judge_trajectory.yaml"
"""The rubric judge's own transcript. Withheld under a redacting policy — it
renders the agent's arguments into prose a key-name rule cannot reach."""

JUDGE_INPUTS_FILENAME = "judge_inputs.yaml"
"""The judge's non-derivable ``run()`` inputs. Withheld under a redacting policy
for the same reason as the transcript — ``state_diff_text`` renders values."""


def _represent_multiline_str(dumper, data):
    """Custom YAML representer for multiline strings

    Uses literal block scalar (|) for strings containing newlines
    """
    if "\n" in data:
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")
    return dumper.represent_scalar("tag:yaml.org,2002:str", data)


# Register custom representer for multiline strings
yaml.add_representer(str, _represent_multiline_str)


class OutputWriter:
    """Writes split output files for a trial

    Splits trajectory data into focused files:
    - task.yaml: Task metadata and grading configuration
    - trajectory.yaml: Conversation messages only
    - tool_log.yaml: The trial's ordered tool-call record
    - env.yaml: Final environment state
    - final_state.json: The final DB state, when it was delivered by reference
    - metrics.yaml: Performance metrics with tool usage breakdown
    - grade.yaml: Grading results with detailed diff
    - logs.yaml: Structured trial logs
    - tools_schemas.yaml: The trial's declared tool surface
    """

    def __init__(self, output_dir: Path, redaction: RedactionPolicy = NoRedaction()):
        """Initialize output writer

        Args:
            output_dir: Directory to write output files
            redaction: Applied to every mapping this writer puts on disk. The
                default writes what the run produced. Anything else rewrites
                the bundle, which stamps itself so no offline command grades it.
        """
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.redaction = redaction
        # Trial-scoped: one writer per trial directory, so a second trial's
        # stamp cannot name the first trial's artifacts.
        self._rewritten: set[str] = set()
        self._omitted: set[str] = set()

    @property
    def _redacting(self) -> bool:
        return self.redaction.name is not RedactionPolicyName.NONE

    def _note_rewritten(self, artifact: str) -> None:
        """Record that *artifact* was written with the policy applied, and declare it.

        Accumulated rather than declared statically: the provision-failure path
        writes no ``tool_log.yaml``, and a stamp naming a file the bundle lacks
        is a stamp a reader cannot check.
        """
        if self._redacting:
            self._rewritten.add(artifact)
            self._declare_or_discard()

    def _note_withheld(self, artifact: str) -> None:
        """Record that the policy suppressed *artifact* rather than rewriting it."""
        if self._redacting:
            self._omitted.add(artifact)
            self._declare_or_discard()

    def _declare_or_discard(self) -> None:
        """Stamp the bundle, or take the artifacts the policy rewrote back off disk.

        A bundle a policy rewrote is never left on disk without the stamp that
        says so. Callers that treat the bundle write as best-effort diagnostics
        swallow what it raises — ``ProvisioningTrialExecutor`` does — so a failed
        stamp write would otherwise leave rewritten artifacts reading as faithful
        ones. A missing bundle is a state every reader already handles.
        """
        try:
            self._declare()
        except Exception:
            for artifact in self._rewritten:
                (self.output_dir / artifact).unlink(missing_ok=True)
            raise

    def _declare(self) -> None:
        """Put the current stamp into ``metrics.yaml``, creating the file if needed.

        The declaration belongs to the writer rather than to :meth:`write_metrics`:
        a caller writing only some of the bundle — the replay path writes a grade
        and nothing else — must still leave a bundle that says a policy touched it,
        or an unstamped rewritten bundle reads as faithful. Merged into whatever
        the header already holds, because the stamp grows as the bundle is written
        and ``write_grade`` runs after ``write_metrics``.
        """
        path = self.output_dir / METRICS_FILENAME
        metrics: dict[str, Any] = {}
        if path.exists():
            carried = yaml.safe_load(path.read_text(encoding="utf-8"))
            if not isinstance(carried, dict):
                raise ValueError(
                    f"{path} holds {type(carried).__name__} where a mapping belongs, so this "
                    "bundle cannot declare what the redaction policy did to it"
                )
            metrics = carried
        metrics["redaction"] = self._stamp().model_dump(mode="json")
        with open(path, "w", encoding="utf-8") as f:
            yaml.dump(metrics, f, default_flow_style=False, allow_unicode=True, sort_keys=False)

    def _stamp(self) -> RedactionStamp:
        return RedactionStamp(
            policy=self.redaction.name,
            artifacts=sorted(self._rewritten),
            omitted=sorted(self._omitted),
        )

    def write_task_info(self, task_config: dict[str, Any]):
        """Write task.yaml — the caller's task snapshot, through the policy

        The snapshot carries whatever the pack declared, ``policies`` and the
        resolved ``grading_config`` included, so the same key-name rule reaches
        it — a task that configures an integration by credential names it under
        a key the rule reads.

        Args:
            task_config: The trial's task snapshot. Every key is written, in
                the caller's insertion order; the snapshot the conductor
                composes is the sole definition of the file's shape.
        """
        with open(self.output_dir / TASK_FILENAME, "w") as f:
            yaml.dump(
                self.redaction.redact_mapping(task_config),
                f,
                default_flow_style=False,
                allow_unicode=True,
                sort_keys=False,
            )
        self._note_rewritten(TASK_FILENAME)

    def write_trajectory(self, trajectory: Trajectory):
        """Write trajectory.yaml — message trace + status + metrics only.

        The agent's system prompt, the user-simulator prompt, and the
        composed judge system prompt are persisted separately as
        ``prompts.yaml`` (see :meth:`FileArtifactWriter.write_prompts`);
        tool schemas live in ``tools_schemas.yaml``. Keeping the
        trajectory lean means analysts who scan the message trace don't
        have to scroll past ~15-20 KB of system prompt text on every
        file open.

        ``simulator_schema_version`` stays here because it describes the
        *shape* of the message trace (when the simulator prompt was
        revised, the on-disk shape may have changed too).

        ``grading_error`` is the only record of why a trial carries no
        ``grade.yaml`` because grading refused, so it lives in the bundle
        rather than only in the run's logs.

        ``snapshot_status`` is the trial-end grade-bundle producer
        outcome (see :class:`~tolokaforge.core.models.trajectory.SnapshotStatus`).
        It rides on this file so a completed run's trial subtree carries
        the URI + outcome of every stored bundle alongside the trial's
        own artifacts — the on-disk channel batch consumers (e.g.
        ``tolokaforge grade-run``) walk to discover regradeable trials.
        ``null`` for a run that did not enable ``grader.snapshot`` or for
        a trial that ended before grading.

        Args:
            trajectory: Trajectory object containing messages and metadata
        """
        traj_data = {
            "task_id": trajectory.task_id,
            "trial_index": trajectory.trial_index,
            # the attempt this bundle describes (ADR-0047); None for pre-ADR bundles
            "attempt_id": trajectory.attempt_id,
            "simulator_schema_version": trajectory.simulator_schema_version,
            "start_ts": trajectory.start_ts.isoformat(),
            "end_ts": trajectory.end_ts.isoformat(),
            "status": trajectory.status.value,
            "termination_reason": (
                trajectory.termination_reason.value if trajectory.termination_reason else None
            ),
            "provision_stage": trajectory.provision_stage,
            "grading_error": trajectory.grading_error,
            "grading_judge_usage": (
                trajectory.grading_judge_usage.model_dump(mode="json")
                if trajectory.grading_judge_usage is not None
                else None
            ),
            "grading_state_diff": (
                self.redaction.redact_mapping(trajectory.grading_state_diff)
                if trajectory.grading_state_diff is not None
                else None
            ),
            "grading_comparison_view": (
                self.redaction.redact_mapping(trajectory.grading_comparison_view)
                if trajectory.grading_comparison_view is not None
                else None
            ),
            "snapshot_status": (
                trajectory.snapshot_status.model_dump(mode="json")
                if trajectory.snapshot_status is not None
                else None
            ),
            "first_user_message_source": (
                trajectory.first_user_message_source.value
                if trajectory.first_user_message_source
                else None
            ),
            "messages": self._redacted_messages(trajectory),
            "user_reply_guard_events": [
                event.model_dump(mode="json") for event in trajectory.user_reply_guard_events
            ],
        }
        if trajectory.simulation_steps is not None:
            traj_data["simulation_steps"] = trajectory.simulation_steps
        if trajectory.environment_errors is not None:
            traj_data["environment_errors"] = trajectory.environment_errors
        if trajectory.context_note_events:
            traj_data["context_note_events"] = [
                event.model_dump(mode="json") for event in trajectory.context_note_events
            ]

        with open(self.output_dir / TRAJECTORY_FILENAME, "w") as f:
            yaml.dump(traj_data, f, default_flow_style=False, allow_unicode=True, sort_keys=False)
        self._note_rewritten(TRAJECTORY_FILENAME)

    def _redacted_messages(self, trajectory: Trajectory) -> list[dict[str, Any]]:
        """The message trace as it goes to disk, arguments through the policy.

        The policy runs over the dumped mapping, never over the model: the run
        still holds this trajectory, and the grader has already read it.
        """
        dumped = [message.model_dump(mode="json") for message in trajectory.messages]
        for message in dumped:
            for call in message.get("tool_calls") or []:
                call["arguments"] = self.redaction.redact_mapping(call["arguments"])
        return dumped

    def write_tool_log(self, trajectory: Trajectory):
        """Write tool_log.yaml — the trial's tool-call record, in ``sequence`` order.

        A sidecar rather than a key on ``trajectory.yaml``: the record repeats every
        tool's untruncated output, which the ``role: tool`` messages already carry,
        and on a tool-heavy trial that is most of the bundle. Whoever reads only the
        message trace pays nothing for it.

        A trial that called no tool writes an empty list. The file's *absence* means
        the bundle was written before the record was — a different state, kept apart
        by :func:`tolokaforge.core.output.artifacts.read_recorded_tool_log`.

        Args:
            trajectory: Trajectory object carrying the tool-call record
        """
        record = []
        for call in sorted(trajectory.tool_log, key=lambda call: call.sequence):
            dumped = call.model_dump(mode="json")
            dumped["arguments"] = self.redaction.redact_mapping(dumped["arguments"])
            record.append(dumped)

        with open(self.output_dir / TOOL_LOG_FILENAME, "w", encoding="utf-8") as f:
            yaml.dump(record, f, default_flow_style=False, allow_unicode=True, sort_keys=False)
        self._note_rewritten(TOOL_LOG_FILENAME)

    def write_env_state(self, env_state: dict[str, Any], final_state_file: StateFile | None = None):
        """Write env.yaml with final environment state, through the policy

        The snapshot is a plain mapping the adapter composed, so the same
        key-name rule reaches it — an environment that ends holding the
        credential the agent was issued names it under a key the rule reads.

        The state can be the whole world a task's database holds, written
        twice (``agent`` and the legacy ``db``), so it is streamed to disk
        (:func:`~tolokaforge.core.streaming_yaml.dump_mapping_streaming`)
        rather than handed to ``yaml.dump``, which builds a node object per
        scalar before it writes anything. Without a redacting policy the
        mapping is written as given, not copied first.

        A state delivered by reference (ADR-0069) arrives as *final_state_file*,
        the Runner's JSON file on this machine: it is copied beside
        ``env.yaml`` as :data:`FINAL_STATE_FILENAME`, checked against its
        SHA-256 and size as it is copied, and never parsed. A redacting policy
        withholds it instead — declared in the bundle's stamp, like the judge
        sidecars — because a key-name rule cannot be applied to bytes the
        engine does not read; ``env.yaml`` keeps the reference either way.

        Args:
            env_state: Final environment state dictionary
            final_state_file: The DB state as a file, for a trial the run delivers
                by reference (``compute.trial_data_delivery: mount``); ``None`` otherwise.

        Raises:
            FinalStateFileError: the file changed after it was captured.
        """
        payload = self.redaction.redact_mapping(env_state) if self._redacting else env_state
        with open(self.output_dir / ENV_FILENAME, "w") as f:
            dump_mapping_streaming(payload, f)
        self._note_rewritten(ENV_FILENAME)
        sidecar = self.output_dir / FINAL_STATE_FILENAME
        if final_state_file is None:
            # A retried trial reuses this writer; an earlier attempt's file or
            # withholding must not outlive the attempt that produced it.
            if sidecar.exists() or FINAL_STATE_FILENAME in self._omitted:
                self._discard_sidecars(FINAL_STATE_FILENAME)
        elif self._redacting:
            sidecar.unlink(missing_ok=True)
            self._note_withheld(FINAL_STATE_FILENAME)
        else:
            copy_state_file(final_state_file, sidecar)

    def write_metrics(self, trajectory: Trajectory):
        """Write metrics.yaml with performance metrics and tool usage

        Args:
            trajectory: Trajectory object containing metrics
        """
        metrics_data = trajectory.metrics.model_dump(mode="json")
        metrics_data["schema_version"] = TRIAL_BUNDLE_SCHEMA_VERSION

        # Add detailed tool usage breakdown from tool_log
        # Field names match ToolUsage model: tool_name, call_count, success_count,
        # error_count, total_duration_s — so analysis tooling can model_validate()
        # the metrics.yaml round-trip.
        tool_usage: dict[str, dict[str, float | int]] = {}
        for call in trajectory.tool_log:
            if call.tool_name not in tool_usage:
                tool_usage[call.tool_name] = {
                    "call_count": 0,
                    "success_count": 0,
                    "error_count": 0,
                    "total_duration_s": 0.0,
                }

            tool_usage[call.tool_name]["call_count"] += 1
            tool_usage[call.tool_name]["total_duration_s"] += call.latency_seconds
            if call.status is ToolExecutionStatus.SUCCESS:
                tool_usage[call.tool_name]["success_count"] += 1
            else:
                tool_usage[call.tool_name]["error_count"] += 1

        # Convert to sorted list matching ToolUsage schema
        metrics_data["tool_usage"] = [
            {"tool_name": name, **stats} for name, stats in sorted(tool_usage.items())
        ]

        if self._redacting:
            metrics_data["redaction"] = self._stamp().model_dump(mode="json")

        with open(self.output_dir / METRICS_FILENAME, "w") as f:
            yaml.dump(
                metrics_data, f, default_flow_style=False, allow_unicode=True, sort_keys=False
            )

    def write_grade(self, grade: Grade):
        """Write grade.yaml with grading results, through the policy (+ sidecars).

        The verdict carries mappings the run did not compose: ``state_diff`` is the
        environment rows the runner diffed and ``custom_checks_details[].details``
        whatever a pack's check recorded, so the same key-name rule reaches them.
        The judge's prose — ``reasons`` and each criterion's justification — quotes
        values under no key at all and is left as written (#1157).

        ``grade.yaml`` carries the per-criterion breakdown, the ``judge_status``,
        and the judge's token usage / cost (``judge_usage``) so a reviewer sees
        the full verdict in one scannable file. The judge's message transcript —
        often kilobytes of tool calls and inspection — is split into a sibling
        ``judge_trajectory.yaml`` (mirroring the ``trajectory.yaml`` /
        ``prompts.yaml`` split), so it never bloats the grade file. Both judge
        sidecars are withheld under a redacting policy, which is what the *grade
        handed here* determines — the replay path grades a bundle with a grade
        object of its own, so a stamp read off the trajectory would name the
        wrong files. See docs/OUTPUT_FORMAT.md.

        Args:
            grade: Grade object with scores, reasons, judge usage / transcript
        """
        # Keep the transcript and the judge's structured inputs out of grade.yaml;
        # each lands in its own sidecar.
        grade_payload = self.redaction.redact_mapping(
            grade.model_dump(
                mode="json", exclude={"judge_transcript", "judge_inputs", "state_snapshots"}
            )
        )
        with open(self.output_dir / GRADE_FILENAME, "w") as f:
            yaml.dump(
                grade_payload,
                f,
                default_flow_style=False,
                allow_unicode=True,
                sort_keys=False,
            )
        self._note_rewritten(GRADE_FILENAME)
        self._write_grading_state_snapshots(grade.state_snapshots)

        # Sidecar: the judge's own message transcript, only when a judge ran and
        # captured a non-empty one. Absent file ⇒ either no judge transcript for
        # this trial, or a redacting policy withheld it; ``metrics.yaml``'s
        # redaction stamp is the discriminator, and names it under ``omitted``.
        # Gate on truthiness, not ``is not None`` — an empty transcript is not
        # worth a sidecar.
        if grade.judge_transcript:
            self._write_judge_sidecar(
                JUDGE_TRAJECTORY_FILENAME, {"messages": grade.judge_transcript}
            )

        # Sidecar: the judge's non-derivable run() inputs (state-diff string +
        # read-tool surface), only when a judge ran. Absent file ⇒ no judge inputs
        # recorded for this trial, or a redacting policy withheld it — same
        # discriminator. Kept out of grade.yaml (the diff can be large); replay
        # reconstructs the judge's opening message from it.
        if grade.judge_inputs:
            self._write_judge_sidecar(
                JUDGE_INPUTS_FILENAME, grade.judge_inputs.model_dump(mode="json")
            )

    def _write_grading_state_snapshots(self, snapshots: GradingStateSnapshots | None) -> None:
        """Write the grader's state snapshots sidecar, or take an older one away.

        Regrading the same directory must not leave evidence from an older grade.
        """
        if snapshots is None:
            self._discard_sidecars(GRADING_STATE_SNAPSHOTS_FILENAME)
            return
        payload = self.redaction.redact_mapping(snapshots.model_dump(mode="json"))
        with open(self.output_dir / GRADING_STATE_SNAPSHOTS_FILENAME, "w") as f:
            yaml.safe_dump(payload, f, allow_unicode=True, sort_keys=False)
        self._note_rewritten(GRADING_STATE_SNAPSHOTS_FILENAME)

    def _discard_sidecars(self, *names: str) -> None:
        """Remove files an earlier write left here, from disk and from the stamp.

        Writers are cached per trial directory for the whole run, so a retried
        trial reuses the writer that recorded the earlier attempt's files;
        a stamp still naming a file the bundle no longer holds is one a reader
        cannot check.
        """
        for name in names:
            (self.output_dir / name).unlink(missing_ok=True)
            self._rewritten.discard(name)
            self._omitted.discard(name)
        if self._redacting:
            self._declare_or_discard()

    def _write_judge_sidecar(self, filename: str, payload: dict[str, Any]) -> None:
        """Write a judge sidecar, or withhold it and declare that instead.

        Both sidecars render the agent's arguments into prose — the transcript
        quotes the calls, ``state_diff_text`` the values — which a key-name rule
        cannot reach, so a redacting policy suppresses them whole.
        """
        if self._redacting:
            self._note_withheld(filename)
            return
        with open(self.output_dir / filename, "w") as f:
            yaml.dump(payload, f, default_flow_style=False, allow_unicode=True, sort_keys=False)

    def write_logs(self, logger: StructuredLogger):
        """Write logs.yaml from structured logger, through the policy

        A record's context is sanitised where it is logged, but that walk reads
        top-level keys only, and production code logs mapping-valued context —
        a tool call's arguments, a golden action's kwargs — so a credential one
        level down reaches the bundle unless the policy runs here too. A record's
        ``message`` is prose and is left as written (#1157).

        Args:
            logger: StructuredLogger instance with collected logs
        """
        logger.save_to_file(self.output_dir / LOGS_FILENAME, self.redaction)
        self._note_rewritten(LOGS_FILENAME)

    def write_tools_schemas(self, schemas: list[dict[str, Any]]):
        """Write tools_schemas.yaml — the trial's declared tool surface, through the policy

        A tool schema is a mapping the same key-name rule reaches: a declared
        default, an example, or a header a task pack pins can name a credential.

        Args:
            schemas: The post-policy tool list — what the provider was handed.
                Overwritten unconditionally; the orchestrator creates the trial
                directory fresh, so there is no stale-write concern.
        """
        redacted = [self.redaction.redact_mapping(schema) for schema in schemas]
        with open(self.output_dir / TOOLS_SCHEMAS_FILENAME, "w", encoding="utf-8") as f:
            yaml.safe_dump(
                redacted,
                f,
                sort_keys=True,
                allow_unicode=True,
                default_flow_style=False,
            )
        self._note_rewritten(TOOLS_SCHEMAS_FILENAME)

    def write_all(
        self,
        trajectory: Trajectory,
        task_config: dict[str, Any],
        env_state: dict[str, Any],
        logger: StructuredLogger,
        final_state_file: StateFile | None = None,
    ):
        """Write all output files at once

        Convenience method to write all files in one call.

        Args:
            trajectory: Trajectory object
            task_config: Task configuration dictionary
            env_state: Final environment state
            logger: StructuredLogger instance
            final_state_file: The DB state as a file (ADR-0069), see
                :meth:`write_env_state`
        """
        self.write_task_info(task_config)
        self.write_trajectory(trajectory)
        self.write_tool_log(trajectory)
        self.write_env_state(env_state, final_state_file)
        self.write_metrics(trajectory)

        if trajectory.grade:
            self.write_grade(trajectory.grade)
        else:
            self._discard_sidecars(GRADE_FILENAME, JUDGE_TRAJECTORY_FILENAME, JUDGE_INPUTS_FILENAME)
            self._write_grading_state_snapshots(trajectory.grading_state_snapshots)

        self.write_logs(logger)
