"""A trial carried past a full context window by the model's own note.

Most tests drive a whole trial against :class:`_WindowedModel`, which counts what it
is sent and refuses what does not fit the way a real call does: with litellm's error
wrapped by the client. A fake that raised the bare error would pass on a loop that
never recognises the real one.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import litellm
import pytest
import yaml

from tolokaforge.core.llm import build_capabilities
from tolokaforge.core.llm.capabilities import ModelCapabilities
from tolokaforge.core.llm.client import (
    BuiltinUserSimulator,
    GenerationResult,
    LLMClient,
    is_context_window_exception,
)
from tolokaforge.core.llm.context_note import ContextNote
from tolokaforge.core.llm.presets import (
    resolve_context_controls,
    set_overlay_path,
    validate_overlay_file,
)
from tolokaforge.core.llm.reasoning import ReasoningBlock, StructuredReasoning
from tolokaforge.core.llm.usage import Usage
from tolokaforge.core.loop import TerminationDecision, classify_loop_error
from tolokaforge.core.models import (
    ContextRestart,
    Message,
    MessageRole,
    ModelConfig,
    TerminationReason,
    ToolCall,
    Trajectory,
    TrialStatus,
)
from tolokaforge.core.output.artifacts import FileArtifactWriter
from tolokaforge.core.run_display_events import LLMCallObservation
from tolokaforge.core.runner import TrialRunner
from tolokaforge.tools.registry import Tool, ToolExecutor, ToolPolicy, ToolRegistry, ToolResult

pytestmark = pytest.mark.unit

WINDOW = 10_000
WATERMARK = 2_000
NOTE = ContextNote(request="WRITE A NOTE", resume="RESTARTED <note>{note}</note> GO ON")

Reply = GenerationResult | Exception | Callable[[], GenerationResult]


def _bad_request(text: str) -> litellm.BadRequestError:
    return litellm.BadRequestError(message=text, model="some-model", llm_provider="openrouter")


def _overflow(provider_error: Exception | None = None) -> RuntimeError:
    """The error as ``LLMClient`` raises it: the provider's, one ``__cause__`` down.

    By default the shape litellm gives it behind OpenRouter, a plain bad request.
    """
    try:
        raise RuntimeError("LLM API call failed") from (
            provider_error or _bad_request("This endpoint's maximum context length is 10000 tokens")
        )
    except RuntimeError as wrapped:
        return wrapped


class _WindowedModel:
    """Counts one token per character sent and refuses a request over :data:`WINDOW`."""

    def __init__(
        self, *turns: Reply, notes: list[Reply] | None = None, note: ContextNote | None = NOTE
    ):
        self._turns = list(turns)
        self._notes = notes if notes is not None else [_says("the note")]
        self.requests: list[list[Message]] = []
        self.note_requests: list[list[Message]] = []
        self.offers: list[tuple[str, list[dict[str, Any]]]] = []
        self.capabilities = ModelCapabilities(
            max_context_tokens=WINDOW, context_watermark=WATERMARK, context_note=note
        )

    def generate(
        self,
        system: str,
        messages: list[Message],
        tools: list[dict[str, Any]],
        tool_choice: str = "auto",
        observation: LLMCallObservation | None = None,
    ) -> GenerationResult:
        asked_for_note = messages[-1].content == NOTE.request
        self.offers.append((tool_choice, tools))
        if asked_for_note:
            self.note_requests.append(list(messages))
        else:
            self.requests.append(list(messages))
        size = len(system) + sum(len(message.content) for message in messages)
        if size > WINDOW:
            raise _overflow()
        reply = (self._notes if asked_for_note else self._turns).pop(0)
        if isinstance(reply, Exception):
            raise reply
        result = reply() if callable(reply) else reply
        result.usage = Usage(prompt_tokens=size, completion_tokens=1)
        return result

    def classify_loop_error(self, exc: Exception) -> TerminationDecision:
        return classify_loop_error(exc, ())

    def sanitize_tools_for_execution(self, tools: list[dict]) -> dict[str, dict]:
        return {}


def _says(text: str, finish_reason: str = "stop") -> GenerationResult:
    return GenerationResult(text=text, tool_calls=[], finish_reason=finish_reason)


def _reads(size: int, text: str = "") -> GenerationResult:
    return GenerationResult(
        text=text,
        tool_calls=[ToolCall(id=f"read-{size}", name="read", arguments={"size": size})],
        finish_reason="tool_calls",
    )


class _ReadTool(Tool):
    """Returns as many characters as it is asked for, and counts its calls."""

    def __init__(self) -> None:
        super().__init__(name="read", description="Read", policy=ToolPolicy(timeout_s=5.0))
        self.calls = 0

    def get_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": "read",
                "description": "Read",
                "parameters": {"type": "object", "properties": {"size": {"type": "integer"}}},
            },
        }

    def execute(self, size: int) -> ToolResult:
        self.calls += 1
        return ToolResult(success=True, output="x" * size)


def _run(
    model: _WindowedModel,
    *,
    request: str = "THE REQUEST",
    user: list[str] | None = None,
    simulator: BuiltinUserSimulator | None = None,
) -> tuple[Trajectory, _ReadTool]:
    """One whole trial: the agent alone, or with a user who says *user* in turn."""
    if user is not None:
        simulator = BuiltinUserSimulator(
            mode="scripted", scripted_flow=[{"user": line} for line in user]
        )
    tool = _ReadTool()
    registry = ToolRegistry()
    registry.register(tool)
    runner = TrialRunner(
        task_id="long",
        trial_index=0,
        agent_client=model,
        user_simulator=simulator,
        tool_executor=ToolExecutor(registry),
        tool_schemas=[tool.get_schema()],
        max_turns=12,
        interaction_mode="conversational" if simulator else "agent_only",
    )
    return runner.run("SYSTEM", request), tool


def _contents(messages: list[Message]) -> list[str]:
    return [message.content for message in messages]


# ---------------------------------------------------------------------------
# The window fills up gradually
# ---------------------------------------------------------------------------


def test_the_trial_restarts_from_the_request_and_the_note_and_finishes() -> None:
    model = _WindowedModel(_reads(8_500), _reads(10), _says("FINAL"))

    trajectory, _ = _run(model)

    assert trajectory.termination_reason is TerminationReason.AGENT_DONE
    assert trajectory.status is TrialStatus.COMPLETED
    assert _contents(model.requests[2]) == ["THE REQUEST", "RESTARTED <note>the note</note> GO ON"]
    assert _final_reply(trajectory) == "FINAL"


def _final_reply(trajectory: Trajectory) -> str:
    return [m.content for m in trajectory.messages if m.role is MessageRole.ASSISTANT][-1]


def test_the_note_is_asked_for_in_the_conversation_the_model_has_read() -> None:
    """Every message it was sent before, tool results at full length, and its tools: the
    request differs from the last turn's only at the end, so a cached prefix still holds."""
    model = _WindowedModel(_reads(8_500), _reads(10), _says("FINAL"))

    _run(model)

    (conversation,) = model.note_requests
    last_turn = model.requests[1]
    assert conversation[: len(last_turn)] == last_turn
    assert "x" * 8_500 in _contents(conversation)
    assert conversation[-1].role is MessageRole.USER
    assert all(offer == model.offers[0] for offer in model.offers)


def test_the_record_keeps_the_conversation_and_holds_the_note_beside_it() -> None:
    model = _WindowedModel(_reads(8_500), _reads(10), _says("FINAL"))

    trajectory, _ = _run(model)

    assert "x" * 8_500 in _contents(trajectory.messages)
    assert not any("the note" in content for content in _contents(trajectory.messages))
    (event,) = trajectory.context_note_events
    assert (event.note, event.cause) == ("the note", ContextRestart.WATERMARK)
    assert (event.truncated, event.withheld_tool_call_ids) == (False, [])
    marker = trajectory.messages[event.message_index]
    assert marker.role is MessageRole.SYSTEM
    assert "Context restarted from the model's own note" in marker.content


def test_the_note_is_billed_to_the_trial() -> None:
    trajectory, _ = _run(_WindowedModel(_reads(8_500), _reads(10), _says("FINAL")))

    assert trajectory.metrics.api_calls == 4


def test_a_trial_that_never_fills_its_window_is_untouched() -> None:
    model = _WindowedModel(_reads(10), _says("FINAL"))

    trajectory, _ = _run(model)

    assert model.note_requests == []
    assert trajectory.context_note_events == []


def test_braces_in_a_note_reach_the_model_as_written() -> None:
    model = _WindowedModel(
        _reads(8_500), _reads(10), _says("FINAL"), notes=[_says('{"id": "{note}"}')]
    )

    _run(model)

    assert model.requests[2][1].content == 'RESTARTED <note>{"id": "{note}"}</note> GO ON'


def test_a_note_cut_at_the_output_limit_is_used_and_marked() -> None:
    model = _WindowedModel(
        _reads(8_500), _reads(10), _says("FINAL"), notes=[_says("half a no", "length")]
    )

    trajectory, _ = _run(model)

    (event,) = trajectory.context_note_events
    assert (event.note, event.truncated) == ("half a no", True)


# ---------------------------------------------------------------------------
# One step jumps over the limit
# ---------------------------------------------------------------------------


def test_results_that_do_not_fit_are_withheld_and_the_trial_goes_on() -> None:
    model = _WindowedModel(_reads(5_000), _reads(6_000), _says("FINAL"))

    trajectory, tool = _run(model)

    assert _final_reply(trajectory) == "FINAL"
    (conversation,) = model.note_requests
    assert "x" * 5_000 in _contents(conversation)
    assert "did not fit in your context window" in conversation[-2].content
    (event,) = trajectory.context_note_events
    assert (event.cause, event.withheld_tool_call_ids) == (ContextRestart.OVERFLOW, ["read-6000"])
    assert "x" * 6_000 in _contents(trajectory.messages)
    assert "not shown the results" in trajectory.messages[event.message_index].content
    assert tool.calls == 2


def test_short_results_of_the_same_step_stay_in_front_of_the_model() -> None:
    """One of them may be the id of a record the step created."""
    both = GenerationResult(
        text="",
        tool_calls=[
            ToolCall(id="long", name="read", arguments={"size": 6_000}),
            ToolCall(id="short", name="read", arguments={"size": 20}),
        ],
    )
    model = _WindowedModel(_reads(5_000), both, _says("FINAL"))

    trajectory, _ = _run(model)

    long_result, short_result = model.note_requests[0][-3:-1]
    assert "did not fit in your context window" in long_result.content
    assert short_result.content == "x" * 20
    (event,) = trajectory.context_note_events
    assert event.withheld_tool_call_ids == ["long"]


def test_everything_before_the_withheld_results_is_sent_as_it_was() -> None:
    """A route that signs its reasoning refuses a history edited before the signature."""
    thought = StructuredReasoning(
        blocks=(ReasoningBlock(type="thinking", text="hm", signature="sig"),)
    )

    def thinks_and_reads() -> GenerationResult:
        result = _reads(6_000, text="reading")
        result.reasoning = thought
        return result

    model = _WindowedModel(_reads(5_000), thinks_and_reads, _says("FINAL"))

    _run(model)

    refused, asked = model.requests[2], model.note_requests[0]
    assert asked[: len(refused) - 1] == refused[:-1]
    assert asked[len(refused) - 2].reasoning == thought


def test_a_request_for_the_note_that_does_not_fit_is_repeated_without_the_last_results() -> None:
    model = _WindowedModel(_reads(8_100), _reads(5_000), _says("FINAL"))

    trajectory, _ = _run(model)

    assert len(model.note_requests) == 2
    (event,) = trajectory.context_note_events
    assert (event.cause, event.withheld_tool_call_ids) == (ContextRestart.WATERMARK, ["read-5000"])
    assert _final_reply(trajectory) == "FINAL"


# ---------------------------------------------------------------------------
# The window fills up again
# ---------------------------------------------------------------------------


def test_with_its_note_spent_the_trial_uses_the_whole_window_and_then_fails() -> None:
    model = _WindowedModel(_reads(8_500), _reads(10), _reads(9_000), _reads(500), _reads(5_000))

    trajectory, tool = _run(model)

    assert trajectory.termination_reason is TerminationReason.CONTEXT_WINDOW_EXCEEDED
    assert trajectory.status is TrialStatus.FAILED
    assert len(model.note_requests) == len(trajectory.context_note_events) == 1
    assert tool.calls == 5


def test_a_preset_may_allow_more_than_one_note() -> None:
    model = _WindowedModel(
        _reads(8_500),
        _reads(10),
        _reads(8_600),
        _reads(10),
        _says("FINAL"),
        notes=[_says("first"), _says("second")],
        note=ContextNote(NOTE.request, NOTE.resume, max_notes=2),
    )

    trajectory, _ = _run(model)

    assert [event.note for event in trajectory.context_note_events] == ["first", "second"]
    assert _contents(model.requests[-1]) == [
        "THE REQUEST",
        "RESTARTED <note>second</note> GO ON",
    ]


def test_a_provider_error_right_after_a_restart_does_not_cost_a_second_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The last prompt size on record is still the full conversation's then."""
    monkeypatch.setattr("tolokaforge.core.loop.time.sleep", lambda _seconds: None)
    model = _WindowedModel(
        _reads(8_500),
        _reads(10),
        RuntimeError("LLM API call failed: 503"),
        _says("FINAL"),
        notes=[_says("first"), _says("second")],
        note=ContextNote(NOTE.request, NOTE.resume, max_notes=2),
    )

    trajectory, _ = _run(model)

    assert [event.note for event in trajectory.context_note_events] == ["first"]
    assert _final_reply(trajectory) == "FINAL"


def test_a_provider_error_while_asking_does_not_spend_the_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("tolokaforge.core.loop.time.sleep", lambda _seconds: None)
    model = _WindowedModel(
        _reads(8_500),
        _reads(10),
        _says("FINAL"),
        notes=[RuntimeError("LLM API call failed: 503"), _says("the note")],
    )

    trajectory, _ = _run(model)

    assert [event.note for event in trajectory.context_note_events] == ["the note"]
    assert _final_reply(trajectory) == "FINAL"


# ---------------------------------------------------------------------------
# The model answers with something else
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer", [_reads(7, text="let me check"), _says("")], ids=["call", "empty"]
)
def test_an_answer_that_is_no_note_is_asked_for_again(answer: GenerationResult) -> None:
    model = _WindowedModel(
        _reads(8_500), _reads(10), _says("FINAL"), notes=[answer, _says("the note")]
    )

    trajectory, tool = _run(model)

    assert len(model.note_requests) == 2
    assert tool.calls == 2
    assert [event.note for event in trajectory.context_note_events] == ["the note"]


def test_a_model_that_writes_no_note_below_the_limit_goes_on_as_it_was() -> None:
    """There is room left, and the same trial would finish without the setting."""
    model = _WindowedModel(_reads(8_500), _reads(10), _says("FINAL"), notes=[_reads(7), _reads(7)])

    trajectory, _ = _run(model)

    assert trajectory.termination_reason is TerminationReason.AGENT_DONE
    assert "x" * 8_500 in _contents(model.requests[-1])
    (event,) = trajectory.context_note_events
    assert event.note is None
    assert "wrote none" in trajectory.messages[event.message_index].content


def test_a_model_that_writes_no_note_over_the_limit_fails() -> None:
    model = _WindowedModel(_reads(5_000), _reads(6_000), notes=[_reads(7), _reads(7)])

    trajectory, _ = _run(model)

    assert trajectory.termination_reason is TerminationReason.CONTEXT_WINDOW_EXCEEDED
    assert trajectory.status is TrialStatus.FAILED
    assert "asked twice for a note" in trajectory.messages[-1].content


def test_a_first_request_that_does_not_fit_is_not_the_agents_failure() -> None:
    """The task's opening or an output limit larger than the window: a fault of the set-up."""
    model = _WindowedModel()

    trajectory, _ = _run(model, request="y" * (WINDOW + 1))

    assert trajectory.status is TrialStatus.ERROR
    assert trajectory.termination_reason is not TerminationReason.CONTEXT_WINDOW_EXCEEDED
    assert model.note_requests == []


# ---------------------------------------------------------------------------
# A user who talks back
# ---------------------------------------------------------------------------


def test_the_message_the_model_has_not_answered_follows_the_note_word_for_word() -> None:
    model = _WindowedModel(_reads(8_500), _says("Order 7?"), _says("Done"), _says("Bye"))

    _run(model, user=["No, order 9.", "###STOP###"])

    assert _contents(model.requests[2]) == [
        "THE REQUEST",
        "RESTARTED <note>the note</note> GO ON",
        "No, order 9.",
    ]


def test_a_user_message_that_does_not_fit_is_left_out_of_the_ask_only() -> None:
    model = _WindowedModel(_reads(5_000), _says("Anything else?"), _says("Done"))

    _run(model, user=["z" * 6_000, "###STOP###"])

    (conversation,) = model.note_requests
    assert "z" * 6_000 not in _contents(conversation)
    assert model.requests[-1][-1].content == "z" * 6_000


def test_an_overflow_of_the_user_simulator_is_not_the_agents_failure() -> None:
    def overflowing_user(*_args: Any, **_kwargs: Any) -> Any:
        raise _overflow()

    simulator = BuiltinUserSimulator(mode="scripted", scripted_flow=[{"default": "Hm."}])
    with patch.object(BuiltinUserSimulator, "reply", overflowing_user):
        trajectory, _ = _run(_WindowedModel(_says("Hello")), simulator=simulator)

    assert trajectory.termination_reason is not TerminationReason.CONTEXT_WINDOW_EXCEEDED
    assert trajectory.status is TrialStatus.ERROR


# ---------------------------------------------------------------------------
# A real call's overflow
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "refusal",
    [
        litellm.ContextWindowExceededError("too long", "gpt-5.5", "openai"),
        _bad_request("This endpoint's maximum context length is 1048576 tokens. However, ..."),
        _bad_request("prompt is too long: 1000321 tokens > 1000000 maximum"),
        _bad_request("Your input exceeds the context window of this model."),
        _bad_request("The input token count (1055001) exceeds the maximum number of tokens"),
        _bad_request("litellm.ContextWindowExceededError: litellm.BadRequestError: ..."),
        _bad_request("input length and `max_tokens` exceed context limit: 199000 + 8000 > 200000"),
    ],
    ids=["typed", "openrouter", "anthropic", "openai", "gemini", "gateway", "with output"],
)
def test_the_client_asks_once_and_its_error_is_recognised(
    monkeypatch: pytest.MonkeyPatch, refusal: Exception
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-sk-window")
    client = LLMClient(ModelConfig(provider="openrouter", name="openai/gpt-5.5"))

    with (
        patch("tolokaforge.core.llm.client.completion", side_effect=refusal) as completion,
        pytest.raises(RuntimeError) as raised,
    ):
        client.generate("s", [Message(role=MessageRole.USER, content="hi")], [])

    assert completion.call_count == 1
    assert is_context_window_exception(raised.value)


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("API: prompt is too long"),
        _overflow(_bad_request("tools.0.name: String should match pattern")),
        _overflow(
            litellm.InternalServerError("maximum context length", "openrouter", "some-model")
        ),
    ],
    ids=["no status", "another bad request", "a server error"],
)
def test_other_errors_are_not_taken_for_an_overflow(error: Exception) -> None:
    assert not is_context_window_exception(error)


def test_without_a_note_an_overflow_ends_the_trial_as_what_it_is() -> None:
    model = _WindowedModel(_reads(5_000), _reads(6_000), note=None)
    model.capabilities = ModelCapabilities()

    trajectory, _ = _run(model)

    assert trajectory.termination_reason is TerminationReason.CONTEXT_WINDOW_EXCEEDED
    assert trajectory.status is TrialStatus.FAILED


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


@pytest.fixture
def overlay(tmp_path: Path):
    def load(block: dict[str, Any]) -> None:
        path = tmp_path / "presets.yaml"
        path.write_text(yaml.safe_dump({"default": block}))
        set_overlay_path(str(path))

    yield load
    set_overlay_path(None)


def _full(note: object) -> dict[str, Any]:
    return {"max_context_tokens": 1_000, "context_watermark": 100, "context_note": note}


def test_an_overlay_turns_the_note_on_with_the_default_texts(overlay) -> None:
    overlay(_full({}))

    caps = build_capabilities("some/model", "openrouter")

    assert caps.context_note == ContextNote()
    assert caps.context_note.max_notes == 1


def test_no_bundled_preset_asks_for_a_note() -> None:
    for model in ("moonshotai/kimi-k3", "anthropic/claude-opus-4.7", "some/model"):
        assert build_capabilities(model, "openrouter").context_note is None


@pytest.mark.parametrize(
    ("note", "complaint"),
    [
        ("yes", "must be a mapping"),
        ({"requst": "x"}, "did you mean 'request'"),
        ({"request": "  "}, "non-empty string"),
        ({"resume": "no place for it"}, "exactly once"),
        ({"resume": "{note} {note}"}, "exactly once"),
        ({"max_notes": 0}, "not a positive integer"),
        ({"max_notes": True}, "not a positive integer"),
    ],
)
def test_a_wrong_setting_is_refused_before_a_run_starts(
    tmp_path: Path, note: object, complaint: str
) -> None:
    path = tmp_path / "presets.yaml"
    path.write_text(yaml.safe_dump({"presets": {"mine": {"match": ["mine/*"], **_full(note)}}}))

    with pytest.raises(ValueError, match=complaint):
        validate_overlay_file(str(path))


def test_a_preset_keeps_its_recap_when_it_says_so(tmp_path: Path) -> None:
    path = tmp_path / "presets.yaml"
    kimi = {"match": ["moonshotai/kimi-k3*"], "context_note": None}
    path.write_text(yaml.safe_dump({"default": _full({}), "presets": {"moonshot_kimi_k3": kimi}}))
    set_overlay_path(str(path))
    try:
        assert build_capabilities("moonshotai/kimi-k3", "openrouter").context_note is None
        assert build_capabilities("some/model", "openrouter").context_note == ContextNote()
    finally:
        set_overlay_path(None)


def test_a_note_without_a_window_to_fill_is_refused(overlay) -> None:
    overlay({"context_note": {}})

    with pytest.raises(ValueError, match="needs max_context_tokens and context_watermark"):
        build_capabilities("some/model", "openrouter")


def test_the_resolved_block_records_what_the_model_was_told(overlay) -> None:
    overlay(_full({"max_notes": 2}))

    controls = resolve_context_controls(build_capabilities("some/model", "openrouter"))

    assert (controls["max_context_tokens"], controls["context_watermark"]) == (1_000, 100)
    assert controls["context_note"] == {
        "request": ContextNote().request,
        "resume": ContextNote().resume,
        "max_notes": 2,
    }


def test_the_trajectory_file_holds_the_note(tmp_path: Path) -> None:
    trajectory, _ = _run(_WindowedModel(_reads(8_500), _reads(10), _says("FINAL")))

    FileArtifactWriter().write_trajectory(tmp_path, trajectory)

    raw = yaml.safe_load((tmp_path / "trajectory.yaml").read_text())
    (event,) = raw["context_note_events"]
    assert (event["note"], event["cause"]) == ("the note", "watermark")
