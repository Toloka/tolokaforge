"""Declarative preset loader — YAML → :class:`ModelCapabilities`.

Presets live at ``tolokaforge_models/data/model_presets.yaml`` inside the
installed :mod:`tolokaforge_models` wheel and are composed from a default
block, per-model matches, and a per-provider overlay. See
[`docs/LLM_LAYER.md`](../../../docs/LLM_LAYER.md) for the full resolution
order.
"""

from __future__ import annotations

import copy
import difflib
import fnmatch
import inspect
import logging
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import yaml

from tolokaforge.core.llm.assistant_text_policy import (
    AssistantTextPolicy,
    PassthroughAssistantText,
)
from tolokaforge.core.llm.cache_policy import (
    AnthropicEphemeralCache,
    CachePolicy,
    NoCache,
)
from tolokaforge.core.llm.capabilities import ModelCapabilities
from tolokaforge.core.llm.content_policy import (
    AnthropicContent,
    NovaContent,
    OpenAIContent,
    ToolContentPolicy,
)
from tolokaforge.core.llm.context_note import ContextNote
from tolokaforge.core.llm.litellm_params import DECLARABLE_FLAGS
from tolokaforge.core.llm.message_assembly_policy import (
    FillEmptyAssistantAssembly,
    MessageAssemblyPolicy,
    NullMessageAssembly,
)
from tolokaforge.core.llm.params_policy import GenerationParams, ParamsPolicy, SamplingParam
from tolokaforge.core.llm.prompt_policy import (
    DictMapHints,
    NoPromptEnrichment,
    SystemPromptPolicy,
)
from tolokaforge.core.llm.reasoning_codec import (
    AnthropicReasoningCodec,
    GeminiReasoningCodec,
    NoReasoningCodec,
    OpenAIReasoningCodec,
    ReasoningCodec,
)
from tolokaforge.core.llm.reasoning_history import (
    DEFAULT_REASONING_HISTORY,
    REASONING_HISTORY_VALUES,
    effective_reasoning_history,
)
from tolokaforge.core.llm.response_policy import (
    ArrayDictMapResponse,
    JsonCoerceResponse,
    ResponsePolicy,
    StandardResponse,
    UnwrapInputResponse,
)
from tolokaforge.core.llm.schema_sanitizer import (
    PassthroughSchema,
    StrictSchema,
    ToolSchemaSanitizer,
)
from tolokaforge.core.model_data import (
    _check_minimum_engine_version,
    bundled_presets_path,
    load_policy_registrations,
)
from tolokaforge.core.models.model_config import ModelConfig, OpenRouterConfig
from tolokaforge.core.models.run_config import iter_model_configs
from tolokaforge.core.tool_output_truncation import validated_output_max_chars
from tolokaforge.core.unknown_keys import refuse_undeclared_keys

__all__ = [
    "IGNORED_SAMPLING_PARAM",
    "UNCLAIMED_ROUTE_FAMILY",
    "CapabilityOverrideError",
    "IgnoredSamplingParam",
    "UnclaimedRouteFamily",
    "build_capabilities",
    "capability_override_errors",
    "get_overlay_data",
    "get_overlay_path",
    "get_resolved_presets",
    "ignored_sampling_params",
    "litellm_model_entries",
    "resolve_context_controls",
    "resolve_effective_preset",
    "resolve_overlay_path",
    "resolve_policy_names",
    "set_overlay_data",
    "set_overlay_path",
    "unclaimed_route_families",
    "unclaimed_route_family",
    "validate_overlay_file",
]


logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Policy-name → class registries
# ---------------------------------------------------------------------------

_SCHEMA_SANITIZERS: dict[str, type[ToolSchemaSanitizer]] = {
    "passthrough": PassthroughSchema,
    "strict": StrictSchema,
}

_PROMPT_POLICIES: dict[str, type[SystemPromptPolicy]] = {
    "none": NoPromptEnrichment,
    "dict_map_hints": DictMapHints,
}

_CONTENT_POLICIES: dict[str, type[ToolContentPolicy]] = {
    "openai": OpenAIContent,
    "anthropic": AnthropicContent,
    "nova": NovaContent,
}

_RESPONSE_POLICIES: dict[str, type[ResponsePolicy]] = {
    "standard": StandardResponse,
    "unwrap_input": UnwrapInputResponse,
    "json_coerce": JsonCoerceResponse,
    "array_dict_map": ArrayDictMapResponse,
}

_REASONING_CODECS: dict[str, type[ReasoningCodec]] = {
    "none": NoReasoningCodec,
    "anthropic": AnthropicReasoningCodec,
    "openai": OpenAIReasoningCodec,
    "gemini": GeminiReasoningCodec,
}

_CACHE_POLICIES: dict[str, type[CachePolicy]] = {
    "none": NoCache,
    "anthropic_ephemeral": AnthropicEphemeralCache,
}

_PARAMS_POLICIES: dict[str, type[ParamsPolicy]] = {
    "generation_params": GenerationParams,
}

_MESSAGE_ASSEMBLY_POLICIES: dict[str, type[MessageAssemblyPolicy]] = {
    "null": NullMessageAssembly,
    "nova": FillEmptyAssistantAssembly,
}

_ASSISTANT_TEXT_POLICIES: dict[str, type[AssistantTextPolicy]] = {
    "passthrough": PassthroughAssistantText,
}


#: Mapping from preset *slot name* to the in-engine registry of allowed
#: classes. Single source of truth used both by :func:`_validate_overlay`
#: (host-boundary loud-fail on unknown names) and by the unit test that
#: pins the validator-versus-registry sync invariant. Adding a new
#: registry without listing it here is a test failure, not a runtime hole
#: — see ``tests/unit/llm/test_preset_overlay_validation.py``.
_POLICY_REGISTRIES: dict[str, dict[str, type[Any]]] = {
    "schema_sanitizer": _SCHEMA_SANITIZERS,
    "prompt_policy": _PROMPT_POLICIES,
    "content_policy": _CONTENT_POLICIES,
    "response_policy": _RESPONSE_POLICIES,
    "reasoning_codec": _REASONING_CODECS,
    "cache_policy": _CACHE_POLICIES,
    "params_policy": _PARAMS_POLICIES,
    "message_assembly_policy": _MESSAGE_ASSEMBLY_POLICIES,
    "assistant_text_policy": _ASSISTANT_TEXT_POLICIES,
}


def _validated_reasoning_history(value: object, where: str) -> str:
    """A preset's ``reasoning_history``, or the default when it declares none.

    Validated here rather than left to fail at request time, because the
    overlay checker only verifies slot names and silently accepts an unknown
    scalar key — a typo would otherwise reach the wire as the default and look
    like the setting had no effect.
    """
    if value is None:
        return DEFAULT_REASONING_HISTORY
    if value not in REASONING_HISTORY_VALUES:
        raise ValueError(
            f"{where}: reasoning_history {value!r} is not one of {list(REASONING_HISTORY_VALUES)}."
        )
    return str(value)


def _validated_observation_window(value: object, where: str) -> int | None:
    """A preset's ``observation_window``, or ``None`` when it declares none.

    Validated here rather than coerced at the loop boundary, because the overlay
    checker only verifies slot names and silently accepts an unknown scalar key
    — a typo would otherwise reach the loop as the default and look like the
    setting had no effect. ``None`` is a value, not an absence: it sends every
    observation in full and is how a config clears a preset's window.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(
            f"{where}: observation_window {value!r} is not a non-negative integer or null."
        )
    return value


def _validated_observation_window_polling(value: object, where: str) -> int:
    """A preset's ``observation_window_polling``, or the default when it declares none.

    Validated here for the same reason as :func:`_validated_observation_window`:
    a typo must be refused rather than silently reverting the boundary to
    advancing every turn, which is the behaviour the setting exists to avoid.
    Zero turns is not a slower boundary, it is no boundary, so the floor is one.
    """
    if value is None:
        return 1
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(
            f"{where}: observation_window_polling {value!r} is not a positive integer."
        )
    return value


def _merge_out_of_tree_policy_registrations() -> None:
    """Merge ``tolokaforge-models`` policy classes onto ``_POLICY_REGISTRIES``.

    Unknown-slot and duplicate-collision both fail loud with a message naming
    the offending pair (see ADR-0030 § "The one seam"). Runs exactly once at
    module import time.
    """
    for slot_name, registrations in load_policy_registrations().items():
        if slot_name not in _POLICY_REGISTRIES:
            raise RuntimeError(
                f"tolokaforge-models registered policy in unknown slot "
                f"{slot_name!r}; engine knows slots: {sorted(_POLICY_REGISTRIES)}"
            )
        for policy_name, cls in registrations.items():
            existing = _POLICY_REGISTRIES[slot_name].get(policy_name)
            if existing is not None and existing is not cls:
                raise RuntimeError(
                    f"tolokaforge-models registration "
                    f"{slot_name}.{policy_name!r} shadows engine class "
                    f"{existing!r} (would-be new: {cls!r})"
                )
            missing = sorted(
                attr for attr in _SLOT_SURFACES.get(slot_name, ()) if not hasattr(cls, attr)
            )
            if missing:
                raise RuntimeError(
                    f"tolokaforge-models registration {slot_name}.{policy_name!r} "
                    f"({cls!r}) lacks the slot's attribute(s) {missing}; the engine "
                    f"reads them on every request, so a class without them would "
                    f"fail mid-run rather than here"
                )
            _POLICY_REGISTRIES[slot_name][policy_name] = cls


#: Attributes the engine reads on a slot's policy at request time. A
#: registration that lacks one is refused at import (above) instead of raising
#: ``AttributeError`` on the first model call of a trial.
_SLOT_SURFACES: dict[str, tuple[str, ...]] = {
    "content_policy": ("format", "supports_images", "wraps_part_reference_tool_results"),
}


# Fire the install-time gate FIRST so a version-skewed models wheel dies with
# the actionable ``pip install tolokaforge-models`` / "upgrade the engine"
# message before ``ep.load()`` inside the merge-loader gets a chance to raise
# a raw ``ImportError``.
_check_minimum_engine_version()
_merge_out_of_tree_policy_registrations()


_DEFAULT_PRESET_DATA: dict[str, Any] = {
    "default": {},
    "presets": {},
    "providers": {},
    "litellm_models": {},
}


# ---------------------------------------------------------------------------
# Overlay registry — operator-overridable preset data
# ---------------------------------------------------------------------------
#
# The bundled ``model_presets.yaml`` is shipped inside the wheel and ties model
# registrations to the engine release cadence. An operator-supplied overlay
# file (CLI ``--presets-file`` / ``RunConfig.engine.presets_file``) lifts that
# constraint: the engine merges the overlay onto the bundled data at startup.
# See [ADR 0002](../../../docs/adr/0002-external-model-registry.md).
#
# Validation runs at load time and is loud (``ValueError``) on any policy-name
# string that does not resolve in the in-engine registries — mirrors the
# ``ensure_registered_adapter`` host-boundary pattern in
# ``tolokaforge.adapters``.

#: Top-level keys allowed in an overlay (and the bundled file).
_OVERLAY_TOP_LEVEL_KEYS: frozenset[str] = frozenset(
    {"default", "presets", "providers", "litellm_models"}
)

#: Keys one ``litellm_models:`` entry may carry: the wire capabilities it
#: DECLARES (``litellm_params.DECLARABLE_FLAGS``) plus the ``evidence`` for them.
#: No prices - a registered price would relabel our own table as litellm's
#: figure (``cost_source="litellm"``); see ``litellm_params`` for why.
_LITELLM_MODEL_KEYS: frozenset[str] = frozenset({"evidence", *DECLARABLE_FLAGS})


def _extract_known_keys(cls: type[Any]) -> frozenset[str]:
    """Return the construction kwargs a policy class accepts.

    Prefers a class-body ``KNOWN_KEYS`` declaration (the authoritative source
    of truth for :class:`ParamsPolicy` subclasses per
    :mod:`tolokaforge.core.llm.params_policy`); falls back to
    :func:`inspect.signature` on ``cls.__init__`` for policy classes that do
    not declare it. Inherited ``KNOWN_KEYS`` are ignored — only class-body
    declarations count, so a subclass that widens the accepted set must say
    so explicitly.

    Variadic ``*args`` / ``**kwargs`` parameters are excluded from the result:
    a policy class without an explicit ``__init__`` inherits
    ``object.__init__``, whose signature is ``(self, /, *args, **kwargs)``.
    Including those literal parameter names would let ``params: {kwargs: [1]}``
    pass overlay validation and fail later at ``cls(**kwargs)``.
    """
    declared = cls.__dict__.get("KNOWN_KEYS")
    if declared is not None:
        return frozenset(declared)
    try:
        sig = inspect.signature(cls.__init__)
    except (ValueError, TypeError):
        return frozenset()
    return frozenset(
        name
        for name, param in sig.parameters.items()
        if name != "self"
        and param.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    )


def _models_declared_extra_params_keys() -> frozenset[str]:
    """Extra ``params:`` keys declared by an installed models wheel.

    Empty today; the union with :func:`_params_slot_known_keys` keeps overlay
    validation strict on typos while staying silent on legitimate models-wheel
    version skew.
    """
    # Placeholder for a future models-wheel-declared extra-params surface.
    # No consumer today; the overlay validator's union with
    # `_params_slot_known_keys` stays silent when this returns empty.
    return frozenset()


def _params_slot_known_keys() -> frozenset[str]:
    """Union of every registered :class:`ParamsPolicy` subclass's ``KNOWN_KEYS``.

    The overlay validator consults this to decide which preset ``params:``
    keys are legal at the top-level shorthand (a bare ``params: {...}``
    block, which today's presets all use). Adding a knob is a one-line
    declarative change on the subclass — no engine-wide introspection point
    to maintain. The union widens with ``_models_declared_extra_params_keys``
    to keep overlays silent on legitimate models-wheel skew.
    """
    keys: set[str] = set()
    for cls in _PARAMS_POLICIES.values():
        keys.update(_extract_known_keys(cls))
    keys.update(_models_declared_extra_params_keys())
    return frozenset(keys)


def _normalize_slot_value(
    value: Any,
    *,
    slot: str,
    where: str,
) -> tuple[str, dict[str, Any]]:
    """Coerce a preset slot value into ``(name, params)`` for uniform dispatch.

    Detection:

    * ``type(value) is str`` — legacy bare-name shape; ``params`` empty.
    * ``type(value) is dict`` with a ``name`` key — new shape; ``params`` is
      the nested mapping (defaulting to ``{}``).
    * ``dict`` without ``name`` — raises :class:`ValueError` naming the
      preset, block, and slot; silent no-op would produce hard-to-debug
      drift between the fingerprint and the actual dispatch.
    * Anything else — raises :class:`ValueError` with the observed type.
    """
    if type(value) is str:
        return value, {}
    if type(value) is dict:
        if "name" not in value:
            raise ValueError(
                f"Preset {where} slot {slot!r}: dict shape is missing the "
                f"required 'name' key; got keys={sorted(value.keys())}. "
                f"Expected either a bare name string or "
                f"{{name: str, params: dict}}."
            )
        raw_params = value.get("params") or {}
        if not isinstance(raw_params, dict):
            raise ValueError(
                f"Preset {where} slot {slot!r}.params: expected a mapping, "
                f"got {type(raw_params).__name__}."
            )
        return value["name"], dict(raw_params)
    raise ValueError(
        f"Preset {where} slot {slot!r}: expected a bare name string or "
        f"{{name, params}} mapping, got {type(value).__name__}."
    )


#: Module-level overlay path. ``None`` → bundled-only (today's behaviour).
#: Mutated only via :func:`set_overlay_path` so cache invalidation has one
#: choke point. The autouse ``overlay_isolation`` fixture in
#: ``tests/conftest.py`` calls ``set_overlay_path(None)`` after every test so
#: module state cannot leak between cases.
_OVERLAY_PATH: str | None = None

#: Module-level overlay content, installed by value rather than by file path.
#: ``None`` → no carried overlay. Mutated only via :func:`set_overlay_data`.
#: Set on a node that was handed the overlay mapping as data (no file to read);
#: takes precedence over :data:`_OVERLAY_PATH` so the by-value payload the node
#: carries wins when both happen to be set. In practice they never coexist — a
#: node carries data and reads no file, the CLI installs a path and carries no
#: data.
_OVERLAY_DATA: dict[str, Any] | None = None

#: Source label for a carried-by-content overlay in merge logging, where a file
#: path would otherwise appear.
_CARRIED_OVERLAY_SOURCE: Final = "<carried overlay>"

#: Memoised merged preset data. Cleared by :func:`set_overlay_path` and
#: :func:`set_overlay_data`.
_CACHED_PRESETS: dict[str, Any] | None = None


def set_overlay_path(path: str | None) -> None:
    """Set (or clear) the active preset overlay file path.

    Called once at engine startup by the CLI / orchestrator after resolving
    precedence (CLI flag > ``RunConfig.engine.presets_file``). Idempotent:
    calling with ``None`` clears the overlay; calling with the same path
    twice is a no-op-with-cache-clear.

    The first subsequent call to :func:`_load_presets` re-reads the bundled
    YAML and merges in the overlay (if any). Validation errors raise
    ``ValueError`` from :func:`_load_presets`, not from this function, so
    that callers can defer the file-read until the engine actually needs it.
    """
    global _OVERLAY_PATH, _CACHED_PRESETS
    _OVERLAY_PATH = path
    _CACHED_PRESETS = None


def get_overlay_path() -> str | None:
    """Return the active overlay path, or ``None`` if no overlay is installed.

    Read-only accessor — :func:`set_overlay_path` is the sole mutator.
    Useful for orchestrator code that wants to persist the active overlay
    into queue run-state so worker subprocesses can inherit it.
    """
    return _OVERLAY_PATH


def set_overlay_data(data: dict[str, Any] | None) -> None:
    """Install (or clear) a preset overlay carried as content rather than a path.

    The counterpart to :func:`set_overlay_path` for a node that was handed the
    overlay mapping by value and has no file to read. *data* is the same parsed
    overlay :func:`_load_overlay_file` returns, validated again here through
    :func:`_validate_overlay` so a malformed payload fails at install rather
    than at the first model call. ``None`` clears the carried overlay.

    A carried overlay takes precedence over an overlay path: the by-value
    payload a node carries wins when both happen to be set. The two are not
    meant to coexist — a node carries data and installs no path, the CLI
    installs a path and carries no data.

    Clears the merged-preset cache, like :func:`set_overlay_path`, so the next
    :func:`_load_presets` re-merges against the new state.
    """
    global _OVERLAY_DATA, _CACHED_PRESETS
    if data is not None:
        _validate_overlay(data, _CARRIED_OVERLAY_SOURCE)
    _OVERLAY_DATA = data
    _CACHED_PRESETS = None


def get_overlay_data() -> dict[str, Any] | None:
    """Return the carried overlay content, or ``None`` if none is installed.

    Read-only accessor — :func:`set_overlay_data` is the sole mutator. A caller
    that installs a carried overlay around one unit of work reads the prior
    value here to restore it afterward.
    """
    return _OVERLAY_DATA


def resolve_overlay_path(
    cli_value: str | None = None,
    config_value: str | None = None,
) -> str | None:
    """Resolve the overlay path with precedence ``cli > config``.

    Returns the first non-empty value, or ``None`` if both are unset.
    Exists as a shared helper so the CLI, the config validator, and the
    orchestrator all agree on precedence semantics.
    """
    if cli_value:
        return cli_value
    if config_value:
        return config_value
    return None


def _load_bundled_presets() -> dict[str, Any]:
    """Load the bundled ``model_presets.yaml`` via the model-data seam.

    Raises
    ------
    FileNotFoundError
        The bundled preset file is absent — propagated from the accessor.
    ValueError
        The YAML parsed to ``None`` (empty file) or a non-mapping payload.
        A corrupted install shape must surface as a loud startup failure.
    """
    preset_path = bundled_presets_path()
    with open(preset_path) as f:
        data = yaml.safe_load(f)
    if data is None:
        raise ValueError(f"bundled preset table {preset_path} is empty")
    if not isinstance(data, dict):
        raise ValueError(
            f"bundled preset table {preset_path} must be a mapping, got {type(data).__name__}"
        )
    return data


def _load_overlay_file(path: str) -> dict[str, Any]:
    """Read + parse + validate an operator-supplied overlay file.

    Loud-fail on every recognised mis-configuration: missing file, malformed
    YAML, non-mapping top-level, unknown top-level keys, unknown policy-name
    strings, unknown ``params:`` keys. The error message always names the
    overlay path so the operator can find the offending file.
    """
    overlay_path = Path(path)
    if not overlay_path.exists():
        raise FileNotFoundError(
            f"Preset overlay file not found: {path!r}. "
            f"Check the value of --presets-file or engine.presets_file in the "
            f"run config."
        )
    try:
        with open(overlay_path) as f:
            data = yaml.safe_load(f)
    except yaml.YAMLError as exc:
        raise ValueError(f"Preset overlay {path!r} failed to parse as YAML: {exc}") from exc

    if data is None:
        # Empty file is allowed and is equivalent to the default-empty registry.
        return dict(_DEFAULT_PRESET_DATA)
    if not isinstance(data, dict):
        raise ValueError(
            f"Preset overlay {path!r} must be a YAML mapping at the top level, "
            f"got {type(data).__name__}."
        )

    _validate_overlay(data, path)
    return data


def validate_overlay_file(path: str) -> None:
    """Public host-boundary check for an overlay file.

    Raises :class:`FileNotFoundError` if the file is absent, or
    :class:`ValueError` on any recognised schema / policy-name
    misconfiguration. Errors always name the file path so the operator
    can find the offending file. Used by ``tolokaforge config validate``
    and by the ``run`` / ``prepare`` / ``worker`` CLIs to fail eagerly
    before any orchestrator / Docker startup work is done.
    """
    _load_overlay_file(path)


def _lower_vendor_keys(block: dict[str, Any]) -> dict[str, Any]:
    """Store entries under a lowercased vendor, which is what the lookup builds.

    litellm's own ids are lowercase, and the alternative - rejecting
    ``Meta/...`` at load - fails a file that says exactly what it means.
    """
    lowered: dict[str, Any] = {}
    for model_id, entry in block.items():
        vendor, _, name = str(model_id).partition("/")
        lowered[f"{vendor.lower()}/{name}"] = entry
    return lowered


def _validate_litellm_models(block: Any, path: str) -> None:
    """Validate a ``litellm_models:`` block. Loud on anything malformed.

    Louder than the preset blocks around it on purpose: a preset that fails to
    apply changes how a request is shaped, while an entry here changes whether
    the request is sent at all, and a silently-dropped one reappears as
    "this provider does not support tool calls". Runs at overlay load, which is
    the CLI boundary, so a bad entry fails before the orchestrator exists and
    before anything has been spent.
    """
    if not isinstance(block, dict):
        raise ValueError(
            f"Preset overlay {path!r}: litellm_models must be a mapping of "
            f"'<provider>/<model>' to an entry, got {type(block).__name__}."
        )
    for model_id, entry in block.items():
        where = f"litellm_models[{model_id!r}]"
        vendor, _, name = model_id.partition("/") if isinstance(model_id, str) else ("", "", "")
        if not vendor or not name:
            raise ValueError(
                f"Preset overlay {path!r}: {where} must be a litellm model id of the "
                "form '<provider>/<model>' - that is the key litellm looks up, and "
                "half of one matches nothing."
            )
        if not isinstance(entry, dict):
            raise ValueError(
                f"Preset overlay {path!r}: {where} must be a mapping, got {type(entry).__name__}."
            )
        unknown = set(entry) - _LITELLM_MODEL_KEYS
        if unknown:
            raise ValueError(
                f"Preset overlay {path!r}: {where} has unknown keys {sorted(unknown)}. "
                f"Allowed: {sorted(_LITELLM_MODEL_KEYS)}. Capability flags are an "
                "allow-list on purpose: an entry states what we are willing to "
                "assert about a model, not everything litellm can hold."
            )
        evidence = entry.get("evidence")
        if not isinstance(evidence, str) or not evidence.strip():
            raise ValueError(
                f"Preset overlay {path!r}: {where} needs a non-empty 'evidence'. "
                "The entry asserts what a model accepts on the wire, so it has to "
                "say what was observed and when, or nobody can re-check it."
            )
        declared = [flag for flag in DECLARABLE_FLAGS if flag in entry]
        for flag in declared:
            if not isinstance(entry[flag], bool):
                raise ValueError(
                    f"Preset overlay {path!r}: {where}.{flag} must be true or false, "
                    f"got {entry[flag]!r}."
                )
        if not any(entry[flag] for flag in declared):
            raise ValueError(
                f"Preset overlay {path!r}: {where} declares nothing. An entry exists "
                f"to state a capability litellm's map is missing, so one of "
                f"{list(DECLARABLE_FLAGS)} must be true - otherwise the model is "
                "left exactly as unusable as it was, and the file reads as though "
                "it had been fixed."
            )


def _validate_overlay(data: dict[str, Any], path: str) -> None:
    """Host-boundary validation for an overlay's contents.

    Every policy-name string in the overlay must resolve in the in-engine
    registries (``_SCHEMA_SANITIZERS`` … ``_CACHE_POLICIES``); unknown names
    raise ``ValueError`` with the file path and the offending key. Mirrors
    ``ensure_registered_adapter()`` in ``tolokaforge.adapters``.

    A new policy class added to the engine must also be added to the
    appropriate registry (it would not be reachable from YAML otherwise);
    overlay validation then accepts it automatically. The
    ``test_preset_overlay_validator_registry_sync`` unit test pins this
    invariant.
    """
    unknown_top = set(data.keys()) - _OVERLAY_TOP_LEVEL_KEYS
    if unknown_top:
        raise ValueError(
            f"Preset overlay {path!r} has unknown top-level keys: "
            f"{sorted(unknown_top)}. Allowed: {sorted(_OVERLAY_TOP_LEVEL_KEYS)}."
        )

    _validate_litellm_models(data.get("litellm_models") or {}, path)

    def _check_block(block: dict[str, Any], where: str) -> None:
        if not isinstance(block, dict):
            raise ValueError(
                f"Preset overlay {path!r} at {where}: expected a mapping, "
                f"got {type(block).__name__}."
            )
        # Mutex: legacy top-level ``params:`` shorthand and the new
        # slot-nested ``params_policy:`` shape must not coexist. Silently
        # merging or dropping either source would produce hard-to-debug
        # drift between the resolved fingerprint and the actual constructor
        # kwargs handed to ``ParamsPolicy.__init__``.
        if "params_policy" in block and "params" in block:
            raise ValueError(
                f"Preset overlay {path!r} at {where}: conflicting "
                f"'params' and 'params_policy' keys. The top-level 'params' "
                f"shorthand and the slot-nested 'params_policy' shape are "
                f"mutually exclusive — pick one so the constructor kwargs "
                f"resolved for GenerationParams (or its subclass) are "
                f"unambiguous."
            )
        for slot, registry in _POLICY_REGISTRIES.items():
            if slot not in block:
                continue
            slot_where = f"{where}.{slot}"
            name, nested_params = _normalize_slot_value(block[slot], slot=slot, where=slot_where)
            if name not in registry:
                raise ValueError(
                    f"Preset overlay {path!r} at {where}: unknown "
                    f"{slot} {name!r}. Available: {sorted(registry.keys())}. "
                    f"Overlays reference existing policy classes; new classes "
                    f"land in `tolokaforge_models.policies.<family>` and register "
                    f"themselves via the `tolokaforge.policies` entry-point group."
                )
            if nested_params:
                allowed = _extract_known_keys(registry[name])
                if slot == "params_policy":
                    allowed = allowed | _models_declared_extra_params_keys()
                _reject_unknown_params(nested_params, allowed, f"{slot_where}.params")
        params = block.get("params")
        if params:
            if not isinstance(params, dict):
                raise ValueError(
                    f"Preset overlay {path!r} at {where}.params: "
                    f"expected a mapping, got {type(params).__name__}."
                )
            _reject_unknown_params(params, _params_slot_known_keys(), f"{where}.params")
        ContextNote.from_config(block.get("context_note"), f"Preset overlay {path!r} at {where}")
        openrouter_defaults = block.get("openrouter_defaults")
        if openrouter_defaults is not None:
            if not isinstance(openrouter_defaults, dict):
                raise ValueError(
                    f"Preset overlay {path!r} at {where}.openrouter_defaults: "
                    f"expected a mapping, got {type(openrouter_defaults).__name__}."
                )
            refuse_undeclared_keys(
                openrouter_defaults,
                tuple(OpenRouterConfig.model_fields),
                owner=OpenRouterConfig.__name__,
                subject=f"Preset overlay {path!r} at {where}.openrouter_defaults",
                accepted_by="openrouter_defaults",
            )

    def _reject_unknown_params(
        params: dict[str, Any],
        allowed: frozenset[str],
        where: str,
    ) -> None:
        """Fail loud on unknown ``params:`` keys with closest-match hints."""
        unknown = set(params) - allowed
        if not unknown:
            return
        hints: list[str] = []
        for key in sorted(unknown):
            close = difflib.get_close_matches(key, allowed, n=3, cutoff=0.6)
            if close:
                hints.append(f"{key!r} (did you mean: {close})")
            else:
                hints.append(repr(key))
        raise ValueError(
            f"Preset overlay {path!r} at {where}: unknown keys "
            f"{sorted(unknown)} — {'; '.join(hints)}. "
            f"Allowed: {sorted(allowed)}."
        )

    if "default" in data:
        _check_block(data["default"] or {}, "default")

    for preset_name, preset in (data.get("presets") or {}).items():
        _check_block(preset or {}, f"presets.{preset_name}")

    for provider_name, provider_cfg in (data.get("providers") or {}).items():
        _check_block(provider_cfg or {}, f"providers.{provider_name}")


#: The one nested key inside a ``params:`` block; see :func:`_merge_params`.
_VALUE_RULES_KEY: Final[str] = "param_value_rules"


def _merge_params(base: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """Merge one ``params:`` block over another.

    Scalar keys replace, as they always have. ``param_value_rules`` is the one
    nested key, and a shallow merge there loses whole layers silently: an
    overlay declaring a ``tool_choice`` rule would drop the bundled
    ``reasoning_effort`` rule with it, disarming a guard nobody touched. Rules
    therefore merge per parameter and per value; the innermost spec still
    replaces, so an operator can override one declaration without inheriting
    half of it.
    """
    merged = {**base, **incoming}
    base_rules = base.get(_VALUE_RULES_KEY)
    incoming_rules = incoming.get(_VALUE_RULES_KEY)
    if isinstance(base_rules, dict) and isinstance(incoming_rules, dict):
        combined = {param: dict(values) for param, values in base_rules.items()}
        for param, values in incoming_rules.items():
            if isinstance(values, dict) and isinstance(combined.get(param), dict):
                combined[param] = {**combined[param], **values}
            else:
                combined[param] = values
        merged[_VALUE_RULES_KEY] = combined
    return merged


def _merge_overlay(
    bundled: dict[str, Any], overlay: dict[str, Any], overlay_path: str
) -> dict[str, Any]:
    """Merge ``overlay`` onto ``bundled``.

    - ``default:`` shallow merge; overlay wins; nested ``params`` merges
      deeply.
    - ``presets:`` overlay entries are **prepended** to iteration order so
      first-match-wins lets operators shadow a bundled preset. Same-named
      overlay entries replace the bundled entry; the replacement is logged
      at INFO so the operator can confirm it took effect.
    - ``providers:`` shallow merge per provider key; overlay wins; nested
      ``params`` merges deeply.
    - ``litellm_models:`` shallow merge per model id; overlay wins.
    """
    merged: dict[str, Any] = {}

    # default block
    default_bundled = bundled.get("default") or {}
    default_overlay = overlay.get("default") or {}
    merged_default = dict(default_bundled)
    for key, value in default_overlay.items():
        if key == "params" and isinstance(merged_default.get("params"), dict):
            merged_default["params"] = _merge_params(merged_default["params"], value)
        else:
            merged_default[key] = value
    merged["default"] = merged_default

    # presets block — overlay first (iteration order matters for first-match-wins),
    # then bundled minus shadowed names.
    bundled_presets = bundled.get("presets") or {}
    overlay_presets = overlay.get("presets") or {}
    new_presets: dict[str, Any] = {}
    for name, preset in overlay_presets.items():
        if name in bundled_presets:
            logger.info(
                "preset overlay %r shadows bundled preset %r",
                overlay_path,
                name,
            )
        new_presets[name] = preset
    for name, preset in bundled_presets.items():
        if name in overlay_presets:
            continue  # already inserted from overlay
        new_presets[name] = preset
    merged["presets"] = new_presets

    # providers block
    bundled_providers = bundled.get("providers") or {}
    overlay_providers = overlay.get("providers") or {}
    new_providers: dict[str, Any] = {}
    for name in list(bundled_providers) + [
        n for n in overlay_providers if n not in bundled_providers
    ]:
        b = bundled_providers.get(name) or {}
        o = overlay_providers.get(name) or {}
        merged_p = dict(b)
        for key, value in o.items():
            if key == "params" and isinstance(merged_p.get("params"), dict):
                merged_p["params"] = _merge_params(merged_p["params"], value)
            else:
                merged_p[key] = value
        new_providers[name] = merged_p
    merged["providers"] = new_providers

    # litellm_models — per-model-id, overlay wins. Nothing is bundled today, so
    # in practice this is the overlay's own block.
    merged["litellm_models"] = _lower_vendor_keys(
        {
            **(bundled.get("litellm_models") or {}),
            **(overlay.get("litellm_models") or {}),
        }
    )

    return merged


def _load_presets() -> dict[str, Any]:
    """Load model capability presets — bundled YAML merged with overlay if set.

    The overlay is a carried-by-content mapping (:func:`set_overlay_data`) when
    a node carries one, otherwise the file at :data:`_OVERLAY_PATH`
    (:func:`set_overlay_path`); carried content wins when both are set.
    Module-level cached. Invalidate via either setter. The cache is
    process-local; subprocess workers re-run this fresh on first call.
    """
    global _CACHED_PRESETS
    if _CACHED_PRESETS is not None:
        return _CACHED_PRESETS

    bundled = _load_bundled_presets()
    # A carried-by-content overlay wins over a path overlay: it is the by-value
    # payload a node was handed, with no file to read.
    if _OVERLAY_DATA is not None:
        _CACHED_PRESETS = _merge_overlay(bundled, _OVERLAY_DATA, _CARRIED_OVERLAY_SOURCE)
        return _CACHED_PRESETS
    if _OVERLAY_PATH is None:
        _CACHED_PRESETS = bundled
        return _CACHED_PRESETS

    overlay = _load_overlay_file(_OVERLAY_PATH)
    _CACHED_PRESETS = _merge_overlay(bundled, overlay, _OVERLAY_PATH)
    return _CACHED_PRESETS


def get_resolved_presets() -> dict[str, Any]:
    """Return the resolved (bundled ⊕ overlay) preset table as a defensive copy.

    Public accessor for callers that need the merged preset state as data
    — the model-data fingerprint (see
    :func:`tolokaforge.core.model_data_fingerprint.compute_models_fingerprint`),
    diagnostics tools, and any other caller that needs the merged data
    snapshot without re-reading YAML. Returns a fresh ``dict`` on every
    call so callers cannot mutate the module cache.
    """
    return copy.deepcopy(_load_presets())


def litellm_model_entries() -> dict[str, dict[str, Any]]:
    """Operator-supplied entries for models litellm's own map does not carry.

    Empty unless an overlay declares them - the engine ships no list of its
    own, because a model missing from a third-party map is not a fact about
    this release. See ``litellm_params.lookup_overlay`` for what is done
    with them, and ``docs/LLM_LAYER.md`` for why they exist at all.
    """
    return dict(_load_presets().get("litellm_models") or {})


def _iter_preset_matches(
    model_name: str,
    provider: str,
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield ``(preset_name, preset_dict)`` pairs whose match globs match.

    Iterates over every preset whose ``match`` / ``match_provider`` globs match
    ``(model_name, provider)``. Iteration order follows YAML declaration order
    — callers that want first-match-wins semantics should ``break`` / ``return``
    after the first yield.

    Shared by :func:`_match_preset` (merged-config lookup) and
    :func:`resolve_effective_preset` (name-only lookup) so that the two paths
    cannot drift.
    """
    data = _load_presets()
    name_lower = model_name.lower()
    provider_lower = (provider or "").lower()
    for preset_name, preset in data.get("presets", {}).items():
        patterns = preset.get("match", [])
        provider_patterns = preset.get("match_provider", [])
        matched = any(fnmatch.fnmatch(name_lower, p) for p in patterns)
        if not matched and provider_patterns:
            matched = any(fnmatch.fnmatch(provider_lower, p) for p in provider_patterns)
        if matched:
            yield preset_name, preset


def _match_preset(model_name: str, provider: str) -> dict[str, Any]:
    """Find the first matching model preset.

    Returns merged config: default → matched preset → provider override.
    """
    data = _load_presets()
    result: dict[str, Any] = dict(data.get("default", {}))

    # Match model preset — first match wins
    for _preset_name, preset in _iter_preset_matches(model_name, provider):
        for key, value in preset.items():
            if key in ("match", "match_provider"):
                continue
            if key == "params" and "params" in result:
                result["params"] = _merge_params(result["params"], value)
            else:
                result[key] = value
        break

    # Apply provider overlay
    prov_lower = provider.lower().split("/")[0]  # "openrouter/google" → "openrouter"
    provider_cfg = data.get("providers", {}).get(prov_lower, {})
    for key, value in provider_cfg.items():
        if key == "params" and "params" in result:
            result["params"] = _merge_params(result["params"], value)
        else:
            result[key] = value

    return result


def _current_content_policy(cfg: dict[str, Any]) -> tuple[str, ToolContentPolicy | None]:
    """The name *cfg* gives the content policy and that policy instantiated, or
    ``None`` in its place when the name is not registered. The override logic
    then leaves the slot alone, so ``_instantiate_slot`` raises its actionable
    "unknown policy" error at capability build instead of an override quietly
    replacing a name that was wrong to begin with.
    """
    name, params = _normalize_slot_value(
        cfg.get("content_policy", _SLOT_DEFAULTS["content_policy"]),
        slot="content_policy",
        where="<capabilities-override>",
    )
    cls = _POLICY_REGISTRIES["content_policy"].get(name)
    if cls is None:
        return name, None
    return name, cls(**params)


def _select_content_policy(cfg: dict[str, Any], *, override: str, **wanted: object) -> None:
    """Point ``cfg["content_policy"]`` at a registered policy whose surface
    carries *wanted* (``format`` and/or ``supports_images``) while keeping the
    current policy's ``wraps_part_reference_tool_results``.

    The current policy stays when it already matches, so ``supports_tool_images:
    false`` on a Gemini preset keeps ``gemini`` and its ``$ref`` wrap. Otherwise
    the first registered policy that matches is named — engine classes in
    declaration order, then the models wheel's. When none matches, the override
    is refused: ``supports_tool_images: true`` on a Gemini preset asks for image
    blocks *and* the wrap, and no registered policy offers both, so applying it
    would silently drop the guard the preset relies on (AGENTS.md rule #1).
    """
    current_name, current = _current_content_policy(cfg)
    if current is None:
        return
    wanted["wraps_part_reference_tool_results"] = current.wraps_part_reference_tool_results

    def _matches(policy: ToolContentPolicy) -> bool:
        return all(getattr(policy, attr) == value for attr, value in wanted.items())

    if _matches(current):
        return
    for name, cls in _POLICY_REGISTRIES["content_policy"].items():
        try:
            candidate = cls()
        except TypeError:
            # Needs constructor params; a bare name could not select it anyway.
            continue
        if _matches(candidate):
            cfg["content_policy"] = name
            return
    surface = ", ".join(f"{attr}={value!r}" for attr, value in wanted.items())
    raise ValueError(
        f"capabilities override {override}: no registered content_policy offers "
        f"{surface}; the preset's {current_name!r} policy carries "
        f"wraps_part_reference_tool_results="
        f"{current.wraps_part_reference_tool_results!r}, and applying the override "
        f"would drop it. Register a content policy with that surface (the models "
        f"wheel's tolokaforge.policies entry points) or drop the override."
    )


#: Every override key recognised by :func:`_apply_config_overrides`.
#: Keep synchronised with the body below — the unit-test
#: ``test_recognised_keys_are_the_documented_set`` asserts every key in this
#: set appears as a literal inside the function body. Adding a new override
#: key means (a) updating this set, (b) extending the conditional logic.
_RECOGNISED_OVERRIDE_KEYS: frozenset[str] = frozenset(
    {
        # Prompt policy
        "dict_map_prompt_hints",
        # Schema sanitizer
        "supports_schema_extras",
        "supports_typed_dict_maps",
        # Response policy
        "unwrap_input_key",
        # Content policy
        "tool_content_format",
        "supports_tool_images",
        # Reasoning codec
        "gemini_drop_placeholder_signature",
        "reasoning_history",
        # Observation window
        "observation_window",
        "observation_window_polling",
        # Tool-output cap
        "tool_output_max_chars",
        # Params policy
        "fixed_temperature",
        "supports_seed",
        "supports_sampling_params",
        "reasoning_via_extra_body",
        "reasoning_via_thinking_kwarg",
        "drop_sampling_when_thinking",
        "reasoning_budget_default",
        "api_call_timeout_s",
    }
)


def _unrecognised_override_keys(overrides: Mapping[str, Any]) -> str | None:
    """Why *overrides* carry a key outside :data:`_RECOGNISED_OVERRIDE_KEYS`, or ``None``."""
    unknown = set(overrides) - _RECOGNISED_OVERRIDE_KEYS
    if not unknown:
        return None
    return (
        f"Unknown capability override keys: {sorted(unknown)}. "
        f"Recognised keys: {sorted(_RECOGNISED_OVERRIDE_KEYS)}. "
        f"See docs/CONFIG.md § Model Capability Presets for the contract."
    )


def _apply_config_overrides(cfg: dict[str, Any], overrides: dict[str, Any]) -> None:
    """Translate run-config override keys into preset-format fields.

    Mutates *cfg* in place.

    Raises
    ------
    ValueError
        If any key in *overrides* is not listed in
        :data:`_RECOGNISED_OVERRIDE_KEYS`. Typos in run-config YAML must
        surface loudly rather than silently no-op, per AGENTS.md rule #1
        ("Surface failures explicitly"). See ``docs/CONFIG.md`` §
        "Model Capability Presets" for the current contract.
    """
    refusal = _unrecognised_override_keys(overrides)
    if refusal is not None:
        raise ValueError(refusal)

    if "api_call_timeout_s" in overrides:
        timeout = overrides["api_call_timeout_s"]
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not 0 < timeout < float("inf")
        ):
            raise ValueError("api_call_timeout_s must be a finite positive number")
        cfg["api_call_timeout_s"] = float(timeout)

    history = overrides.get("reasoning_history")
    if history is not None:
        cfg["reasoning_history"] = history

    if "observation_window" in overrides:
        cfg["observation_window"] = overrides["observation_window"]

    if "observation_window_polling" in overrides:
        cfg["observation_window_polling"] = overrides["observation_window_polling"]

    if "tool_output_max_chars" in overrides:
        cfg["tool_output_max_chars"] = overrides["tool_output_max_chars"]

    # dict_map_prompt_hints → prompt_policy
    if overrides.get("dict_map_prompt_hints"):
        cfg["prompt_policy"] = "dict_map_hints"

    # Schema strictness overrides
    if (
        overrides.get("supports_schema_extras") is False
        or overrides.get("supports_typed_dict_maps") is False
    ):
        if cfg.get("schema_sanitizer", "passthrough") == "passthrough":
            cfg["schema_sanitizer"] = "strict"

    # Response wrapping
    if overrides.get("unwrap_input_key"):
        cfg["response_policy"] = "unwrap_input"

    # Content format overrides. Both select by what a policy *does* (its
    # ``format`` / ``supports_images``), never by registry name, and keep the
    # preset policy's ``$ref`` wrap: ``supports_tool_images: false`` on a
    # Gemini preset leaves ``gemini`` in place, and an override no registered
    # policy can satisfy together with the wrap is refused rather than
    # applied without it. See ``_select_content_policy``.
    fmt = overrides.get("tool_content_format")
    if fmt in ("anthropic", "openai"):
        _select_content_policy(cfg, override=f"tool_content_format: {fmt}", format=fmt)

    if "supports_tool_images" in overrides:
        wants_images = bool(overrides["supports_tool_images"])
        _select_content_policy(
            cfg,
            override=f"supports_tool_images: {str(wants_images).lower()}",
            supports_images=wants_images,
        )

    # Reasoning-codec constructor kwargs flow through the ordinary
    # ``{name, params}`` slot shape; this reroutes the legacy top-level
    # ``gemini_drop_placeholder_signature`` capability override into the
    # slot's ``params`` block so dispatch stays uniform in
    # ``build_capabilities`` — no model-name conditional required.
    if "gemini_drop_placeholder_signature" in overrides:
        existing = cfg.get("reasoning_codec", "none")
        name, params = _normalize_slot_value(
            existing, slot="reasoning_codec", where="<capabilities-override>"
        )
        cfg["reasoning_codec"] = {
            "name": name,
            "params": {
                **params,
                "drop_placeholder_signature": bool(overrides["gemini_drop_placeholder_signature"]),
            },
        }

    # Params-level overrides — every key below lands on ``GenerationParams``
    # (see tolokaforge/core/llm/params_policy.py).
    params = cfg.setdefault("params", {})
    if "fixed_temperature" in overrides:
        params["fixed_temperature"] = overrides["fixed_temperature"]
    if "supports_seed" in overrides:
        params["supports_seed"] = overrides["supports_seed"]
    if "supports_sampling_params" in overrides:
        params["supports_sampling_params"] = overrides["supports_sampling_params"]
    if "reasoning_via_extra_body" in overrides:
        params["reasoning_via_extra_body"] = overrides["reasoning_via_extra_body"]
    if "reasoning_via_thinking_kwarg" in overrides:
        params["reasoning_via_thinking_kwarg"] = overrides["reasoning_via_thinking_kwarg"]
    if "drop_sampling_when_thinking" in overrides:
        params["drop_sampling_when_thinking"] = overrides["drop_sampling_when_thinking"]
    if "reasoning_budget_default" in overrides:
        params["reasoning_budget_default"] = overrides["reasoning_budget_default"]


#: Per-slot default policy name used when a preset block omits the slot.
_SLOT_DEFAULTS: dict[str, str] = {
    "schema_sanitizer": "passthrough",
    "prompt_policy": "none",
    "content_policy": "openai",
    "response_policy": "standard",
    "reasoning_codec": "none",
    "cache_policy": "none",
    "params_policy": "generation_params",
    "message_assembly_policy": "null",
    "assistant_text_policy": "passthrough",
}


def _instantiate_slot(
    cfg: dict[str, Any],
    slot: str,
    where: str,
    *,
    extra_params: dict[str, Any] | None = None,
) -> Any:
    """Resolve ``cfg[slot]`` to a policy instance via the uniform ``{name, params}`` shape.

    ``extra_params`` merges into the resolved constructor kwargs (rightmost
    wins) so callers can layer additional kwargs on top of the preset —
    used by ``params_policy`` to route the legacy top-level ``params:``
    shorthand through the same dispatch as ``{name, params}``. The MUTEX
    at overlay-load time guarantees the two sources never overlap.
    """
    value = cfg.get(slot, _SLOT_DEFAULTS[slot])
    name, params = _normalize_slot_value(value, slot=slot, where=where)
    registry = _POLICY_REGISTRIES[slot]
    if name not in registry:
        raise ValueError(
            f"Preset for {where} slot {slot!r}: unknown policy {name!r}. "
            f"Available: {sorted(registry.keys())}."
        )
    kwargs = {**params, **(extra_params or {})}
    return registry[name](**kwargs)


def build_capabilities(
    model_name: str,
    provider: str = "",
    overrides: dict[str, Any] | None = None,
) -> ModelCapabilities:
    """Build :class:`ModelCapabilities` from presets + config overrides.

    Resolution order: default → matched preset → provider overlay → overrides.
    """
    cfg = _match_preset(model_name, provider)

    if overrides:
        _apply_config_overrides(cfg, overrides)

    where = f"model={model_name!r} provider={provider!r}"

    # MUTEX re-check on the effective merged config. ``_check_block`` fires
    # only when both keys appear in the same overlay-file block; a bundled
    # ``params: {...}`` and an overlay ``params_policy: {name, params}`` can
    # still land side-by-side after per-key merge. Route ambiguity surfaces
    # loud here rather than silently favouring one source.
    if "params_policy" in cfg and cfg.get("params"):
        raise ValueError(
            f"Effective preset for {where} carries both 'params' and "
            f"'params_policy'. The top-level 'params' shorthand and the "
            f"slot-nested 'params_policy' shape are mutually exclusive — one "
            f"landed via the bundled preset and the other via an overlay. "
            f"Remove one so the constructor kwargs resolved for "
            f"GenerationParams (or its subclass) are unambiguous."
        )

    # ``params_policy`` accepts a slot-nested ``{name, params}`` OR a
    # top-level ``params:`` shorthand (every shipped preset uses the
    # shorthand). MUTEX-enforced at overlay-load; here we route the
    # shorthand into ``extra_params`` so both paths land through the same
    # registry dispatch.
    legacy_params = cfg.get("params") or {}
    params_extra: dict[str, Any] | None = dict(legacy_params) if legacy_params else None

    schema = _instantiate_slot(cfg, "schema_sanitizer", where)
    prompt = _instantiate_slot(cfg, "prompt_policy", where)
    content = _instantiate_slot(cfg, "content_policy", where)
    response = _instantiate_slot(cfg, "response_policy", where)
    reasoning = _instantiate_slot(cfg, "reasoning_codec", where)
    cache = _instantiate_slot(cfg, "cache_policy", where)
    params = _instantiate_slot(cfg, "params_policy", where, extra_params=params_extra)
    message_assembly = _instantiate_slot(cfg, "message_assembly_policy", where)
    assistant_text = _instantiate_slot(cfg, "assistant_text_policy", where)

    api_call_timeout_s = cfg.get("api_call_timeout_s")
    api_call_retries = cfg.get("api_call_retries")
    api_call_wall_timeout_s = cfg.get("api_call_wall_timeout_s")
    empty_retry_count = cfg.get("empty_retry_count")
    reasoning_stall_retry_count = cfg.get("reasoning_stall_retry_count")
    reasoning_stall_turn_limit = cfg.get("reasoning_stall_turn_limit")
    output_length_retry_count = cfg.get("output_length_retry_count")
    parser_error_retry_count = cfg.get("parser_error_retry_count")
    tool_output_max_chars = cfg.get("tool_output_max_chars")
    reasoning_history = cfg.get("reasoning_history")
    observation_window = cfg.get("observation_window")
    observation_window_polling = cfg.get("observation_window_polling")
    default_max_turns = cfg.get("default_max_turns")
    default_agent_prompt_contract = cfg.get("default_agent_prompt_contract")
    max_context_tokens = cfg.get("max_context_tokens")
    context_watermark = cfg.get("context_watermark")
    context_note = ContextNote.from_config(cfg.get("context_note"), where)
    if context_note is not None and (max_context_tokens is None or context_watermark is None):
        raise ValueError(
            f"{where}: context_note needs max_context_tokens and context_watermark, "
            f"which say when the window counts as full; without both it would never fire."
        )
    openrouter_defaults_cfg = cfg.get("openrouter_defaults")

    return ModelCapabilities(
        schema_sanitizer=schema,
        prompt_policy=prompt,
        content_policy=content,
        params_policy=params,
        response_policy=response,
        reasoning_codec=reasoning,
        cache_policy=cache,
        message_assembly_policy=message_assembly,
        assistant_text_policy=assistant_text,
        api_call_timeout_s=float(api_call_timeout_s) if api_call_timeout_s is not None else None,
        api_call_retries=int(api_call_retries) if api_call_retries is not None else None,
        api_call_wall_timeout_s=(
            float(api_call_wall_timeout_s) if api_call_wall_timeout_s is not None else None
        ),
        empty_retry_count=int(empty_retry_count) if empty_retry_count is not None else 0,
        reasoning_stall_retry_count=(
            int(reasoning_stall_retry_count) if reasoning_stall_retry_count is not None else 1
        ),
        reasoning_stall_turn_limit=(
            int(reasoning_stall_turn_limit) if reasoning_stall_turn_limit is not None else 0
        ),
        output_length_retry_count=(
            int(output_length_retry_count) if output_length_retry_count is not None else 0
        ),
        parser_error_retry_count=(
            int(parser_error_retry_count) if parser_error_retry_count is not None else 0
        ),
        reasoning_history=_validated_reasoning_history(reasoning_history, where),
        observation_window=_validated_observation_window(observation_window, where),
        observation_window_polling=_validated_observation_window_polling(
            observation_window_polling, where
        ),
        # ``None`` is a value, not an absence: it disables the per-model cap and
        # is how a run config clears a preset's cap.
        tool_output_max_chars=validated_output_max_chars(
            tool_output_max_chars, "tool_output_max_chars", context=where
        ),
        default_max_turns=(int(default_max_turns) if default_max_turns is not None else None),
        default_agent_prompt_contract=(
            str(default_agent_prompt_contract)
            if default_agent_prompt_contract is not None
            else None
        ),
        max_context_tokens=(int(max_context_tokens) if max_context_tokens is not None else None),
        context_watermark=(int(context_watermark) if context_watermark is not None else None),
        context_note=context_note,
        openrouter_defaults=(
            OpenRouterConfig(**openrouter_defaults_cfg) if openrouter_defaults_cfg else None
        ),
    )


# ---------------------------------------------------------------------------
# Preset fingerprint helpers
# ---------------------------------------------------------------------------
#
# Downstream consumers (analytics tools, the per-trial ``task.yaml`` writer)
# need a stable, JSON-serialisable view of WHICH preset + WHICH policies
# landed on a given :class:`ModelCapabilities`. These helpers perform the
# reverse lookup: "given a capabilities instance, what preset names does the
# registry reveal?"
#
# ``params_policy`` is intentionally omitted from the fingerprint — it is a
# stateful :class:`GenerationParams` dataclass, not a single-named policy, and
# round-trips independently via ``ModelConfig`` serialisation.


def _reverse_lookup(
    instance: Any,
    registry: dict[str, type[Any]],
    slot_name: str,
) -> str:
    """Find the registry name whose class matches ``type(instance)``.

    Raises ``ValueError`` if no match — surfaces configuration drift rather
    than silently emitting a stub (AGENTS.md rule #1).
    """
    instance_cls = type(instance)
    for name, cls in registry.items():
        if cls is instance_cls:
            return name
    raise ValueError(
        f"Unknown policy instance for slot {slot_name!r}: "
        f"{instance_cls.__name__} not in registry "
        f"{sorted(registry.keys())!r}"
    )


def resolve_policy_names(capabilities: ModelCapabilities) -> dict[str, str]:
    """Reverse-lookup from policy instances on *capabilities* to registry names.

    Returns a dict shaped for ``task.yaml.model_config.<role>.resolved.*``
    consumption::

        {
            "schema_sanitizer":        "strict" | "passthrough",
            "prompt_policy":           "dict_map_hints" | "none",
            "content_policy":          "anthropic" | "openai" | "nova" | "gemini",
            "response_policy":         "standard" | "array_dict_map" | "unwrap_input",
            "reasoning_codec":         "anthropic" | "openai"
                                       | "openai_summary_replay" | "gemini" | "none",
            "cache_policy":            "anthropic_ephemeral" | "none",
            "message_assembly_policy": "null" | "nova",
            "assistant_text_policy":   "passthrough",
        }

    ``params_policy`` is omitted — it is a stateful dataclass, not a single
    named policy. Callers that need the full parameter block should serialise
    ``ModelConfig`` alongside this fingerprint.

    Raises
    ------
    ValueError
        If any slot holds a policy instance not registered in the
        corresponding name → class map. This is an explicit failure signal
        rather than a silent pass-through, per AGENTS.md rule #1.
    """
    return {
        "schema_sanitizer": _reverse_lookup(
            capabilities.schema_sanitizer, _SCHEMA_SANITIZERS, "schema_sanitizer"
        ),
        "prompt_policy": _reverse_lookup(
            capabilities.prompt_policy, _PROMPT_POLICIES, "prompt_policy"
        ),
        "content_policy": _reverse_lookup(
            capabilities.content_policy, _CONTENT_POLICIES, "content_policy"
        ),
        "response_policy": _reverse_lookup(
            capabilities.response_policy, _RESPONSE_POLICIES, "response_policy"
        ),
        "reasoning_codec": _reverse_lookup(
            capabilities.reasoning_codec, _REASONING_CODECS, "reasoning_codec"
        ),
        "cache_policy": _reverse_lookup(capabilities.cache_policy, _CACHE_POLICIES, "cache_policy"),
        "message_assembly_policy": _reverse_lookup(
            capabilities.message_assembly_policy,
            _MESSAGE_ASSEMBLY_POLICIES,
            "message_assembly_policy",
        ),
        "assistant_text_policy": _reverse_lookup(
            capabilities.assistant_text_policy,
            _ASSISTANT_TEXT_POLICIES,
            "assistant_text_policy",
        ),
    }


def resolve_context_controls(capabilities: ModelCapabilities) -> dict[str, Any]:
    """The context-control values *capabilities* actually runs under.

    Companion to :func:`resolve_policy_names` for the settings that are scalars
    rather than named policies, shaped for the same
    ``task.yaml.model_config.<role>.resolved.*`` block::

        {
            "reasoning_history":          "all" | "none" | "last",
            "observation_window":         int | None,
            "observation_window_polling": int,
            "tool_output_max_chars":      int | None,
            "max_context_tokens":         int | None,
            "context_watermark":          int | None,
            "context_note":               {"request", "resume", "max_notes"} | None,
        }

    ``reasoning_history`` is the **effective** setting, not the requested one: a
    route whose codec declares ``forced_history`` overrides the preset, and
    ``auto`` resolves against the codec. A reader comparing this against the
    requested ``model_config.<role>.capabilities.reasoning_history`` sees when
    the two differ, which is the only record that a leg asking for less replay
    ran with more.

    ``tool_output_max_chars`` is the per-model cap after a run config's override,
    an explicit ``null`` included: a config can set or clear it, and it changes
    what the agent's model reads, so two runs under different caps must not
    record the same block. It bounds the agent's loop only, where the per-tool
    caps a task declares compose with it; those belong to the task, not here.

    ``max_context_tokens`` and ``context_watermark`` say when the conversation is
    restarted, ``context_note`` how: ``null`` is the recap, a mapping the texts the
    model was given.
    """
    return {
        "reasoning_history": effective_reasoning_history(capabilities),
        "observation_window": capabilities.observation_window,
        "observation_window_polling": capabilities.observation_window_polling,
        "tool_output_max_chars": capabilities.tool_output_max_chars,
        "max_context_tokens": capabilities.max_context_tokens,
        "context_watermark": capabilities.context_watermark,
        "context_note": (
            capabilities.context_note.as_record() if capabilities.context_note is not None else None
        ),
    }


def resolve_effective_preset(model_name: str, provider: str = "") -> str:
    """Return the preset name that matched *model_name* / *provider*.

    Mirrors the first-match-wins routing in :func:`_match_preset` but returns
    only the preset identifier, never the merged config. If no ``presets:``
    entry matched, returns ``"default"`` — the same label the orchestrator
    records in ``task.yaml.model_config.<role>.resolved.effective_preset``
    when a model falls through to the base-case defaults.

    Examples
    --------
    >>> resolve_effective_preset("anthropic/claude-opus-4.7")
    'anthropic_claude_4_7'
    >>> resolve_effective_preset("openai/gpt-5.5")
    'openai_gpt5'
    >>> resolve_effective_preset("some-unknown-model")
    'default'
    """
    for preset_name, _preset in _iter_preset_matches(model_name, provider):
        return preset_name  # first match wins
    return "default"


UNCLAIMED_ROUTE_FAMILY: Final = (
    "A route-prefixed model name resolves to the 'default' preset, "
    "but its last segment matches another preset"
)


@dataclass(frozen=True)
class UnclaimedRouteFamily:
    """A route-prefixed name no preset claims, whose last segment matches preset ``family``."""

    model_name: str
    provider: str
    last_segment: str
    family: str

    @property
    def remedy(self) -> str:
        return (
            f"If preset {self.family!r} fits the model this route serves, add an overlay preset "
            f"whose match covers the full name (match: ['*/{self.last_segment}'] or match: "
            f"[{self.model_name!r}]) carrying the policies of preset {self.family!r}; or, when "
            f"the route also serves the unprefixed name, name the model {self.last_segment!r}."
        )


def unclaimed_route_family(model_name: str, provider: str = "") -> UnclaimedRouteFamily | None:
    """The preset a route-prefixed name's last segment matches, when no preset claims the name.

    Returns ``None`` when *model_name* has no ``/``, when a preset matches it
    whole, or when its last segment resolves to ``"default"`` too. Reads the
    merged table, so an overlay preset whose globs miss the route prefix counts.
    """
    if "/" not in model_name or resolve_effective_preset(model_name, provider) != "default":
        return None
    last_segment = model_name.rsplit("/", 1)[-1]
    family = resolve_effective_preset(last_segment, provider)
    if family == "default":
        return None
    return UnclaimedRouteFamily(model_name, provider, last_segment, family)


def unclaimed_route_families(
    models: Mapping[str, ModelConfig],
) -> list[tuple[str, UnclaimedRouteFamily]]:
    """``(path, finding)`` for every model config, fallbacks included, that
    :func:`unclaimed_route_family` reports. ``config validate`` and the run both give these."""
    findings: list[tuple[str, UnclaimedRouteFamily]] = []
    for path, cfg in iter_model_configs(models):
        finding = unclaimed_route_family(cfg.name, cfg.provider)
        if finding is not None:
            findings.append((path, finding))
    return findings


IGNORED_SAMPLING_PARAM: Final = (
    "A model config sets a sampling parameter its preset declares the model does not take; "
    "the value is not sent"
)

#: Already reported as ``USER_TEMPERATURE_IGNORED``.
_USER_TEMPERATURE_PATH: Final = "models.user.temperature"


class CapabilityOverrideError(ValueError):
    """A model config's capabilities do not build, at ``<path>.capabilities`` when its
    own overrides are the cause and at ``(presets)`` when a preset or overlay is."""

    def __init__(self, *, path: str, reason: str) -> None:
        self.path = path
        self.reason = reason
        super().__init__(f"{path}: {reason}")

    def __reduce__(self) -> tuple[Callable[..., CapabilityOverrideError], tuple[str, str]]:
        return _rebuild_capability_override_error, (self.path, self.reason)


def _rebuild_capability_override_error(path: str, reason: str) -> CapabilityOverrideError:
    return CapabilityOverrideError(path=path, reason=reason)


_PRESETS_PATH: Final = "(presets)"


def _capabilities_or_error(
    path: str, cfg: ModelConfig
) -> ModelCapabilities | CapabilityOverrideError:
    """The capabilities *cfg* builds, or why they do not, blamed on its ``capabilities``
    block only when the same name and provider build without it."""
    overrides = cfg.capabilities or {}
    reason = _unrecognised_override_keys(overrides)
    if reason is not None:
        return CapabilityOverrideError(path=f"{path}.capabilities", reason=reason)
    try:
        return build_capabilities(cfg.name, cfg.provider, overrides=overrides)
    except (ValueError, TypeError) as err:
        failure = err
    try:
        build_capabilities(cfg.name, cfg.provider)
    except (ValueError, TypeError) as err:
        return CapabilityOverrideError(path=_PRESETS_PATH, reason=str(err))
    return CapabilityOverrideError(
        path=f"{path}.capabilities",
        reason=(
            f"the overrides {sorted(overrides)} do not build for {cfg.name!r} "
            f"(provider {cfg.provider!r}): {failure}"
        ),
    )


def capability_override_errors(
    models: Mapping[str, ModelConfig],
) -> list[tuple[str, CapabilityOverrideError]]:
    """Every model config, fallbacks included, whose capabilities do not build, whether
    or not the run ever builds that role or sets a sampling value; a preset or overlay
    conflict several configs share is named once.

    ``config validate`` reports each as an ERROR at the error's ``path``, and
    ``run`` / ``prepare`` / ``worker`` refuse to start naming all of them.
    """
    errors: list[tuple[str, CapabilityOverrideError]] = []
    named: set[str] = set()
    for path, cfg in iter_model_configs(models):
        built = _capabilities_or_error(path, cfg)
        if isinstance(built, CapabilityOverrideError) and str(built) not in named:
            named.add(str(built))
            errors.append((path, built))
    return errors


@dataclass(frozen=True)
class IgnoredSamplingParam:
    """An explicit ``temperature`` / ``top_p`` the capabilities built for its config drop."""

    field: SamplingParam
    model_name: str
    provider: str
    preset: str

    @property
    def remedy(self) -> str:
        return (
            f"Remove the key, or, for a transport that accepts it, set "
            f"capabilities: {{supports_sampling_params: true}} on this model config "
            f"(preset {self.preset!r} declares supports_sampling_params: false)"
        )


_REPORTED_SAMPLING_FIELDS: Final[tuple[SamplingParam, ...]] = ("temperature", "top_p")


def ignored_sampling_params(
    models: Mapping[str, ModelConfig],
) -> list[tuple[str, IgnoredSamplingParam]]:
    """``("<path>.<field>", finding)`` for every explicit, non-null ``temperature`` or
    ``top_p``, fallbacks included, that the config's capabilities, its own
    ``capabilities`` overrides applied, would not send. ``config validate`` and the
    run both give these.

    A config whose capabilities do not build is :func:`capability_override_errors`'s
    finding and is passed over here."""
    findings: list[tuple[str, IgnoredSamplingParam]] = []
    for path, cfg in iter_model_configs(models):
        explicit = [
            field
            for field in _REPORTED_SAMPLING_FIELDS
            if field in cfg.model_fields_set
            and getattr(cfg, field) is not None
            and f"{path}.{field}" != _USER_TEMPERATURE_PATH
        ]
        if not explicit:
            continue
        capabilities = _capabilities_or_error(path, cfg)
        if isinstance(capabilities, CapabilityOverrideError):
            continue
        preset = resolve_effective_preset(cfg.name, cfg.provider)
        findings.extend(
            (f"{path}.{field}", IgnoredSamplingParam(field, cfg.name, cfg.provider, preset))
            for field in explicit
            if capabilities.params_policy.declines_sampling_param(field)
        )
    return findings


def _check_class_names_resolve() -> None:
    """Refuse to boot on any bundled preset whose policy name is unresolvable.

    Walks the bundled ``model_presets.yaml`` (``default`` block, every entry
    under ``presets``, every entry under ``providers``) and for every slot
    whose registry lives in ``_POLICY_REGISTRIES``, asserts that the referenced
    policy name — either a bare string (``schema_sanitizer: gemini``) or the
    ``name`` key of a ``{name, params}`` mapping — is a key of the merged
    registry. Unresolved names raise :class:`RuntimeError` naming every
    offending ``(where, slot, policy)`` triple with a closest-match suggestion
    drawn from the registry's live keyset.

    Runs after :func:`_merge_out_of_tree_policy_registrations` so the check
    covers both engine defaults and ``tolokaforge-models`` registrations. A
    second check at run start would duplicate the failure surface without
    adding coverage — this is the sole class-name gate.

    See ADR-0030 § "Install-time validation".
    """
    bundled = _load_bundled_presets()
    unresolved: list[tuple[str, str, str, list[str]]] = []

    def _walk_block(block: dict[str, Any] | None, where: str) -> None:
        if not block:
            return
        for slot, value in block.items():
            registry = _POLICY_REGISTRIES.get(slot)
            if registry is None:
                continue
            if isinstance(value, str):
                policy_name: str | None = value
            elif isinstance(value, dict):
                raw_name = value.get("name")
                if raw_name is None or not isinstance(raw_name, str):
                    # Malformed shape — dict slot value without a string
                    # ``name`` key. `_check_block`'s overlay validator
                    # fails loud on the overlay path; the bundled file
                    # goes through this walk instead, so surface the
                    # same class of error here.
                    unresolved.append(
                        (
                            where,
                            slot,
                            f"<malformed slot value: {value!r}>",
                            [],
                        )
                    )
                    continue
                policy_name = raw_name
            else:
                # Shape neither string nor dict — same as above, the
                # bundled file's overlay validator does not run against
                # the bundled path so this gate must catch it.
                unresolved.append(
                    (
                        where,
                        slot,
                        f"<malformed slot value type {type(value).__name__}: {value!r}>",
                        [],
                    )
                )
                continue
            if policy_name in registry:
                continue
            sorted_registry = sorted(registry)
            close = difflib.get_close_matches(policy_name, sorted_registry, n=3, cutoff=0.6)
            unresolved.append((where, slot, policy_name, close))

    _walk_block(bundled.get("default"), "default")
    for preset_name, block in (bundled.get("presets") or {}).items():
        _walk_block(block, f"presets.{preset_name}")
    for provider_name, block in (bundled.get("providers") or {}).items():
        _walk_block(block, f"providers.{provider_name}")

    if not unresolved:
        return

    lines: list[str] = []
    for where, slot, name, matches in unresolved:
        hint = (
            f"did you mean {matches}?" if matches else f"known: {sorted(_POLICY_REGISTRIES[slot])}"
        )
        lines.append(f"{where} slot={slot} policy={name!r} — {hint}")
    details = "\n  ".join(lines)
    raise RuntimeError(
        "tolokaforge-models references policy classes the engine + models "
        "registry does not resolve:\n  "
        + details
        + "\nUpgrade the engine, downgrade tolokaforge-models, or land the "
        "missing policy class."
    )


# ``_check_minimum_engine_version`` already fired before the merge-loader
# (see top of module); ``_check_class_names_resolve`` runs after all
# registrations are in place so the walk sees the merged registries.
_check_class_names_resolve()
