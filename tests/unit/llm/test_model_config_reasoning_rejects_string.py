"""What ``ModelConfig.reasoning`` accepts, and what it refuses.

The bare-string form is refused with a migration pointer, and the struct
form's declared vocabulary is enforced on the way in. See
:mod:`docs/CONFIG.md` § reasoning.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from tolokaforge.core.llm.reasoning import ReasoningConfig
from tolokaforge.core.models import Message, MessageRole, ModelConfig

pytestmark = pytest.mark.unit


class TestModelConfigRejectsBareStringReasoning:
    def test_bare_string_reasoning_raises(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            ModelConfig(provider="openrouter", name="anthropic/claude-opus-4.7", reasoning="medium")
        message = str(exc_info.value)
        assert "struct" in message
        assert "medium" in message

    def test_default_reasoning_is_off_struct(self) -> None:
        cfg = ModelConfig(provider="openrouter", name="foo/bar")
        assert isinstance(cfg.reasoning, ReasoningConfig)
        assert cfg.reasoning.mode == "off"

    def test_dict_form_is_parsed(self) -> None:
        cfg = ModelConfig(
            provider="openrouter",
            name="foo/bar",
            reasoning={"mode": "adaptive", "effort_hint": "high"},
        )
        assert cfg.reasoning.mode == "adaptive"
        assert cfg.reasoning.effort_hint == "high"

    def test_struct_instance_passes_through(self) -> None:
        r = ReasoningConfig(mode="budget", budget_tokens=8000)
        cfg = ModelConfig(provider="openrouter", name="foo/bar", reasoning=r)
        assert cfg.reasoning is r


class TestMessageRejectsBareStringReasoning:
    def test_bare_string_reasoning_raises(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            Message(role=MessageRole.ASSISTANT, content="ok", reasoning="thinking text")
        message = str(exc_info.value)
        assert "StructuredReasoning" in message

    def test_none_reasoning_ok(self) -> None:
        msg = Message(role=MessageRole.ASSISTANT, content="ok", reasoning=None)
        assert msg.reasoning is None

    def test_dict_form_accepted(self) -> None:
        msg = Message(
            role=MessageRole.ASSISTANT,
            content="ok",
            reasoning={
                "blocks": [{"type": "thinking", "text": "step 1"}],
                "summary": None,
            },
        )
        assert msg.reasoning is not None
        assert msg.reasoning.blocks[0].text == "step 1"


class TestReasoningVocabularyIsEnforced:
    """A level outside the ladder is refused at config load.

    ``ReasoningConfig`` is a stdlib dataclass, so its ``Literal`` annotations
    only bind when pydantic builds it. Constructing it inside the validator
    instead hands pydantic a finished instance, which it accepts unchecked —
    a misspelled effort then travels to the provider as written and the run
    dies mid-trial on a value nobody can see in the config.
    """

    @pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
    def test_every_declared_level_parses(self, effort: str) -> None:
        cfg = ModelConfig(
            provider="openai",
            name="gpt-6.2-astra",
            reasoning={"mode": "adaptive", "effort_hint": effort},
        )
        assert cfg.reasoning.effort_hint == effort

    def test_an_undeclared_level_is_refused_and_the_ladder_is_named(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            ModelConfig(
                provider="openai",
                name="gpt-6.2-astra",
                reasoning={"mode": "adaptive", "effort_hint": "maxx"},
            )
        message = str(exc_info.value)
        assert "'max'" in message, "the error has to show what was meant instead"
        assert "'xhigh'" in message

    def test_an_undeclared_mode_is_refused_too(self) -> None:
        """The same hole covered every ``Literal`` on the struct, not just effort."""
        with pytest.raises(ValidationError):
            ModelConfig(
                provider="openai",
                name="gpt-6.2-astra",
                reasoning={"mode": "adaptave", "effort_hint": "high"},
            )

    def test_the_parsed_struct_is_still_the_frozen_dataclass(self) -> None:
        cfg = ModelConfig(
            provider="openai",
            name="gpt-6.2-astra",
            reasoning={"mode": "adaptive", "effort_hint": "max"},
        )
        assert isinstance(cfg.reasoning, ReasoningConfig)
        assert isinstance(hash(cfg.reasoning), int)
