"""The note a model writes to itself when its context window fills up.

One of the two ways the loop can carry a trial past a full window. The other,
:class:`~tolokaforge.core.summarize_policy.LLMSummarizer`, asks for a recap in a
separate conversation that sees the head of each tool result. Here the model is
asked inside its own conversation, so it writes from what it has in front of it, and
the restarted conversation tells it what the note is.

A preset opts in with ``context_note:``, beside the ``max_context_tokens`` and
``context_watermark`` that arm the seam::

    context_note: {}                 # the defaults below
    context_note:
      request: "..."                 # what the model is asked
      resume: "... {note} ..."       # what it reads after the restart
      max_notes: 1

Both texts explain the situation and leave the content of the note to the model:
what is worth keeping differs per domain and per task, and a list of what to keep
would be wrong for most of them.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from typing import Any

from tolokaforge.core.unknown_keys import refuse_undeclared_keys

__all__ = ["DEFAULT_REQUEST", "DEFAULT_RESUME", "NOTE_PLACEHOLDER", "ContextNote"]


NOTE_PLACEHOLDER = "{note}"

DEFAULT_REQUEST = (
    "Your context window is almost full, so this conversation has to be restarted. After your "
    "next message, everything above will be gone: your tool calls, their results and your own "
    "reasoning. You will then continue the same task with the same tools, seeing only the system "
    "prompt, the original request and the note you write now. Whatever you have already done "
    "through the tools stays done.\n\n"
    "Write that note to yourself. You know best what you will need to finish the task well, so "
    "decide for yourself what to keep and how to write it down. Be efficient with words: write "
    "down what you actually need to finish the work properly.\n\n"
    "This is not your final reply, and only you will read it. Do not call any tools in this "
    "message."
)

DEFAULT_RESUME = (
    "Your context window filled up, so the conversation was restarted. This is not a new "
    "request: below is the note you wrote to yourself just before the restart.\n\n"
    f"<note>\n{NOTE_PLACEHOLDER}\n</note>\n\n"
    "Continue the task from where you left off. Do not confirm that you have read this, just "
    "keep working."
)


@dataclass(frozen=True)
class ContextNote:
    """What the model is asked, what it reads after the restart, and how often."""

    request: str = DEFAULT_REQUEST
    """Sent as a user message at the end of the conversation that is about to go."""

    resume: str = DEFAULT_RESUME
    """The user message after the opening one in the restarted conversation. Holds
    :data:`NOTE_PLACEHOLDER` once, where the note goes."""

    max_notes: int = 1
    """How many times one trial may be asked. Once they are spent, a window that
    fills up again ends the trial with
    :attr:`~tolokaforge.core.models.TerminationReason.CONTEXT_WINDOW_EXCEEDED`."""

    def __post_init__(self) -> None:
        if not isinstance(self.request, str) or not self.request.strip():
            raise ValueError("context_note.request must be a non-empty string.")
        if not isinstance(self.resume, str) or self.resume.count(NOTE_PLACEHOLDER) != 1:
            raise ValueError(
                f"context_note.resume must be a string holding {NOTE_PLACEHOLDER!r} exactly once."
            )
        if (
            isinstance(self.max_notes, bool)
            or not isinstance(self.max_notes, int)
            or self.max_notes < 1
        ):
            raise ValueError(
                f"context_note.max_notes {self.max_notes!r} is not a positive integer."
            )

    @classmethod
    def from_config(cls, value: object, where: str) -> ContextNote | None:
        """The preset's ``context_note``, or ``None`` when it declares none.

        ``None`` is a value, not an absence: it is how an overlay takes a note
        off a preset that has one.
        """
        if value is None:
            return None
        if not isinstance(value, dict):
            raise ValueError(
                f"{where}: context_note must be a mapping or null, got {type(value).__name__}."
            )
        refuse_undeclared_keys(
            value,
            tuple(field.name for field in fields(cls)),
            owner=cls.__name__,
            subject=f"{where}.context_note",
            accepted_by="context_note",
        )
        try:
            return cls(**value)
        except ValueError as exc:
            raise ValueError(f"{where}: {exc}") from exc

    def resume_message(self, note: str) -> str:
        """The restarted conversation's message around *note*, braces in it untouched."""
        return self.resume.replace(NOTE_PLACEHOLDER, note)

    def as_record(self) -> dict[str, Any]:
        """The settings as the trial's resolved block records them."""
        return asdict(self)
