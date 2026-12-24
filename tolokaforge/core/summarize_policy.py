"""Context-window summarize + handoff seam.

A long-running trial's wire message history grows until it approaches the
provider's max input tokens. :class:`~tolokaforge.core.loop.ToolCallingLoop`
consults its :class:`SummarizePolicy` before every generation once the
capability is armed (``ModelCapabilities.max_context_tokens`` and
``context_watermark`` both set on the preset). When the previous
generation's ``prompt_tokens + context_watermark >= max_context_tokens``,
the loop asks the policy to produce a natural-language recap of the recorded
history and replaces the wire message list with ``[first_user_message,
Message(USER, content=recap)]``. The recorded ``Trajectory.messages`` list
keeps the full pre-summarize view so the grader's timeline builder is
unaffected.

The default implementation :class:`LLMSummarizer` reuses the trial's own
:class:`~tolokaforge.core.llm.client.LLMClient` — the same reasoning model
that produced the history summarizes it, which is the strongest available
signal at zero extra provider onboarding. The summarize ``generate`` call is
billed through the supplied :class:`~tolokaforge.core.loop.MetricsSink` so
its cost lands in the trial's :class:`~tolokaforge.core.models.Metrics`
alongside the agent's turns.

An empty recap raises :class:`SummarizerFailedError`. The loop maps that,
and every uncaught
:class:`~litellm.exceptions.ContextWindowExceededError` from the summarize
call itself, to
:attr:`~tolokaforge.core.models.TerminationReason.CONTEXT_WINDOW_EXCEEDED`.
Summarize is one attempt: the loop does not summarize the summary.

A preset that declares a :class:`~tolokaforge.core.llm.context_note.ContextNote`
hands over differently: :class:`ContextNoteTaker` asks the model for a note in the
conversation that is about to go, with the tools it already has, and the loop
restarts from the opening messages plus that note.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from tolokaforge.core.llm.client import GenerationResult, is_context_window_exception
from tolokaforge.core.llm.context_note import ContextNote
from tolokaforge.core.models import Message, MessageRole

__all__ = [
    "AskInConversation",
    "ContextNoteTaker",
    "LLMSummarizer",
    "NoSummarize",
    "NoteAnswer",
    "SummarizePolicy",
    "SummarizerFailedError",
    "unanswered_user_message",
]


_SUMMARIZE_SYSTEM_PROMPT = (
    "You are a summarizer. Compress the conversation below into a concise "
    "natural-language recap so a fresh agent instance can continue from where "
    "the previous one left off. Preserve: the original task, key facts "
    "discovered, decisions made, current in-progress state, and open questions. "
    "Do NOT include chit-chat or reasoning. Output the recap as prose, not JSON."
)

_TOOL_RESULT_HEAD_CHARS = 2048


class SummarizerFailedError(RuntimeError):
    """The summarize policy could not produce a recap.

    Raised on an empty ``result.text`` from the summarize generation.
    The loop maps this to :attr:`TerminationReason.CONTEXT_WINDOW_EXCEEDED`.
    """


class _SummarizeClient(Protocol):
    """The generate seam :class:`LLMSummarizer` needs.

    Structurally satisfied by :class:`~tolokaforge.core.llm.client.LLMClient`.
    Kept narrow so tests can script the summarize call without stubbing the
    full LLM client surface.
    """

    def generate(
        self,
        system: str | None = None,
        messages: list[Message] | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | None = None,
    ) -> GenerationResult: ...


class _SummarizeMetricsSink(Protocol):
    """The subset of :class:`~tolokaforge.core.loop.MetricsSink` the summarizer bills."""

    def record_generation(self, result: GenerationResult) -> None: ...


class SummarizePolicy(Protocol):
    """Produces a natural-language recap of a recorded message history.

    The loop passes the effective system prompt and the conversation the agent
    was last sent, an earlier restart's recap included. The returned string
    lands on the wire right after the user's first message, which the wire keeps
    together with the agent's opening line ahead of it, if the task declared one.
    """

    def summarize(self, system_prompt: str, messages: list[Message]) -> str: ...


class NoSummarize:
    """No-op :class:`SummarizePolicy`.

    Returns an empty string, which the loop treats as summarize-failed. Used
    by presets that declare the capability but hold no summarizer, and as the
    engine-side default whenever the runner opts out.
    """

    def summarize(self, system_prompt: str, messages: list[Message]) -> str:
        return ""


class LLMSummarizer:
    """Summarizes a recorded history via the trial's own LLM client.

    The summarize ``generate`` is the largest single call an opted-in trial
    can make (it ships the full pre-summarize history), so ``metrics`` is
    required rather than optional: silently omitting the recording would
    under-report cost. ``max_output_tokens`` caps the recap length so the
    handoff message stays bounded even if the model would otherwise ramble.
    """

    def __init__(
        self,
        client: _SummarizeClient,
        metrics: _SummarizeMetricsSink,
        *,
        max_output_tokens: int = 4096,
    ) -> None:
        self._client = client
        self._metrics = metrics
        self._max_output_tokens = max_output_tokens

    def summarize(self, system_prompt: str, messages: list[Message]) -> str:
        rendered = _render_history(system_prompt, messages)
        recap_prompt = (
            "Produce the recap the summarize-system-prompt describes. The "
            "conversation to summarize follows.\n\n"
            f"{rendered}"
        )
        result = self._client.generate(
            system=_SUMMARIZE_SYSTEM_PROMPT,
            messages=[Message(role=MessageRole.USER, content=recap_prompt)],
            tools=[],
            tool_choice="none",
        )
        self._metrics.record_generation(result)
        text = result.text.strip()
        if not text:
            raise SummarizerFailedError(
                "summarize policy returned an empty recap; no handoff message to splice"
            )
        return text


AskInConversation = Callable[[list[Message]], GenerationResult]
"""One billed call of the trial's own model, with its tools, on these messages."""

_ASKS_FOR_A_NOTE = 2

_READABLE_RESULT_CHARS = 2_000
"""A tool result up to this long is left in place when longer ones are withheld."""

_WITHHELD_TOOL_RESULT = (
    "[This call was executed, but its result did not fit in your context window and is not "
    "shown. If the call only read something, make it again when you need it. If it may have "
    "changed something, the change is made: check before you repeat it.]"
)


@dataclass(frozen=True)
class NoteAnswer:
    """What the model answered when it was asked for a note."""

    note: str | None
    """``None`` when neither answer was a note."""

    truncated: bool
    withheld_tool_call_ids: tuple[str, ...]


class ContextNoteTaker:
    """Asks the model, inside its own conversation, for a note to restart from.

    The ask only adds a message at the end, so what a provider has cached of the
    conversation stays usable. An answer that calls a tool or says nothing is no note:
    its calls are not executed, and the model is asked once more.
    """

    def __init__(self, note: ContextNote, ask: AskInConversation) -> None:
        self._note = note
        self._ask = ask

    def take(self, conversation: list[Message], *, overflowed: bool) -> NoteAnswer:
        """The model's answer on *conversation*.

        *overflowed* says the provider has already refused this conversation, so its end
        is shortened at once. Otherwise it is shortened only if the ask does not fit.

        Raises:
            Exception: Whatever the call raised, a context-window error included when
                the conversation does not fit even with its end shortened.
        """
        if not overflowed:
            try:
                return self._ask_for_note(conversation, withheld=())
            except Exception as exc:
                if not is_context_window_exception(exc):
                    raise
        shortened, withheld = _shorten_the_end(conversation)
        return self._ask_for_note(shortened, withheld=withheld)

    def _ask_for_note(
        self, conversation: list[Message], *, withheld: tuple[str, ...]
    ) -> NoteAnswer:
        asked = [*conversation, Message(role=MessageRole.USER, content=self._note.request)]
        for _ in range(_ASKS_FOR_A_NOTE):
            result = self._ask(asked)
            text = result.text.strip()
            if text and not result.tool_calls:
                return NoteAnswer(
                    note=text,
                    truncated=result.finish_reason == "length",
                    withheld_tool_call_ids=withheld,
                )
        return NoteAnswer(note=None, truncated=False, withheld_tool_call_ids=())


def unanswered_user_message(conversation: list[Message], opening: int) -> list[Message]:
    """The user's message that ends *conversation*, unless it is among the first
    *opening* messages: what a restart has to repeat word for word."""
    last = conversation[opening:][-1:]
    return last if last and last[0].role is MessageRole.USER else []


def _shorten_the_end(conversation: list[Message]) -> tuple[list[Message], tuple[str, ...]]:
    """*conversation* without what the last step added, and the calls that lost a result.

    A user's message that ends it is left out, since a restart repeats it. Of the tool
    results that end it, the long ones are replaced by a line saying so, or all of them
    when none is long. Earlier messages stay as they were sent, which a route that signs
    its reasoning requires.
    """
    if conversation[-1].role is MessageRole.USER:
        return conversation[:-1], ()
    kept = len(conversation)
    while kept and conversation[kept - 1].role is MessageRole.TOOL:
        kept -= 1
    results = conversation[kept:]
    long = [
        m for m in results if len(m.content) > _READABLE_RESULT_CHARS or m.content_blocks
    ] or results
    withheld = {id(m) for m in long}
    shortened = [
        (
            m.model_copy(update={"content": _WITHHELD_TOOL_RESULT, "content_blocks": None})
            if id(m) in withheld
            else m
        )
        for m in results
    ]
    return [*conversation[:kept], *shortened], tuple(m.tool_call_id or "" for m in long)


def _render_history(system_prompt: str, messages: list[Message]) -> str:
    """Format a recorded history into role-prefixed lines for the summarizer.

    Tool calls flatten to ``tool_call(name, arguments_json)``, tool results
    to ``tool_result(name, text[:N])`` (``N = _TOOL_RESULT_HEAD_CHARS``).
    Reasoning blocks are elided — the summarizer sees behaviour, not
    internal thought.
    """
    import json

    lines: list[str] = [f"[system] {system_prompt}"]
    for msg in messages:
        role = msg.role.value
        if msg.role is MessageRole.ASSISTANT and msg.tool_calls:
            text = msg.content or ""
            lines.append(f"[{role}] {text}")
            for call in msg.tool_calls:
                args_json = json.dumps(call.arguments or {}, sort_keys=True, default=str)
                lines.append(f"[{role}] tool_call({call.name}, {args_json})")
        elif msg.role is MessageRole.TOOL:
            head = (msg.content or "")[:_TOOL_RESULT_HEAD_CHARS]
            name = msg.tool_call_id or "tool"
            lines.append(f"[{role}] tool_result({name}, {head})")
        else:
            lines.append(f"[{role}] {msg.content or ''}")
    return "\n".join(lines)
