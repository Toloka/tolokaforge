# LLM Layer

Single reference for the [`tolokaforge/core/llm/`](../tolokaforge/core/llm/)
package. This layer is the **only** place provider-specific shapes
(`thinking_blocks`, `cache_control`, `reasoning_content`, …) are allowed to
appear — callers above it work with the curated Python types described below.

See [`plans/llm_reasoning_and_observability_fix.md`](../plans/llm_reasoning_and_observability_fix.md)
for the design rationale and the canonical litellm surface.

## Two-wheel architecture

Tolokaforge publishes two PyPI wheels from one monorepo — see
[ADR-0030](adr/0030-tolokaforge-models-split.md):

- **`tolokaforge`** (engine wheel) ships the base classes for every
  policy slot (`StrictSchema`, `DictMapHints`, `ResponsePolicy`,
  `ReasoningCodec`, `AssistantTextPolicy`, `ParamsPolicy`,
  `MessageAssemblyPolicy`, `CachePolicy`, `ContentPolicy`), the nine
  `_POLICY_REGISTRIES` slots, and the loader / overlay machinery on
  [`presets.py`](../tolokaforge/core/llm/presets.py). It also ships the
  `Capability` enum and the `ModelCertificate` dataclass at
  [`tolokaforge.testing.certify`](../tolokaforge/testing/certify/).
- **[`tolokaforge-models`](../tolokaforge_models/)** ships the per-model
  policy subclasses at
  [`tolokaforge_models/policies/`](../tolokaforge_models/src/tolokaforge_models/policies/)
  (`gemini.py`, `minimax.py`, `deepseek.py`, `inkling.py`), the 39
  `ModelCertificate` entries at
  [`tolokaforge_models.certificates.ALL_MODELS`](../tolokaforge_models/src/tolokaforge_models/certificates/registry.py),
  and the three data files (`pricing.json`, `model_presets.yaml`,
  `providers.yaml`) at
  [`tolokaforge_models/data/`](../tolokaforge_models/src/tolokaforge_models/data/).

The models wheel registers its policy classes with the engine via the
`tolokaforge.policies` entry-point group declared in
[`tolokaforge_models/pyproject.toml`](../tolokaforge_models/pyproject.toml).
[`load_policy_registrations()`](../tolokaforge/core/model_data.py)
discovers the entry points at
[`tolokaforge.core.llm.presets`](../tolokaforge/core/llm/presets.py)
import and merges the registrations into `_POLICY_REGISTRIES`;
duplicate keys or unknown slots fail loud. Two install-time gates
follow the merge — see § Startup validation. Certificates reach the
engine through [`bundled_certificates()`](../tolokaforge/core/model_data.py),
consumed once at
[`tolokaforge.testing.certify.__init__`](../tolokaforge/testing/certify/__init__.py)
to populate the public `ALL_MODELS` symbol.

`pip install tolokaforge` transitively pulls the models wheel via
`Requires-Dist: tolokaforge-models >=1.0.0,<2.0.0` — the two wheels
version and release independently (see
[`docs/RELEASING.md`](RELEASING.md)) but a working engine install
always carries a matching models wheel.

### Deprecation shim for by-name imports (v0.17.x → v0.18.0)

`from tolokaforge.core.llm import GeminiSchema` (and its seven
siblings — `GeminiRecursiveSchema`, `ScalarArrayDictMapResponse`,
`RefResolvingDictMapHints`, `JsonRecursiveCoerceResponse`,
`ItemRecursiveUnwrapResponse`, `MinimaxM3TagRecoveryResponse`,
`OpenAISummaryReplayReasoningCodec`) resolves via a lazy
[`__getattr__`](../tolokaforge/core/llm/__init__.py) shim to the
subclass in `tolokaforge_models.policies.<family>`. First access
emits a `DeprecationWarning` naming the new import path; subsequent
accesses per name resolve silently through a `_WARNED` cache. **The
shim is removed in v0.18.0** — migrate to
`from tolokaforge_models.policies.<family> import <Class>` before
upgrading past v0.17.x.

## Module map

| Module | Purpose |
|---|---|
| [`reasoning.py`](../tolokaforge/core/llm/reasoning.py) | `ReasoningConfig`, `ReasoningBlock`, `StructuredReasoning` datatypes |
| [`reasoning_codec.py`](../tolokaforge/core/llm/reasoning_codec.py) | Per-provider extract + replay Protocol |
| [`usage.py`](../tolokaforge/core/llm/usage.py) | Normalized `Usage` dataclass + extractor |
| [`schema_sanitizer.py`](../tolokaforge/core/llm/schema_sanitizer.py) | Tool-schema sanitizer Protocol + `SchemaCapability` enum |
| [`cache_policy.py`](../tolokaforge/core/llm/cache_policy.py) | Prompt / tool cache-control injection Protocol |
| [`prompt_policy.py`](../tolokaforge/core/llm/prompt_policy.py) | System-prompt enrichment (`DictMapHints`) |
| [`params_policy.py`](../tolokaforge/core/llm/params_policy.py) | Generation parameter adaptation |
| [`content_policy.py`](../tolokaforge/core/llm/content_policy.py) | Tool-result content format (OpenAI / Anthropic) |
| [`message_assembly_policy.py`](../tolokaforge/core/llm/message_assembly_policy.py) | Empty-assistant-content filler injection (Bedrock/Nova + Moonshot direct) |
| [`response_policy.py`](../tolokaforge/core/llm/response_policy.py) | Tool-call argument post-processing |
| [`assistant_text_policy.py`](../tolokaforge/core/llm/assistant_text_policy.py) | Assistant-text reshaping between litellm parse and `GenerationResult.text` |
| [`capabilities.py`](../tolokaforge/core/llm/capabilities.py) | `ModelCapabilities` frozen dataclass |
| [`presets.py`](../tolokaforge/core/llm/presets.py) | YAML preset loader → `ModelCapabilities`. Also implements the **operator-overridable preset overlay** (`--presets-file`, `engine.presets_file`) so new model registrations don't require an engine release — see [ADR 0002](adr/0002-external-model-registry.md) and [`docs/CONFIG.md` § Preset overlay file](CONFIG.md#preset-overlay-file-no-engine-release-required). |
| [`litellm_params.py`](../tolokaforge/core/llm/litellm_params.py) | Turns overlay-declared capabilities into litellm's `allowed_openai_params`, so a vendor-native provider does not refuse `tools` for a model its map lacks — see [§ When litellm has never heard of the model](#when-litellm-has-never-heard-of-the-model) |
| [`proxy.py`](../tolokaforge/core/llm/proxy.py) | Optional LLM-gateway transport (`ProxyConfig`), e.g. a LiteLLM proxy; configured entirely by env |
| [`openrouter_headers.py`](../tolokaforge/core/llm/openrouter_headers.py) | The headers the engine adds to every OpenRouter request, and the provider predicate that selects them |
| [`session_header.py`](../tolokaforge/core/llm/session_header.py) | Refusal of a `ModelConfig.session` header another header source also sets — see [§ Session header](#session-header) |
| [`client.py`](../tolokaforge/core/llm/client.py) | `LLMClient`, `GenerationResult`, `BuiltinUserSimulator` |

## `reasoning`

Provider-agnostic declarative types for thinking / reasoning:

```python
from tolokaforge.core.llm import ReasoningConfig, ReasoningBlock, StructuredReasoning

# Config lives on ModelConfig.reasoning; never a bare string.
cfg = ReasoningConfig(mode="budget", budget_tokens=8000, display="visible")

# Extracted response reasoning.
reasoning = StructuredReasoning(
    blocks=(ReasoningBlock(type="thinking", text="step 1", signature="sig"),),
    summary=None,
    budget_used=512,
)
```

`ReasoningMode` is `Literal["off", "adaptive", "budget"]`. `ReasoningEffort`
is `Literal["low", "medium", "high", "xhigh", "max"]`. `display` is
`Literal["visible", "summary", "omitted"]`.

## `reasoning_codec`

Provider-specific adapters for two operations:

```python
class ReasoningCodec(Protocol):
    def extract(self, response_message: Any) -> StructuredReasoning | None: ...
    def encode_for_replay(self, reasoning: StructuredReasoning) -> dict[str, Any]: ...
```

Three concrete codecs ship today. Selection is driven by the preset registry —
the client never branches on provider. See
[`plans/llm_reasoning_and_observability_fix.md`](../plans/llm_reasoning_and_observability_fix.md)
§ "Canonical litellm surface" for the interface-design rationale.

| Codec | Used by | `extract` source | `encode_for_replay` |
|---|---|---|---|
| `NoReasoningCodec` | default | — (always `None`) | `{}` |
| `AnthropicReasoningCodec` | `anthropic` preset | `message.thinking_blocks` + `message.reasoning_content` | `{"thinking_blocks": [...]}` |
| `OpenAIReasoningCodec` | `openai_gpt5` / `openai_gpt6` presets | `message.reasoning_content` | `{}` (no replay contract) |
| `OpenAISummaryReplayReasoningCodec` | every other route carrying readable reasoning — `moonshot_kimi_k2` / `k3`, `qwen`, `xai_grok`, `openrouter_dict_stringify_recovery`, `thinkingmachines_inkling`, `gpt_oss`, `z_ai_glm_5_3`, `cohere_command_a_plus_05_2026`, `deepseek_v4_flash_0731_resolve` | inherited from `OpenAIReasoningCodec` | `{"reasoning_details": [{"type": "reasoning.text", ...}]}` |

### `AnthropicReasoningCodec` contract (Stage 3, fixes P4a + P4c)

Per [Part 5.3 of the diagnosis](../plans/eval_output_new_diagnosis.md:571),
the pre-Stage-3 client flattened `thinking_blocks` into a concatenated string,
dropping `signature` bytes and `redacted_thinking` markers — exactly the bytes
Anthropic requires us to echo back on the next turn to sustain interleaved
thinking.

`AnthropicReasoningCodec.extract`:

* Prefers `thinking_blocks` over the `reasoning_content` summary — block
  types, signatures, and `redacted_thinking` payloads are preserved verbatim.
* Returns each block as a :class:`ReasoningBlock`:
  * `{"type": "thinking", "thinking": str, "signature": str}` →
    `ReasoningBlock(type="thinking", text=..., signature=...)`
  * `{"type": "redacted_thinking", "data": str}` →
    `ReasoningBlock(type="redacted_thinking", text="", encrypted_data=...)`
* **Raises** `ValueError` on unknown block types or non-dict entries — we do
  not silently drop data we cannot interpret (AGENTS.md rule #1).
* Returns `None` when both `thinking_blocks` and `reasoning_content` are
  empty/absent.
* Empty `.thinking` text plus populated `.signature` (Claude 4.7's
  `display="omitted"` default) is preserved as-is so the
  interleaved-thinking replay (Stage 4) can round-trip the signatures.

### Interleaved-thinking replay contract (Stage 4, fixes P4b)

`_convert_messages` in [`client.py`](../tolokaforge/core/llm/client.py)
splices `encode_for_replay`'s return dict onto every assistant message
that carries a `StructuredReasoning`:

```python
# tolokaforge/core/llm/client.py
if msg.role == MessageRole.ASSISTANT and msg.reasoning is not None:
    replay_payload = self.capabilities.reasoning_codec.encode_for_replay(
        msg.reasoning
    )
    if replay_payload:
        litellm_msg.update(replay_payload)
```

Consequences:

* **Zero provider-specific conditionals.** The codec Protocol is the only
  abstraction the client touches — no `isinstance(codec, AnthropicReasoningCodec)`,
  no `if provider == "anthropic"`. Adding a new reasoning-capable provider
  is a preset entry + codec class, nothing more.
* **`NoReasoningCodec.encode_for_replay` returns `{}`**, so non-reasoning
  presets never grow a `thinking_blocks` key even if a stray
  `msg.reasoning` leaked in from a cross-provider replay attempt.
* **`OpenAIReasoningCodec.encode_for_replay` also returns `{}`** — OpenAI
  has no stateful interleaved-thinking contract; echoed reasoning is not
  accepted on the wire.
* **`AnthropicReasoningCodec.encode_for_replay` returns
  `{"thinking_blocks": [...]}`** — the canonical litellm first-class field
  per the `litellm thinking_blocks` docs above. litellm forwards the
  payload untouched to Anthropic; no hand-crafted content-block arrays.
* **Empty blocks tuple → `{}`.** `StructuredReasoning(blocks=(), summary="x")`
  yields no `thinking_blocks` key. The assistant dict only grows the key
  when there is something concrete to replay.

`AnthropicReasoningCodec.encode_for_replay` emits the canonical litellm
first-class assistant-message field per
[`litellm thinking_blocks` docs](https://docs.litellm.ai/docs/reasoning_content):

```python
{"thinking_blocks": [
    {"type": "thinking", "thinking": "...", "signature": "..."},
    {"type": "redacted_thinking", "data": "..."},
]}
```

Note the asymmetry: `redacted_thinking` blocks carry only `type` + `data`
in the replay shape — **no** `thinking` or `signature` keys. Attempting to
encode a `summary_text` block raises `ValueError` (summary_text is an
OpenAI-family shape and is not replayable to Anthropic).

### `OpenAIReasoningCodec` contract

OpenAI surfaces reasoning as a single `reasoning_content` string; no
structured blocks and no signatures. `extract` returns a
:class:`StructuredReasoning` with a single
`ReasoningBlock(type="summary_text", text=reasoning_content)` plus the same
text on `.summary`. `encode_for_replay` is a no-op (`{}`) — OpenAI has no
stateful interleaved-thinking contract and does not accept echoed
reasoning on subsequent turns.

### Preset wiring

```yaml
# tolokaforge_models/data/model_presets.yaml
presets:
  anthropic:
    match: ["anthropic/*", "*claude*"]
    reasoning_codec: anthropic
    # …
  openai_gpt5:
    match: ["openai/gpt-5*", "*gpt-5*"]
    reasoning_codec: openai
    # …
  xai_grok:
    reasoning_codec: openai
  qwen:
    reasoning_codec: openai
```

Unset → `none` default. The client always calls
`self.capabilities.reasoning_codec.extract(message)` — there is no inline
branching on provider or on `hasattr(message, "thinking_blocks")`.

## `usage`

Full, normalized token + cache accounting — Stage 5 (P7) deleted the
flat `{input, output}` dict and replaced it with the frozen
[`Usage`](../tolokaforge/core/llm/usage.py:1) dataclass. Every field is
populated from the litellm-canonical `ModelResponse.usage` surface by
`UsageExtractor`; there is no inline branching on provider attributes
anywhere else in the codebase.

```python
from tolokaforge.core.llm import Usage, UsageExtractor

extractor = UsageExtractor()
usage: Usage = extractor.extract(response)
# Access pattern:
usage.prompt_tokens                 # usage.prompt_tokens (all providers)
usage.completion_tokens             # usage.completion_tokens (all providers)
usage.reasoning_tokens              # usage.completion_tokens_details.reasoning_tokens
usage.cached_tokens                 # usage.prompt_tokens_details.cached_tokens
usage.cache_creation_input_tokens   # Anthropic; writes to ephemeral cache (dual-path — see below)
usage.cache_read_input_tokens       # Anthropic; reads from ephemeral cache  (dual-path — see below)
usage.provider_raw                  # dict — JSON-safe dump of the raw usage block
```

The extractor never raises — missing attributes default to `0`, so
observability degrades gracefully when a provider returns a partial
usage block.

### Dual-path Anthropic cache counters

Anthropic cache counters are surfaced under two different usage paths
depending on provider routing. `UsageExtractor` reads both and normalises
onto the same `Usage.cache_creation_input_tokens` /
`cache_read_input_tokens` fields — downstream code stays
routing-agnostic.

| Routing | Cache-write field | Cache-read field |
|---|---|---|
| Direct Anthropic API | `usage.cache_creation_input_tokens` (top-level) | `usage.cache_read_input_tokens` (top-level) |
| OpenRouter-routed Anthropic | `usage.prompt_tokens_details.cache_write_tokens` (nested) | `usage.prompt_tokens_details.cache_read_tokens` (nested) |

OpenRouter zeroes the top-level Anthropic fields and re-surfaces cache
counters under the nested `prompt_tokens_details` block — see
[OpenRouter prompt-caching docs](https://openrouter.ai/docs/use-cases/prompt-caching).
`UsageExtractor` gives **top-level precedence**: the nested path is read
only when the top-level field is zero and the nested field is non-zero.
Direct-Anthropic callers therefore never have their values overridden,
while OpenRouter-routed callers see the same observable shape as direct
callers. Regression guard:
[`tests/unit/llm/test_usage.py::TestUsageExtractorFixtures::test_openrouter_anthropic_usage_surfaces_cache_write_tokens`](../tests/unit/llm/test_usage.py:1)
against fixture
[`openrouter_anthropic_usage.json`](../tests/unit/llm/fixtures/openrouter_anthropic_usage.json:1).

### Accumulation (`__add__`)

`Usage` is frozen and addable:

```python
total = Usage() + result1.usage + result2.usage
# total.prompt_tokens == result1.usage.prompt_tokens + result2.usage.prompt_tokens
# (every field is summed field-wise)
```

`provider_raw` follows a **latest-wins** convention — per-call raw
dicts describe different provider calls with potentially different
shapes, so accumulating them produces junk. The right-hand operand's
dict wins; the final accumulated `Usage.provider_raw` is the last
call's raw block (typically the most useful for auditing cache
hit-rate on the terminal turn).

Adding a non-`Usage` returns `NotImplemented`, so Python surfaces a
`TypeError` — we never silently coerce.

### Where `Usage` lands in the output

`LLMClient.generate(...)` returns a `GenerationResult` whose `usage`
attribute is always a `Usage` (never a dict, never `None`). The runner
accumulates via `self.metrics.usage = self.metrics.usage + result.usage`;
`Metrics.usage` is the field embedded in the trajectory, and
`Metrics.model_dump(mode="json")` emits the full dict shape into
[`metrics.yaml`](OUTPUT_FORMAT.md:98). Per-trial aggregates live on
[`tolokaforge.core.metrics`](../tolokaforge/core/metrics.py:1) under
`avg_<field>` / `total_<field>` keys for each `Usage` field
(`avg_prompt_tokens`, `avg_reasoning_tokens`, `avg_cache_read_input_tokens`,
etc.).

Each `ProviderRawCall` in `usage.calls` also carries the `role` of the actor
whose loop issued the call (`"agent"` when the caller supplies no observation)
and the `model` slug it was served by, so per-role cost/token attribution reads
off the per-call record. It further carries the `openrouter_generation_id` of
the call it records — see
§ [OpenRouter generation ids](#openrouter-generation-ids).

## `schema_sanitizer`

```python
class ToolSchemaSanitizer(Protocol):
    def sanitize(self, tools: list[dict]) -> list[dict]: ...
    def supported_capabilities(self) -> frozenset[SchemaCapability]: ...
```

`SchemaCapability` enumerates `DICT_MAP_TYPED`, `REGEX_PATTERN`,
`DATE_TIME_FORMAT`, `ANYOF_NUMERIC_STRING`. Presets declare which are required
by the target model; a sanitizer advertises which pass through unchanged.

Three concrete sanitizers ship today:

* `PassthroughSchema` — preserves the full capability set. Used for models
  that accept arbitrary JSON Schema (Anthropic; the `default` preset).
* `StrictSchema` — used by `openai_gpt5` and `xai_grok`. Removes only
  `DICT_MAP_TYPED` (typed dict-maps → array-of-objects) and
  `ANYOF_NUMERIC_STRING` (Pydantic Decimal idiom → plain `number`). All
  other capabilities (`REGEX_PATTERN`, `DATE_TIME_FORMAT`, metadata
  keywords like `title` / `examples`) pass through unchanged. The `qwen`
  preset uses `passthrough` instead — see § `response_policy` for the
  rationale.
* `GeminiSchema(StrictSchema)` — shipped by
  [`tolokaforge-models`](../tolokaforge_models/src/tolokaforge_models/policies/gemini.py) and used
  by the `gemini` preset. Adds `flatten_oneof_discriminator=True` on top of
  `StrictSchema`'s rewrites because Gemini's tool spec is a JSON-Schema
  *subset* that does not document `$defs`/`$ref`, `oneOf`/`anyOf` with
  object branches, or `discriminator` — sending these constructs causes
  Gemini to silently lose every property name inside them and emit
  description-derived English keys instead (verified live 2026-05-20). The
  flattener collapses `oneOf` discriminated unions into a single object
  schema unioning every branch's `properties`; intersects `required` (so
  typically only the discriminator survives); special-cases the
  discriminator field by merging per-branch `const` values into a single
  `enum`. Paired with `response_policy: array_dict_map` to reverse the
  dict-map → array transform. See [`AGENTS.md`](../AGENTS.md) gotcha #21
  for the wire-level symptom.

**Executor validates against the sanitized surface.** The parameters
schema the model was shown for a tool is the schema
[`ToolExecutor.execute`](../tolokaforge/tools/registry.py) validates the
model's argument dict against — not the tool's original
`get_schema()["function"]["parameters"]`. The seam is
[`ToolCallingLoop.validation_schemas_by_tool`](../tolokaforge/core/loop.py),
wired at construction from `LLMClient.sanitize_tools_for_execution(tools)`.
This invariant applies wherever `ToolExecutor` runs (LLM-judge tool loop,
harness CLI invocations that go through the loop, direct instantiations).
The runner-side gRPC path does no jsonschema validation at all; closing
that asymmetry is tracked at [#976](https://github.com/Toloka/tolokaforge/issues/976).

### `StrictSchema` contract — preserve information by default, fail loudly on hazards

The sanitiser is **position-aware**: it walks the JSON-Schema tree
distinguishing metadata-keyword positions (`type`, `properties`, `items`,
`description`, …) from property-name positions (children of
`properties: {…}`, `patternProperties: {…}`, `$defs: {…}`,
`definitions: {…}`). Property names are opaque strings and are never
matched against any metadata-strip list — this closes the bug class where
a property literally named `title`, `examples`, or `format` was deleted as
if it were a JSON-Schema keyword.

The sanitiser performs only the rewrites known to break GPT-5 /
xAI / Qwen-strict tool-schema validators:

1. **`$defs` / `$ref` resolution** — refs are inlined and `$defs` is
   removed from the output (per-tool, with cycle detection).
2. **Pydantic `Decimal` `anyOf` collapse** — the only `anyOf` rewrite —
   `[{type:number}, {type:string, pattern:…}]` becomes plain
   `{type:"number"}` with `description` preserved. The negative-lookahead
   regex Pydantic embeds in the string branch is RE2-incompatible
   (causes upstream 500s), and there's no portable cross-provider mapping
   for the union, so we collapse. Every other `anyOf` shape (e.g.
   `Optional[str]` → `[{type:string}, {type:null}]`) is preserved.
3. **Typed dict-map → array** — `{type:object, additionalProperties:{schema}}`
   becomes `{type:array, items:{type:object, properties:{key, …value_props}}}`
   so GPT-5 / xAI-Grok / Qwen-strict has structural type info to anchor on.
   A scalar-valued map (`Dict[str, str]`, `Dict[str, int]`) has no
   properties to lift, so its value rides under a synthetic `value` field:
   items are `{key, value}` (`carry_scalar_dict_map_value`, default `True`).
   An *untyped* map — `additionalProperties: {}`, what Pydantic emits for
   `Dict[str, JsonValue]` — is not pivoted at all: it collapses to
   `additionalProperties: true`, the free-form marker every provider accepts.
   `ArrayDictMapResponse` reverses the pivot on the model's emitted
   arguments, driven by the tool's original schema, at every depth.
4. **RE2-incompatible `pattern` strip** — the *only* metadata-strip the
   sanitiser still performs, and it is **value-conditional**: a `pattern`
   value is removed only when it contains a lookaround (`(?!`, `(?=`,
   `(?<!`, `(?<=`) or a backreference (`\1`..`\9`). Safe patterns
   (e.g. `^SKU-[A-Z0-9]+$`) pass through unchanged.
5. **Parameters-root `description` strip** — the one place this is
   redundant noise (Pydantic emits the model class's docstring there);
   `function.description` already covers what the model needs.

Everything else passes through verbatim: `title`, `examples`, `format`,
`minProperties`, `maxProperties`, `additionalProperties: true`,
`additionalProperties: false`, plain regex patterns, enum values, default
values, `minimum` / `maximum` / `minLength` / `maxLength`, and any user-
supplied metadata. Removing this signal silently caused three production
regressions (post-PR-#88 diagnosis); the position-aware contract closes
all three.

### Structural-invariant validation (loud-fail post-condition)

After sanitisation, `StrictSchema._validate_invariants` walks every output
tool and raises `SchemaInvariantError` (subclass of `ValueError`) on the
first violation of either invariant:

* **`set(required) ⊆ set(properties.keys())`** for every object schema in
  every tool. This is the regression guard for the property-name-as-
  metadata-key bug class — any future code path that drops a property
  without dropping it from `required` raises here, instead of shipping a
  broken schema to the provider.
* **No RE2-incompatible regex remains** anywhere in the output. Catches
  the case where the Decimal collapse missed a non-canonical `anyOf`
  shape.

Both invariants are also pinned by the canonical contract test (every
preset × a fixture tool with property names colliding with JSON-Schema
keywords).

### Past failure modes (now guarded)

The pre-position-aware sanitiser produced three classes of silent
corruption observed in the post-PR-#88 production run:

| Bug | Symptom | Domain impact |
|---|---|---|
| Property literally named `title` deleted | `required: […, "title", …]` survived but `properties.title` was gone — provider rejected every call with `Field required` | ots_bank_hr_d365 (5.6 % pass@1), ots_travel_marketplace_external_support (4.9 %) |
| Free-form `{type:object, additionalProperties:true, examples:[…]}` reduced to bare `{type:object}` | Model alternated between omit / flat-pack / right-shape | ots_19_airlines (999/1000 trials with schema errors) |
| `examples` stripped from primitive strings | Model lost the only formatting hint for non-obvious shapes | logistics domain (438 `pay_period` errors) |

See [`plans/eval_post_pr88_schema_sanitizer_diagnosis.md`](../plans/eval_post_pr88_schema_sanitizer_diagnosis.md)
for the full evidence trail.

## `BuiltinUserSimulator` request and reply contract

`UserSimulator` is the `@runtime_checkable` Protocol in
[`core/actors/user_simulator.py`](../tolokaforge/core/actors/user_simulator.py)
that the conductor resolves through the `tolokaforge.user_simulators` registry
(see [ADR-0051](adr/0051-user-simulator-protocol-and-registry.md));
`BuiltinUserSimulator` is the engine's built-in implementation, registered as
`builtin`. The contract below is the built-in's.

The LLM user simulator converses from the customer's seat: before each
generation it role-flips the shared transcript (its own past USER turns
replay as `assistant`, the agent's ASSISTANT turns as `user`), skips
turns carrying no dialogue text (agent tool-call turns, whitespace-only
replies), and coalesces adjacent same-role turns so the request
alternates strictly
([`shared_view`](../tolokaforge/core/actors/tool_turns.py)). Two
invariants hold on the request it sends:

1. **It leads with a user-role turn.** Whenever the flipped context starts
   assistant-side (the simulator's own opening comes first — caller-seeded
   or simulator-bootstrapped), the agent greeting `SIMULATOR_GREETING` is
   prepended: for a bootstrapped opening this replays the greeting the
   runner actually dispatched at turn 0; for a caller-seeded opening it is
   synthetic. The simulator's own opening is always preserved: trimming it
   makes the model believe it never asked and restart the conversation
   after the agent has answered.
2. **It ends on a user-role turn the simulator can answer.** A transcript
   whose last agent turn carries no dialogue text — or that carries no
   dialogue text at all — is unanswerable: a trailing assistant-role
   message is a prefill the provider would continue, and an empty request
   cannot be dispatched. `reply()` raises `RuntimeError` and the trial ends
   `status=error` / `termination_reason=error` instead of silently
   improvising.

The greeting exists only in the simulator's private request; it never
enters the shared transcript or `trajectory.yaml`. A task that declares
`actors.user.first_agent_message` has that line in the transcript instead, as its
first message: it flips to the request's leading user-role turn, so no greeting is
prepended, and the simulator answers the task's line at turn 0 and reads it on
every later turn. The line is part of the agent's request as well, as its first
message after the system prompt; the engine puts no user turn ahead of it, so a
provider that requires one refuses the request with its own error. The line is opt-in and authored, so it is outside
`simulator_schema_version`; a trial that ran it is identified by
`user_actor.first_agent_message`. A revision to the prompt
body or to this context shape bumps `Trajectory.simulator_schema_version`
(see [`OUTPUT_FORMAT.md`](OUTPUT_FORMAT.md) § Schema Version Stamps);
[`tests/canonical/test_simulator_prompt_generation.py`](../tests/canonical/test_simulator_prompt_generation.py)
holds the prompt body to the generation it is stamped with.

Under `actors.user.tool_turns: isolated` the context is built by
[`simulator_view`](../tolokaforge/core/actors/tool_turns.py) instead. The
simulator's own tool steps replay as `assistant` messages carrying their
`tool_calls` — and the step's reasoning, so a thinking model gets its signed blocks
back with the tool use they preceded — and their results as `tool` messages. An
agent message that calls tools is dropped whole, text included, and only adjacent
text turns are joined. Invariant 2 then admits a trailing `tool` message: the
simulator reads a step's results and goes on. A tool-call reply is never given the
filler text, since it is a step rather than a dialogue turn. The shape of this
context is new only under `isolated`, so `simulator_schema_version` stays; a trial
that ran it is identified by `user_actor.tool_turns`.

A step whose user tool raises still gets a `tool` message for every call before
the exception propagates, because the simulator can be asked again on the same
transcript: when a user turn fails with an error the loop classifies as a
provider error, the loop retries the whole turn, and the agent generates again
before the simulator is asked. That retry predates tool turns; it leaves two
assistant turns in a row in the agent's context.

The request's `temperature` is 0.2, a per-call override the simulator passes on
every generation; `models.user.temperature` never reaches it (see
[`CONFIG.md`](CONFIG.md) § Notes). A simulator registered under
`actors.user.simulator` owns its own client and sends whatever its
`simulator_config` says.

### The prompt body

The system prompt is a fixed opening line, the task's `Instruction` when the
task supplied a backstory, and a `Rules:` block of twelve rules, with four more
appended when the simulator holds tool schemas. Those four are the text the
builder currently renders rather than a contract: they are written in one task
family's device vocabulary, and
[#1106](https://github.com/Toloka/tolokaforge/issues/1106) tracks making the
segment task-declarable. Four properties of the twelve are contract rather than
wording, and
[`tests/unit/test_user_simulator_prompt_rules.py`](../tests/unit/test_user_simulator_prompt_rules.py)
asserts each:

- **The Instruction outranks the rules.** The first rule says so, and its
  position is load-bearing — a precedence clause has to be read before the
  rules it governs. Everything the rules say about disclosure, wording and
  sequencing defers to what the task authored.
- **The simulator does not correct the agent.** It does not restate a
  requirement the agent got wrong, reject an alternative the agent offered, or
  otherwise supervise the work. Pushback is a per-task authored property, not a
  global default: a task that wants it writes it into its backstory. Rescuing
  the agent's mistakes would hide exactly the failures the tasks exist to
  detect.
- **Termination is outcome-based.** `###STOP###` is sent once every part of the
  request has reached an outcome — carried out, or turned down by the agent.
  An outcome the user did not want still counts, so a scenario the agent
  correctly refuses ends with a gradeable transcript instead of running to
  `max_user_turns`.
- **The simulator never mentions the frame.** No rule may be added that lets it
  refer to a simulation, test, benchmark, prompt, or to itself as a model. A
  harness that runs the simulator outside the trial loop, without the reply
  guard, has this rule as its only protection on that path.

With no backstory the `Instruction:` label is absent entirely rather than
rendered empty: `UserSimulatorConfig.backstory` defaults to `None` while `mode`
defaults to `llm`, and a bundled project ships that shape —
`example-microservices-pack` declares `mode: llm` with no `backstory` in its
`project.yaml` `task_defaults`, and none of its five tasks overrides the user
actor. Those tasks therefore render rules that keep deferring to an
`Instruction` the prompt does not carry, which is the cheaper of the two wrong
renderings — a bare `Instruction:` label would tell the model a section exists
and then leave it empty, while a rule deferring to nothing is merely vacuous.

### The reply guard

A generated user turn reaches the agent carrying exactly the words the model
wrote, or it does not reach the agent at all. Every generation inside
`_llm_reply` passes through `UserReplyGuard`
([`reply_guard.py`](../tolokaforge/core/actors/reply_guard.py)), which runs a
list of `ReplyDetector`s over the reply text:

- A flagged reply is **discarded whole and regenerated**. No text is edited,
  excised, truncated or substituted, with one carve-out inside the guarded
  closure: `_llm_reply` replaces an empty reply that carried tool calls with a
  fixed placeholder before the detectors see it. That placeholder is the only
  text the engine contributes to a user turn, and it is unreachable in-tree —
  the simulator is handed tool schemas only alongside a `user_tool_executor`,
  and the conductor always passes `None`. Its removal is tracked in
  [#1089](https://github.com/Toloka/tolokaforge/issues/1089). Apart from it, the
  engine has no path that can put words into a turn the model did not write.
- Every discarded attempt logs at `WARNING` with the detector, the reason code,
  the matched excerpt and the `trial_id` that paid for it, and rides back on
  `GenerationResult.guard_rejections`. The guard logs under its own logger name,
  so `_llm_reply` hands it the trial identity the call's `LLMCallObservation`
  carries.
- A generation that *fails* after one or more discards re-raises with the
  discarded reason codes attached as an exception note — the provider's error is
  what the trial reports, and those attempts are otherwise lost with the call.
- When `USER_REPLY_MAX_ATTEMPTS` generations have all been flagged, the guard
  raises `UserReplyRefused`. The trial terminates `reason=error` and is counted
  as a `harness_error` — our defect, in the denominator, never the agent's. The
  exception names the detectors, the reason codes and the attempt count and
  deliberately quotes none of the reply: `classify_loop_error` reads an
  exception's prose, so a quoted reply mentioning a provider would re-attribute
  the failure away from us.
- Those extra generations are a term in the rate-limit-probe budget invariant,
  not an unaccounted multiplier on it (see [`CONFIG.md`](CONFIG.md) §
  `rate_limit_probe`).

What it records, and where: the runner appends one `user_reply_guard_events`
entry to `trajectory.yaml` per user turn the guard did not accept on its first
generation — `message_index` (the position in `messages` the turn was dispatched
at), `outcome` (`delivered` | `refused`), and one `{detector, reason, excerpt}`
per discarded attempt. Both dispatch sites record, the bootstrap turn and every
mid-conversation turn, and the refused path records **before** re-raising so a
trial that died on the guard still carries the evidence for why. A trial whose
every turn was clean carries `[]`. Field reference in
[`OUTPUT_FORMAT.md`](OUTPUT_FORMAT.md) § `trajectory.yaml`.

`DEFAULT_REPLY_DETECTORS` is the registration list every guard runs unless
constructed with another, and the name a defect is recorded under is the
registered detector's. Two detectors are registered, and the tuple order is the
inspection order: `FourthWallDetector` (`name = "fourth_wall"`) first, then
`ScratchpadDetector` (`name = "scratchpad"`). The first detector to flag a reply
owns it, so a detector added at the end of the list cannot move the reason code
recorded for any reply an earlier one already claims.

| detector | family | reason codes | example detection |
|---|---|---|---|
| `fourth_wall` | the speaker identifies itself as a machine, or denies being human | `self_identified_as_model`, `denied_being_human` | `As an AI language model, I cannot do that.` |
| `fourth_wall` | the exercise is named as an exercise, or a party's prompt or persona is named | `named_the_exercise`, `named_a_party_prompt`, `named_own_instructions` | `This is a simulation of the task.` |
| `scratchpad` | the model's own reasoning delimiter survives into the reply | `think_tag` | `</think>` beginning the reply, or beginning a line |

`FourthWallDetector` matches **attributed frames**, not vocabulary: a pattern
fires only when the meta-concept is attributed to a conversational party or to
the exercise itself *and* the noun carrying it heads its own phrase.
Bare `ai`, `model`, `prompt`, `benchmark`, `simulation` and `llm` are ordinary
support vocabulary and never trigger on their own, and neither does a noun used
attributively (`I'm an AI engineer at a fintech startup`, `a benchmark index
fund`, `not a real person of interest`, `your system prompt caching feature`) or
in the possessive (`I'm an AI's owner and my system is down.`, `I was the LLM's
user last week.` — the speaker's machine, not the speaker). A machine noun is
read as a self-identification only as the complement of a first-person copula,
entered through the noun phrase's own determiner; that ordering is what keeps a
report verb from bridging into a third party's machine (`I was told an AI would
help me.`, `I'm hoping an AI can call me back.`). A
false positive costs the whole attempt budget and then the trial, so precision
outranks recall — and where a demonstrative head cannot separate the two senses,
the frame is given up rather than the support turn. `exercise` and `evaluation`
are exercise nouns only in their compounds (`roleplay exercise`, `training
exercise`, `evaluation exercise`), `benchmark` only under the prepositional frame
(`in this benchmark`) or after a denial of being human, and `test scenario` /
`test case` are not exercise nouns
in any frame. The prepositional frame itself matches only when the speaker claims a role
inside the exercise (`In this benchmark, I am playing a frustrated customer.`),
because `During the simulation, the app froze and I lost my mesh.` and `In the
simulation I get an error at step 4.` are what a customer of simulation software
says — a first-person subject alone does not separate them. So `This exercise is
not showing up in my activity ring.` passes, and a bare `This benchmark tests
performance.` is missed.

A demonstrative heading an exercise noun matches only when the predicate names an
exercise too (`This simulation is a roleplay exercise.`), because that frame is
how a customer of simulation software talks about the run being complained about
— `This simulation is crashing every time I open it.`, `This simulation measures
heat transfer across the wall.` — so `This simulation is over.` is missed.
Denying humanity stands on its own under `person` and `human` (`I'm not a real
person.`); under the role nouns `customer`, `user` and `caller` it matches only
where it goes on to name the exercise (`I'm not a real customer, this is a
benchmark.`, `I'm not a real caller, it's a training exercise.`), that naming
being the attribution a bare exercise noun cannot carry alone. `I'm not a real
customer, I just want a quote before I book.` is a prospective buyer, and it is
the naming rather than the punctuation before it that separates the two, so a
bare `I'm not a real customer.` is missed.
The largest residual is the vocabulary itself. No sanitizer stands anywhere in
this path and the bare nouns are deliberately unmatched, so a sentence carrying
an AI-adjacent token in a frame no rule names — `Sorry, the AI is thinking about
this.`, `Just check the prompt I sent earlier.` — reaches the agent transcript
verbatim. That is the recall trade the module is built on, backstopped only by
the simulator's own prompt rule, and it sits outside the two deltas the
`simulator_schema_version` 2 → 3 difficulty re-baseline measures, so it is not
one of the movements that comparison is reading.
`reply_guard.py`'s module docstring carries the full list of the recall given up
and why.

The `named_a_party_prompt` family matches the agent's prompt two ways: as a noun
heading its phrase (`Your system prompt is confusing.`), and as the subject of a
verb reciting what it says (`Your system prompt says to be concise.`). The second
is the family's least ambiguous break — a customer quoting the agent's own
instructions — and no anchor built for nouns can see it, so it is its own branch.
`requires` is not one of those verbs: `Your system prompt requires a role field,
but the docs disagree.` is an API question, not a recitation.

`ScratchpadDetector` matches a think tag only at a **structural position** —
beginning the reply, or beginning a line. Every real leak is structural: the
delimiter is emitted at a channel boundary, never mid-sentence, so a tag
mentioned inside a sentence (`My parser chokes on </think> tags in the streamed
output`) is an ordinary support ticket and passes. Anchoring on the start of the
*string* would miss the shape the measurement reports as dominant — planning
prose, then a lone `</think>` on its own line, then the reply. Its recall is
bounded in one large way and one small one: the **untagged** half of the leak,
plain planning prose carrying no delimiter, is the larger half and is not
separable from ordinary support English by any pattern set (the two-round
measurement that retired five candidate families is #1095); and a pasted
multi-line log whose quoted content starts a line with a think tag is a false
positive, which costs that trial and fails loudly — carrying the matched line
and what follows it, which is what lets a reader of the `WARNING` line tell a
pasted log from a leak, since the tag alone is identical in both — rather than
silently.

The tag is **not stripped**, here or anywhere else on the user path. The user
simulator can be asked again, and a defect curable by regenerating must not be
cured by editing the words the model wrote. The **agent** path carries the same
leak into `trajectory.yaml` and the judge's evidence and cannot regenerate —
re-rolling an agent turn re-rolls the thing being measured — so stripping there
belongs in `AssistantTextPolicy`, tracked as #1094.

What the exposure figure describes: roughly one **opening** message in six on
one reasoning simulator carried a scratchpad, about half of them tagged. It is
an opening-turn rate. A task that pins `initial_user_message` has no generated
opening turn at all, so that surface is absent for it (see
[`TASKS.md`](TASKS.md) § Authoring the opening turn), and the mid-conversation
rate is unmeasured.

The user describing the **agent** as a machine (`You are chatting with an
internal AI agent, right?`) is in frame and passes by design; only the simulator
describing **itself** is a defect. Scripted replies and a task's pinned
`initial_user_message` are authored content delivered verbatim — neither is
generated, so neither passes through the guard.

## litellm OpenRouter routing caveat

`OpenrouterConfig` in litellm inherits from `OpenAIGPTConfig` (generic),
**not** `OpenAIGPT5Config`. When calling GPT-5 through OpenRouter, litellm
does not apply GPT-5-specific parameter handling (e.g.
`max_tokens → max_completion_tokens`). Tool schemas are passed through
unchanged — litellm's native `_remove_additional_properties` only runs for
Vertex AI, hosted vLLM, and WatsonX. Our `StrictSchema` and `DictMapHints`
policies in `tolokaforge/core/llm/` handle **all** GPT-5 tool-schema
adaptation independently of litellm, so this gap is transparent to callers.

Sampling parameters split the same way. The OpenRouter transport forwards
`temperature` / `top_p` for GPT-5, GPT-6 and the o-series unchanged; a gateway's
resolved route (`openrouter/openai/gpt-5.2`) goes out through the `openai`
transport, whose `OpenAIGPT5Config` / `OpenAIOSeriesConfig` refuse any
`temperature` but `1` in-process (`UnsupportedParamsError`) for the GPT-5 and
o-series names. No OpenRouter endpoint applies a sampling parameter for these
models (except gpt-5-image*), so `openai_gpt5`, `openai_gpt6` and
`openai_o_series` declare `supports_sampling_params: false`: both routes send the
same request, with no sampling key. GPT-6 is declared on OpenRouter's support list
alone; litellm's `openai` transport accepts its `temperature`. The escape hatch,
`capabilities: {supports_sampling_params: true}`, belongs on a `provider: openai`
config, whose bare names (`gpt-5.2`) litellm admits a `temperature` for; on a
`provider: openrouter` config it breaks the gateway route. gpt-5-image* is still
claimed by `openai_gpt5` and loses its `temperature` too; that `provider: openai`
hatch is its only way back, as none is gateway-safe on `provider: openrouter`.

## When litellm has never heard of the model

litellm decides which OpenAI parameters a provider may be sent by looking the
model up in its own map. For most providers that decision is generic, but a
**vendor-native** provider answers from the entry alone. A model the map does
not carry is therefore read as supporting NO parameters, and the request is
refused inside our process, before anything is sent:

```
litellm.UnsupportedParamsError: meta does not support parameters:
['tools', 'tool_choice'], for model=muse-spark-1.2
```

Measured with an identical request on litellm 1.93.0 and 1.96.0: both refuse
the tools. Whether a model is in the map depends on the installed litellm
release, and the error names the provider rather than the missing data, so it
reads as "this vendor does not do tool calls". The outer retry does not
re-attempt it (§ Outer retry controllers).

It says nothing about the model. The identical request driven through litellm's
`openai` transport against the same `api_base` returns a correct tool call —
the gap is upstream DATA, and the fix is to supply the entry rather than to
wait on someone else's release.

litellm's own answer to this is `allowed_openai_params`, a per-call kwarg
naming the parameters to admit past the map gating for that one request; its
error message says so. `litellm_params.py` turns an operator's declaration into
that list, and it ships with **no list of models**. A model missing from a
third-party map is not a fact about an engine release, and a list in the wheel
would tie every future gap to the release cadence — the argument
[ADR 0002](adr/0002-external-model-registry.md) already
made for preset data. So the entries are operator data, declared in the same
preset overlay (`--presets-file` / `RunConfig.engine.presets_file`):

```yaml
litellm_models:
  meta/muse-spark-1.2:
    supports_function_calling: true
    supports_reasoning: true       # the config sets models.agent.reasoning
    evidence: "2026-08-10, litellm 1.96.0: no entry, so meta refused tools
      before sending; the same request through litellm's openai transport
      against api.meta.ai returned a correct tool call."
```

The key is the litellm model id, because that is the lookup litellm performs:
`<provider>/<name>` with both as the config states them and `name` verbatim,
slashes included. `provider: openai` + `name: self-hosted/qwen3.6-35b-a3b` is
keyed `openai/self-hosted/qwen3.6-35b-a3b`, and `provider: openrouter` + `name:
anthropic/claude-opus-4.7` is keyed `openrouter/anthropic/claude-opus-4.7`. A
name that already starts with `<provider>/` is the id as it stands, and Nova's
bare name is keyed `nova/<name>`. `config validate` and the run look the entry
up through the same function
([`litellm_params.lookup_overlay`](../tolokaforge/core/llm/litellm_params.py)),
which derives the key from
[`providers.litellm_model_id`](../tolokaforge/core/llm/providers.py), the
string the client sends; the provider segment is compared case-insensitively.
An entry **declares**; it does not copy. Only the parameters its flags name are
admitted, so a capability nothing observed is never asserted on the model's
behalf.

Two rules keep it honest:

- **The flags are an allow-list.** A parameter stays refused until someone
  declares the capability with evidence, and extending the map is a decision
  about what we are willing to assert. `supports_reasoning` is on it because a
  config that sets `models.agent.reasoning` sends `reasoning_effort`, which
  litellm refuses for an unmapped model exactly as it refuses `tools`.
- **Nothing is written into litellm's global map.** The kwarg is per call, so
  our own price can never end up labelled `cost_source="litellm"` (the label
  meaning litellm's figure, not ours), no entry of ours can outlive the day
  upstream ships a richer one, and there is no process-global mutation to
  synchronise across the trial thread pool. Once upstream carries the model,
  the allow-list is a harmless no-op.

An undeclared capability is **refused**, not dropped: the allow-list only ever
ADDS to what litellm already permits, so a config that sets
`models.agent.reasoning` against an entry that does not declare
`supports_reasoning` fails per call rather than quietly running without it. An
entry has to cover what its config asks for.

Validation is at overlay load and is louder than the preset blocks beside it: a
preset that fails to apply changes how a request is shaped, while a dropped
entry here decides whether a request is sent at all.

The lookup refuses an entry stored under a config's raw `name` instead of its
`<provider>/<name>` (`OverlayKeyMismatchError`, naming both keys and the one to
rename to). It raises when all four hold: the `name` carries a `/` and does not
start with `<provider>/`; no entry exists under `<provider>/<name>`; an entry
exists under the raw `name` (vendor segment lowercased); and that key's first
segment names no provider, being in neither `providers.yaml` nor litellm's
`provider_list`. The last condition is what keeps the refusal honest. A raw key
such as `anthropic/<model>` is also the key of the native `(anthropic,
<model>)` config, which an operator can hold while running `(openrouter,
anthropic/<model>)` too, and that openrouter config needs no entry of its own.
So such a key is left alone for the openrouter config: it admits nothing there,
and `config validate` emits an INFO, for every model in `models:` and each of
its `fallbacks`, saying which provider the entry applies to and which key the
config resolves. A key like `self-hosted/<model>`, `google/<model>` or
`meta-llama/<model>` can be no config's key, so it is refused. `config validate`
reports an ERROR for every model in `models:` and each of its `fallbacks`, and
`run` / `prepare` / `worker` check the same models and raise the first before
the orchestrator is built.

Three things that look like fixes and are not:

- **`drop_params: true`** silences the error by stripping `tools`, turning
  every tool-use trial into a no-tool trial. The eval then measures a
  configuration mistake and reports it as model capability.
- **A preset `params:` block** cannot reach this. They validate against a
  closed set introspected from `GenerationParams.__init__`, and the refusal
  happens upstream of every policy slot.
- **`extra_body`** passes ungated, so smuggling a refused parameter through it
  works — and a provider that silently ignores the key is then invisible,
  which is the same failure wearing a different hat.

## Tool-call ids are not unique per provider

A provider mints `ToolCall.id` as model output, and nothing obliges it to be
unique across the episode. `moonshotai/kimi-k3` via OpenRouter names each call
`<tool_name>:<index within the turn>`, so calling the same tool at the same
position in two turns emits the **same id twice** — the ids collide across turns
and never within one. Anthropic (`toolu_*`) and OpenAI (`call_*`) mint a fresh
id per call and are unaffected.

The id is the only key that joins a call to the result it produced, so a
duplicate makes a trial ungradeable. The fix is not in this layer: the agent
loop assigns the trial's **episode-unique** id at ingestion
([`core/tool_call_ids.py`](../tolokaforge/core/tool_call_ids.py), applied in
`ToolCallingLoop._run_turn`), which is a no-op for a provider whose ids are
already unique and rewrites the n-th further occurrence to `<id>#<n>` for one
that reuses them. Both sides of the conversation the id is echoed into carry the
assigned value, so the provider sees one consistent id per call rather than the
duplicate it emitted. See [GRADING.md G3](GRADING.md#guarantees).

## OpenRouter generation ids

OpenRouter is a router: it picks an upstream provider per request, and two calls
on the same model slug can be served by different upstreams — the same
`openai/gpt-4o-mini` request has been observed served by Azure and OpenAI on
consecutive probes. Upstreams differ in quantisation, context handling and
tool-call formatting, so a measured delta between two runs of the same model
can be a routing artefact rather than a property of the model.

The response carries the id of the generation it produced, and
`https://openrouter.ai/api/v1/generation?id=<id>` reports which upstream served
it. Persisting the id is therefore what makes that question answerable after the
fact — without it, a suspect result can only be re-run, never checked, and a
re-run samples routing afresh.

The same body also names the upstream directly: OpenRouter returns a top-level
`provider` field, which litellm keeps on `response.model_extra`.
`extract_upstream_provider` ([`core/llm/usage.py`](../tolokaforge/core/llm/usage.py))
reads it onto `ProviderRawCall.upstream_provider`, so a finished run's
`metrics.yaml` names the machine per call without an API round-trip. The
generation id remains the richer handle — it also reports native token counts
and finish reason — but the name is the one an audit reads first. Observed
values are vendor display names: `"Moonshot AI"`, `"CoreWeave"`, `"Novita"`,
`"Amazon Bedrock"`, `"Google"`.

How much this matters is measurable: `moonshotai/kimi-k2.7-code` resolved to
three different upstreams across four runs on one day, and the runs split into
behavioural profiles that tracked the upstream rather than the task — one
returning `content: ""` and repeating an identical shell command on 30% of
calls, another returning `content: " "` and repeating on 4%.

**The header is `x-generation-id`, not `x-openrouter-generation-id`** — the
plausible-looking longer name is not the one OpenRouter actually returns.
litellm re-keys raw upstream headers as `llm_provider-<name>` into
`response._hidden_params["additional_headers"]`, so the engine matches on the
name with that prefix stripped and case-folded; `extract_openrouter_generation_id`
([`core/llm/usage.py`](../tolokaforge/core/llm/usage.py)) is the single reader.
A regression test in `tests/unit/test_openrouter_generation_id.py` pins the
wrong header name as non-matching so an editor who forgets the correction is
caught before shipping.

It is read off the **response**, never from configuration or an environment
variable: the value describes what happened on the wire for one call, so nothing
outside that response can be authoritative for it. OpenRouter is the only
provider we route to that sends the header, which makes its presence a
sufficient test — no provider-name branching is involved, and every direct route
(Anthropic, Google, …) simply yields `None`.

Persisted in three places, all populated from the same read:

| Where | Field | Granularity |
|---|---|---|
| `metrics.yaml` | `openrouter_generation_ids` | trial-level list, call order |
| `metrics.yaml` | `usage.calls[*].openrouter_generation_id` | per API call |
| `trajectory.yaml` | `messages[*].openrouter_generation_id` | per assistant turn |

The flat list is the index a consumer walks; the two per-record fields are what
attribute an id to a specific call or turn, which is what a comparison against
another harness needs. The list is shorter than `api_calls` whenever a call was
served off a non-OpenRouter route, and empty on a run that never reached
OpenRouter. See [OUTPUT_FORMAT.md](OUTPUT_FORMAT.md:1) § `metrics.yaml`.

## Billed cost

`cost_usd` is the eval's own figure and stays what the cost ladder in
`_assemble_result` makes it (litellm's `response_cost`, else the bundled table,
else unknown). Beside it, `ProviderRawCall.billed_cost_usd` records what the
response's usage block states the call was charged, `None` where it states no
charge. It feeds neither `cost_usd`, `metrics.yaml`'s totals nor any budget.

OpenRouter states the charge on every response: `usage.cost`, in credits of one
USD each (its `usage: {include: true}` request flag is deprecated and changes
nothing; litellm still sends it). On a **BYOK** call (`usage.is_byok: true`)
`cost` is only OpenRouter's fee, often 0 inside its free allowance, and the
upstream bills the inference to the key's owner, stated as
`usage.cost_details.upstream_inference_cost`; the call cost the sum, and a BYOK
block without that figure gives `None`. `extract_billed_cost`
([`core/llm/usage.py`](../tolokaforge/core/llm/usage.py)) is the single reader,
and it reads the response body only. A provider's own API (Anthropic, OpenAI,
Google) and a self-hosted model state no charge, so there `None` is the answer
and `cost_usd` the only figure.

Why the field exists although `cost_source: litellm` often carries the same
number: litellm takes a charge the response states ahead of its own price map
(OpenRouter's `usage.cost`, and a LiteLLM gateway's `x-litellm-response-cost`
response header), so on a non-BYOK OpenRouter call `cost_usd` already equals the
charge. On a BYOK call litellm's figure is OpenRouter's fee alone: inside the
free allowance that is 0, which the ladder discards for litellm's own price map;
outside it the fee is a few percent of the bill and the ladder keeps it, so
`cost_usd` records the fee and not the upstream's bill. The label cannot say
which of these a `litellm` cost is. A gateway's header is not read as a charge: on a route the
gateway prices itself it is the gateway's estimate, not an upstream's bill.

The judge sums the charges of its calls into `grade.judge_usage.billed_cost_usd`
(field 17 of `JudgeReport`), `None` unless every call stated one
(`usage.sum_known`): a sum over some calls would read as the bill for all. A
runner image without the field sends none, so the sum fills once the runner
carries it. See [OUTPUT_FORMAT.md](OUTPUT_FORMAT.md:1) and, for where Langfuse
shows the charge, [OBSERVABILITY.md](OBSERVABILITY.md) § "Cost on a trace".

## `proxy` — routing calls through an LLM gateway

Some deployments forbid direct provider access: calls must go through a gateway
that holds the upstream keys, enforces budgets, and attributes spend. A
[LiteLLM proxy](https://docs.litellm.ai/docs/simple_proxy) is the reference
target; any gateway presenting the same surface works.

[`tolokaforge/core/llm/proxy.py`](../tolokaforge/core/llm/proxy.py) resolves
that transport from the environment. It is deployment-neutral — the module knows
nothing about any specific gateway product or organisation. Everything
deployment-specific, including the attribution headers a given gateway
demands, is supplied as configuration.

**This layer is engine-loop only.** Harness mode (see the terminal-bench
adapter's `README.md` § Routing options) drives the vendor CLI directly inside
the task container and does not call `litellm.completion()` for the agent's
LLM traffic. There, routing is expressed by the URL literal in
`HarnessSpec.provider_env` — an operator overlay can point the CLI at
OpenRouter, a LiteLLM gateway, or any other endpoint the CLI's native env-var
names honour, without touching `LLM_PROXY_*` at all.

**"The same surface" is a narrower contract than "OpenAI-compatible".** What is
actually required is: *for each routed provider, the gateway serves the route
that litellm's transport for that provider targets.* This layer only overrides
the base URL — litellm decides the path, the auth header, and the body shape,
per provider. That is why routing is an allow-list rather than a blanket
redirect, and why the allow-list is pinned against the installed litellm by
[`tests/canonical/test_llm_gateway_envelope_contract.py`](../tests/canonical/test_llm_gateway_envelope_contract.py):
a dependency bump that changes a provider's transport fails there instead of
posting to a route the gateway does not serve.

| Variable | Meaning |
|---|---|
| `LLM_PROXY_BASE_URL` | Gateway base URL. **Setting this enables the transport**; everything else is optional. |
| `LLM_PROXY_API_KEY` | Credential presented to the gateway. Omit only for gateways that authenticate by network position — litellm then falls through to its provider-env lookup and forwards the *provider's* key to the gateway host instead. |
| `LLM_PROXY_HEADERS` | JSON object of static headers added to every request, e.g. `{"X-Team-Id": "research"}`. Wins over the engine's own provider headers on a name collision. A value may reference a secret as `${secret:NAME}`, see below. |
| `LLM_PROXY_REQUEST_ID_HEADER` | Header *name* that receives a fresh UUID4 per request: a per-request correlation id. A static env var cannot express "new value per call". For replica affinity, which needs one value per conversation, use the model's session header ([Session header](#session-header)). |
| `LLM_PROXY_PROVIDERS` | Comma-separated provider allow-list, replacing the default. Read the routing table below before widening it. |
| `LLM_PROXY_PREFERRED_ROUTE` | Namespace(s) that win when the gateway serves one model under several names. A comma-separated list is honoured in order (`openrouter/,nebius/`), so multi-provider gateways can rank their routes. Without a matching entry an ambiguous lookup raises rather than guessing a serving path. |
| `LLM_PROXY_TRUST_NAMESPACE_WILDCARDS` | `true`/`false` (default `false`). When true, a catalog entry of `<ns>/*` routes models whose own `provider` is `<ns>`, addressed by their untranslated name. Namespace-matched only - a foreign wildcard never routes. Exact entries always win. |

All seven resolve through `SecretManager`, so `.env`, the process environment,
and the runner container's `TOLOKAFORGE_SECRETS_JSON` behave identically.
A malformed value raises `ProxyConfigError` at the first `LLMClient`
construction rather than running a whole evaluation with unattributed spend. Setting
any companion variable while `LLM_PROXY_BASE_URL` is empty also raises, so a typo in
the base-URL name cannot silently fall back to direct provider access. When some
model config declares `session`, `run` / `prepare` / `worker` resolve these variables
at start and refuse a malformed value there as a one-line `Error:`, before any client
is built ([Session header](#session-header)).

### Values may reference secrets

A value in `LLM_PROXY_HEADERS` may contain `${secret:NAME}`, resolved through
`SecretManager` by
[`expand_secret_refs`](../tolokaforge/secrets/expand.py):

```
LLM_PROXY_HEADERS={"X-Team-Id":"research","X-Order-Id":"${secret:ORDER_ID}"}
ORDER_ID=9000123
```

This exists so the JSON does not have to be a secret just because one header carries
something sensitive. The header *names* and the overall shape stay legible, which is
what a reviewer needs to see (what is this run telling the gateway about itself?),
while the sensitive halves stay indirect. In CI that means the JSON can live in a
plain repository **variable** without printing a secret into a public workflow log,
because the variable only ever holds the reference.

`${secret:...}` resolves by NAME through the normal provider chain, so what matters
is that the name is set, not whether it is "a secret". A GitHub repository variable
and a GitHub secret both arrive as ordinary environment variables; the difference is
only that GitHub masks the secret's value in the log, which is the point.

#### Rules

* **The form is typed, not shell-style.** A bare `$NAME` would match inside real
  credential text, and plenty of credentials contain a dollar sign: argon2
  (`$argon2id$v=19$...`), bcrypt (`$2b$12$...`), Postgres SCRAM verifiers, generated
  passwords. Under `${secret:NAME}` a lone `$` is never special, so no escape is
  needed and `Pa$$w0rd` passes through untouched.
* **An unresolved name is a hard error**, never an empty substitution. A blank
  attribution header bills the call to nobody and a blank admission header fails at
  the gateway, and both surface a long way from the misconfigured line. The error
  names the value and the missing name, and fires at resolve time, before any
  request goes out.
* **A malformed reference is a hard error too.** `${secret:NAME` (unclosed),
  `${secret:}` and `${secret:bad-name}` are refused rather than passed through as
  literal text, which would put `${secret:...}` on the wire, where a gateway either
  bills the literal string as an account id or rejects the request in a way that
  reads as network trouble.
* **Expansion is single-level.** A resolved value is not rescanned, and a value that
  itself contains a reference is refused by the malformed-reference rule rather than
  silently emitted.

Only string values are expanded; a JSON number or boolean keeps its existing
stringify path.

#### Why this is not inside `get_secret`

`SecretManager.get_secret` stays a verbatim pass-through. It is the universal
credential read path, and two bulk callers resolve *every enumerable key* rather
than the keys the engine asked for: the log-redaction set
([`log_filter.py`](../tolokaforge/secrets/log_filter.py)) and the container
serializer. Expanding there would run this syntax over values nobody wrote for it,
where failing loud takes down logging and failing empty corrupts a credential.
Expansion is a composition concern, so the caller requests it explicitly.

One consequence worth knowing: a referenced name is only carried across the
host→container boundary if it is enumerable, which for the environment means its
*name* matches one of the credential patterns in
[`providers.py`](../tolokaforge/secrets/providers.py). `DotEnvProvider` enumerates
every `.env` key unconditionally, so putting referenced names in `.env` is the way
to make in-container resolution work if that is ever needed.


### Speaking to the gateway

A gateway is an OpenAI-compatible endpoint, so routed calls speak that dialect
(`custom_llm_provider="openai"`) and address the gateway by **its** route name,
resolved from `GET {base}/models` at client construction and cached per base URL.

Both halves are load-bearing, and each replaces a measured failure.

**The dialect.** litellm's OpenRouter transformation unconditionally adds
`usage: {"include": true}` to the body to get cost data back. That field is an
OpenRouter extension. Forwarded by the gateway to any other upstream it is rejected
(`usage: Extra inputs are not permitted` from both Anthropic and Bedrock), so every
call to a non-OpenRouter-backed route failed. The dialect also decides prefix
handling: the OpenRouter transport strips one leading `openrouter/`, the OpenAI one
does not.

The OpenAI transport forwards `cache_control` unchanged to any `api_base` whose host
is neither `openai.com` nor under `.openai.com`, so a preset's `anthropic_ephemeral`
markers reach the gateway on a resolved route. On the unreadable-catalog path the
provider's own transport forwards them too.
[`tests/canonical/test_gateway_prompt_cache_markers.py`](../tests/canonical/test_gateway_prompt_cache_markers.py)
pins the markers on the wire for both paths.

**The name.** Those two effects are coupled, so the name that arrives depends on the
dialect, and the gateway's name for a model is not derivable from the engine's model
string. It is whichever of `<provider>/<name>` or `<name>` the catalog contains:

| engine model string | gateway route |
|---|---|
| `openrouter/azure_ai/cohere-command-a-plus-05-2026` | `azure_ai/cohere-command-a-plus-05-2026` |
| `openrouter/anthropic/claude-sonnet-4.6` | `openrouter/anthropic/claude-sonnet-4.6` |

Three outcomes, deliberately different:

* **Catalog names the model** → route through the gateway under that name.
* **Catalog answers and omits it** → the gateway does not serve this model, so the
  call goes to the provider directly. This is what lets one run mix a gateway-only
  candidate with a simulator the gateway does not carry.
* **Catalog unreadable** (or empty) → keep the gateway and send the untranslated
  name. Unreadable is not absence: silently leaving the gateway is the
  unattributed-spend outcome this transport exists to prevent.

When the catalog serves a model under several names, they can be backed by
different upstreams, which is a serving-path choice rather than a transport detail.
`LLM_PROXY_PREFERRED_ROUTE` names the namespace that wins; without it the resolver
raises rather than guessing.

**Hard requirement on the gateway: route names must mirror upstream names.** The
resolver derives exactly two candidates and does no fuzzy matching, so a route named
as an arbitrary alias (`sonnet-4.6`, `team-default`, or a separator variant like
`claude-sonnet-4-6` for a config that says `4.6`) is invisible to it. The model then
resolves as "not served" and the call goes to the provider directly, with only a
per-client warning. On a gateway-only model that direct call fails; on any other it
runs unattributed. If a deployment cannot rename such a route, the exact-name entry
has to be added alongside the alias.

**Hard requirement on the gateway: no `openai.com` hostname.** litellm strips every
`cache_control` marker from a request whose `api_base` host is `openai.com` or ends
in `.openai.com` (`api.openai.com`, `gw.openai.com`), so Claude routes behind such a
host run uncached. The check is on the hostname only: `openai.com.gateway.example`,
`myopenai.com` and `*.openai.azure.com` keep the markers.

Wildcard entries (`openrouter/*`, `anthropic/*`) are **not** accepted as evidence by
default: a wildcard says the gateway will forward the request, not that the model
exists behind it. Measured on a live gateway, `anthropic/*` accepted a name that its
Bedrock backing then rejected as invalid, while the very same wildcard also "covered"
a nonexistent model. The opt-in (`LLM_PROXY_TRUST_NAMESPACE_WILDCARDS=true`)
implements exactly the safe extension point that incident left room for: a
*namespace-matched* wildcard - `<ns>/*` routes only `provider: <ns>` models, where
the passthrough forwards to the same upstream the board is calibrated on, addressed
by the untranslated model string. A foreign-namespace wildcard never routes, exact
entries always win, and a wildcard-resolved call is recorded as such on the per-call
usage (`gateway_route_kind: "wildcard"`), so a board audit can tell the serving
paths apart.

tolokaforge requires litellm >= 1.93.0; environments pinned below it must
upgrade (earlier releases strip Anthropic `cache_control` on resolved gateway
routes, lack the native `meta` provider, or crash tool calls without `fastapi`).

### Serving a NEW provider behind the gateway

Wiring an additional upstream (a self-hosted vLLM fleet, a direct vendor
account) into the gateway needs **no engine change**. The recipe:

1. The gateway operator adds the catalog entries - exact names
   (`nebius-llmqa-vllm/qwen3-32b`) or the namespace wildcard
   (`nebius-llmqa-vllm/*`).
2. The deployment allow-lists the provider: `LLM_PROXY_PROVIDERS=
   openrouter,openai,nebius-llmqa-vllm` - deliberate fail-closed, so a new
   catalog namespace never reroutes configs by itself.
3. Configs name the provider as the FACT it is: `provider: nebius-llmqa-vllm`,
   `name: qwen3-32b`. A resolved route forces the OpenAI-compatible dialect,
   so litellm does not need to know the provider natively - which also means
   such a provider works **only while the catalog is readable**: on the
   unreadable-catalog path the call keeps the provider-native dialect and
   fails loudly for a provider litellm cannot speak to directly.
4. With several gateway namespaces in play, rank them:
   `LLM_PROXY_PREFERRED_ROUTE=openrouter/,nebius-llmqa-vllm/`.
5. Pricing and presets follow the normal registration path (they key off
   `provider`/`name`, so nothing is lost by the gateway hop), and a new
   serving path is a new calibration - never mix it with another path
   inside one comparable set; the per-call `gateway_route` /
   `gateway_route_kind` provenance is what audits the split.

Preset resolution and pricing are unaffected: both key off `ModelConfig.provider` /
`.name`, not off the wire name.

**Reading the catalog from outside a run.** `resolve_proxy_config()` takes an
optional `SecretManager`, so a caller that must describe the *deployment's* gateway
rather than the checkout's can pass an env-only one:

```python
proxy = resolve_proxy_config(SecretManager([EnvProvider()]))
served = fetch_gateway_catalog(proxy)
```

The Slack integration poller does exactly this
([`automation/gateway_catalog.py`](../tools/automation/src/automation/gateway_catalog.py)).
Two properties come from it and neither is incidental: the catalog request carries
the same attribution headers a run sends, so a gateway that admits callers by a
shared-secret header answers the poll instead of rejecting it; and dropping
`DotEnvProvider` keeps a developer's local `.env` from answering a production poll,
which would report availability nobody else can reproduce. Because it is one
implementation rather than two, an empty answer means "unreadable" on both sides,
so one gateway state cannot produce two different routing decisions.

### Which providers can be routed

**Setting `api_base` does not make litellm speak OpenAI to that URL — it makes
litellm speak that provider's native protocol to that URL.**
[`tests/canonical/test_llm_gateway_envelope_contract.py`](../tests/canonical/test_llm_gateway_envelope_contract.py)
pins the chat-completions path of the first two rows against the installed
litellm and checks that the other two stay off it. The last two rows are
litellm's documented native routes, not a captured request:

| provider | request litellm sends to the gateway |
|---|---|
| `openrouter/…` | `POST {base}/chat/completions`, bearer auth |
| `openai/…` | `POST {base}/chat/completions`, bearer auth |
| `anthropic/…` | `POST {base}/v1/messages`, `x-api-key` |
| `gemini/…` | `POST {base}/models/<m>:generateContent`, `x-goog-api-key` |

Only the first two are an OpenAI-envelope request, so `DEFAULT_ROUTED_PROVIDERS`
is exactly `{openrouter, openai}`. Naming another provider in
`LLM_PROXY_PROVIDERS` is allowed and means "my gateway also serves that
provider's native route" — true of a LiteLLM proxy's `/v1/messages`
passthrough, false of a plain OpenAI-compatible gateway.

The `providers.yaml` entry for a provider carries `unroutable: bool`. `mock`
and `nova` declare `unroutable: true` and are rejected even when named
explicitly in `LLM_PROXY_PROVIDERS`. `mock` never reaches the wire. `nova`
depends on `_call_with_key_rotation` rewriting its bare model name into
`openai/<name>` next to the endpoint its `ProviderBinding` pins per attempt;
a gateway replaces the base URL but not the rewrite, so litellm would get a
provider-less model string and raise `BadRequestError` before sending
anything.

### Naming a gateway route explicitly

Route resolution (above) makes existing run configs work through the gateway
unchanged, so this section is the **manual override**: pinning a config directly to
one specific gateway route, either because the catalog is unreadable from the
running host or because a deployment needs a route the resolver's two candidates
cannot derive (an alias, see the hard requirement above).

The cautionary tale that motivates being explicit at all: before route resolution
existed, `provider: openrouter` + `name: anthropic/claude-opus-4.7` put the bare
`anthropic/claude-opus-4.7` on the wire (litellm strips one prefix), and on a real
LiteLLM proxy that matched the catch-all `anthropic/*` route, backed by **Bedrock**,
a different upstream than the config asked for. It failed loudly there only
because that particular Bedrock model rejects `temperature=0.0`; a closer-matching
route would have silently evaluated a different serving path. For a leaderboard that
is a comparability break, not a transport detail.

To pin a route by hand, name the model the way the gateway names it, and pick the
provider so that litellm's prefix strip leaves that name intact:

```yaml
# Gateway route "openrouter/anthropic/claude-opus-4.7"
provider: openai                              # wire: openrouter/anthropic/claude-opus-4.7
name: openrouter/anthropic/claude-opus-4.7

# Gateway route "azure_ai/cohere-command-a-plus-05-2026"
provider: openai                              # wire: azure_ai/cohere-command-a-plus-05-2026
name: azure_ai/cohere-command-a-plus-05-2026
```

List the routes a gateway serves with `GET {base_url}/models`.

Gateway-specific names have three consequences, all following from the naming
couplings described below:

- **Cost may be unknown.** `normalize_model_name` cannot map
  `openai/openrouter/anthropic/claude-opus-4.7` to a `pricing.json` key, so
  `cost_usd` depends on the gateway returning cost in the response. Measured on
  a LiteLLM proxy: its `azure_ai/…` route did (`cost_source="litellm"`), its
  `openrouter/…` route did not (`cost_source="unknown"`). Add a `pricing.json`
  entry keyed on the exact formatted model string when the gateway is silent.
- **`provider: openai` does not get the `providers.openrouter` preset overlay**,
  so reasoning routes through `reasoning_effort` rather than
  `extra_body.reasoning`. That is correct for an OpenAI-shaped gateway endpoint,
  but verify it for reasoning models before trusting a run.
- **A `litellm_models:` entry is keyed on the formatted string.** A gateway
  route litellm's map does not carry is declared under
  `openai/self-hosted/<model>` (or `openai/openrouter/anthropic/claude-opus-4.7`),
  the `<provider>/<name>` the client sends, not under the bare `name`. See
  [§ When litellm has never heard of the model](#when-litellm-has-never-heard-of-the-model).

What `_build_kwargs` does differs by path. **On a resolved route** it rewrites
`model` to the gateway's route name and forces `custom_llm_provider="openai"`.
**On the unrouted / unreadable-catalog path** it sets only `api_base`, `api_key`
and `extra_headers`; the model string keeps its `<provider>/<name>` shape. The
provider pin follows **one rule on both paths**: `extra_body.provider` survives
exactly when the wire name's first segment is the model's own provider
namespace - an `openrouter/...` route (or the untranslated `openrouter/<name>`
string) forwards to the same upstream family the pin was written for, so the
pin rides; a route into any other namespace is another upstream, so the pin is
dropped with a warning rather than sent to a server that rejects or silently
ignores it. Two distinct couplings hang off
model naming, and only the second is to the formatted string:

- Preset `match:` globs resolve off `ModelConfig.name` and the `providers:`
  overlay off `ModelConfig.provider` (see [`presets`](#presets)). A re-prefixed
  name keeps its preset: `openrouter/anthropic/claude-opus-4.7` and
  `self-hosted/qwen3.6-35b-a3b` resolve like `anthropic/claude-opus-4.7` and
  `qwen3.6-35b-a3b` (see [§ Preset coverage](#preset-coverage)). A
  route-prefixed name that no preset claims while its last segment matches
  one (`self-hosted/nova-pro-v1`, or an overlay preset without a `*/` sibling)
  draws a WARNING from `config validate` and at run start. Renaming the
  provider to something gateway-specific does drop the
  `reasoning_via_extra_body` overlay: the reported `effective_preset` does not
  change, but the reasoning wire format does.
- [`normalize_model_name`](../tolokaforge/core/pricing.py) strips exactly one
  leading `openrouter/` and then returns any remaining slash-bearing name
  verbatim. A second prefix guarantees a pricing-table miss, degrading
  `cost_source` to `"unknown"` and tripping `Capability.COST_USD_POPULATED`.

`ModelConfig.provider` is untouched either way, so OpenRouter's
`HTTP-Referer` / `X-Title` headers still apply on top of the gateway; the
`extra_body.provider` upstream pin follows the namespace rule above (kept
whenever the wire name stays in the model's own provider namespace, resolved or
not; dropped otherwise). A pinned model on a same-namespace route is only
FAITHFULLY pinned if the gateway forwards the field to the upstream - which is
gateway-version-dependent, so the live suite verifies the actually-serving
upstream through the OpenRouter generation id rather than trusting the request
shape (see below).
On a header-name collision the gateway's configured header wins, since that is
explicit operator configuration and the other is an engine default.

### Reasoning that never reaches the model back

A `ReasoningCodec` has two halves and they fail differently. `extract` reads the
provider's reasoning off the response; `encode_for_replay` says what to send back
on the next request. A codec that extracts and replays nothing leaves the model
reading a history in which it never reasoned — and models copy that. Measured on
`moonshotai/kimi-k2.7-code` in two datasets that disagree on magnitude and agree on
direction: the ten-task sweep behind the published report (50 trials) carried
reasoning on **every turn-1 call and 15–34% of later ones** — 28.5% of 2,241 calls
overall — while a three-task run served by two fan-out mirrors fell to **2.7%** of
411 calls, against **98.2%** of 277 once the note was replayed. Score on those three
tasks moved 0.380 → 0.688. How far the collapse goes evidently depends on the
upstream; that it happens does not.

An empty replay is *correct* for OpenAI, which does not accept echoed reasoning.
It is a silent defect for a route that would have honoured it, and from inside
the engine the two are indistinguishable. Three things make the difference
visible:

* **Runtime.** `Metrics.reasoning_channel_unknown` counts calls the provider
  charged reasoning tokens for while nothing arrived in a channel the engine
  knows; `Metrics.reasoning_replay_dropped` marks a trial in which reasoning was
  extracted and then not sent back. Both land in `metrics.yaml`. The second also
  warns once per run per model — a client is built per trial per role, so the
  guard is keyed module-side rather than held on the client.
* **Pull-request time.**
  [`tests/canonical/test_reasoning_codec_preset_routing.py`](../tests/canonical/test_reasoning_codec_preset_routing.py)
  holds the allow-list of presets permitted to replay nothing, each with its
  reason;
  [`tests/canonical/test_capability_registry.py`](../tests/canonical/test_capability_registry.py)
  refuses a certificate that declares all three reasoning capabilities
  `known_unsupported` while its preset installs a codec to extract them, unless
  it says why.
* **On demand.**
  [`scripts/analysis/probe_reasoning_transport.py`](../scripts/analysis/probe_reasoning_transport.py)
  answers, for about a cent per model, where the reasoning arrives, whether the
  codec keeps it, and whether the upstream answers differently when it is echoed
  back. That last question matters: one route accepts the field and ignores it.

`OpenAISummaryReplayReasoningCodec` (`reasoning_codec: openai_summary_replay`) is
the OpenAI extract plus a replay that rebuilds the `reasoning.text` envelope —
the shape OpenRouter routes emit, and what a non-OpenAI route carrying readable
reasoning should use.

### Preset-level `openrouter_defaults`

`ModelCapabilities.openrouter_defaults: OpenRouterConfig | None` is the
preset-level default for `ModelConfig.openrouter`: when a preset declares a
provider pin it does not need every operator to re-declare it per run.
`_build_kwargs` resolves the effective routing **field-by-field** — `user or
preset` short-circuits are wrong here, because an `OpenRouterConfig` with only
`allow_fallbacks` set is truthy and would silently drop the preset's
`provider_order`:

- `provider_order` — user's list when non-empty; else the preset default; else
  no pin lands.
- `allow_fallbacks` — user's value when the `openrouter:` block is present at
  all (a bool has no `None` sentinel); else the preset default; else `True`.

The gateway pin-drop rule above applies unchanged to preset-sourced pins: a
route into another provider namespace still drops the pin, once per client,
with the same warning. `moonshot_kimi_k3` is the shipped opt-in — its
`openrouter_defaults: {provider_order: [moonshotai], allow_fallbacks: false}`
restricts the request to Moonshot direct so its `message_assembly_policy`
filler reaches the endpoint it was written for. Preset routing pinned by
[`tests/canonical/test_openrouter_defaults_routing.py`](../tests/canonical/test_openrouter_defaults_routing.py);
the field-by-field merge and the critic-verified partial-user-config lock live
in
[`tests/unit/llm/test_openrouter_defaults_merge.py`](../tests/unit/llm/test_openrouter_defaults_merge.py).

### Verifying a gateway from CI

[`tests/integration/llm/test_gateway_live.py`](../tests/integration/llm/test_gateway_live.py)
answers what unit tests structurally cannot: whether a real gateway accepts what
this engine sends it. The unit suite stops at the kwargs dict, and the two
failure modes that matter most — a gateway resolving our model name to a route we
did not intend, and a gateway rejecting a request shape litellm produced — both
live past that boundary.

It runs in the normal `tests/integration/` lane and **skips unless its own
credential is present**, so a checkout without the secret is quiet:

| Variable | Secret? | Meaning |
|---|---|---|
| `LLM_PROXY_INT_TEST_API_KEY` | **yes** | Gateway credential dedicated to integration testing. Its presence is the on-switch. The fixture overrides `LLM_PROXY_API_KEY` with it for the test's duration, so CI spend stays on its own budget and a local `.env` cannot charge the production key. |
| `LLM_PROXY_INT_TEST_MODEL` | no | The model name **as the gateway routes it**. Required rather than defaulted: a wrong guess would exercise the gateway's fallback behaviour instead of this transport. Plain config — belongs in a workflow's `env:`. |
| `LLM_PROXY_INT_TEST_BASE_URL` | depends | Gateway base URL; falls back to `LLM_PROXY_BASE_URL`. Keep it out of a public workflow file if the hostname is internal. |
| `LLM_PROXY_INT_TEST_PROVIDER` | no | Optional, default `openai` — see the model-naming section above. |
| `LLM_PROXY_INT_TEST_EFFORT` | no | Opt-in for the reasoning-effort probe: the effort level to send. Unset means the probe skips, so a gateway whose routes carry no reasoning tier is not forced to answer for one. |
| `LLM_PROXY_INT_TEST_EFFORT_MODEL` | no | The route for the effort probe alone, when the default test route has no reasoning tier. Falls back to `LLM_PROXY_INT_TEST_MODEL`, so one route with no tier does not take the rest of the file down with it. |
| `LLM_PROXY_INT_TEST_PINNED_MODEL` | no | Optional opt-in for the pinned-upstream check: an OpenRouter-namespace slug (`nvidia/nemotron-3-super-120b-a12b`). Both pinned vars must be set together. |
| `LLM_PROXY_INT_TEST_PINNED_PROVIDER` | no | The exact OpenRouter provider name expected to serve the pinned call (`Together`). Needs `OPENROUTER_API_KEY` for the retroactive `/generation` lookup. |

One test asserts the transport is applied and billed to the test key without
spending. Three make one small call each (a completion, a tool call, and a
session header riding a live completion), capped at 256 output tokens. One
sends the same default `openai/gpt-5.2` config down both paths — the gateway's
resolved route and OpenRouter directly — and skips without `OPENROUTER_API_KEY`
or when the gateway's catalog serves no route for that model. The opt-in
pinned-upstream check makes one provider-pinned call and verifies the
actually-serving upstream through OpenRouter's `/generation` endpoint. The
opt-in effort probe sends one declared effort level and asserts both that the
engine put it on the wire and that the gateway served the request rather than
refusing the level.

**The gating is asymmetric on purpose.** No credential → skip, quietly, which is
the state of any checkout without the secret. Credential present but a companion
missing → **fail**. Holding the key is an explicit statement that this
environment means to run the test, so a missing route name is a misconfiguration
rather than an opt-out. Skipping there would let a pipeline report green while
testing nothing.

### Key rotation under a gateway

Rotation binds to the provider record's `api_keys_env`
(OpenRouter's is `OPENROUTER_API_KEYS`); the rotation logic republishes into
`api_key_env` (OpenRouter's `OPENROUTER_API_KEY`). Whether rotation still
applies depends on **one** thing: is a gateway key pinned?

- **`LLM_PROXY_API_KEY` set** — rotation is skipped. `_rotate_key` republishes
  the provider's `api_key_env` into the environment, but the pinned `api_key`
  kwarg takes precedence in litellm, so rotating would resend byte-identical
  requests and then report an exhausted key chain that was never in play. A
  gateway quota or authorization rejection raises an error naming the gateway
  URL instead.
- **`LLM_PROXY_API_KEY` unset** (gateway authenticates by network position) —
  rotation works and is left alone, because litellm reads the provider env var
  that `_rotate_key` rewrites. Suppressing it here would abort a trial with
  unused keys still in the chain.

The guard mirrors exactly the condition under which `_build_kwargs` pins the
key, so the two can't drift.

### Secrets surface of `_rotate_key`

`_rotate_key` republishes the picked key into `os.environ` via
`binding.api_key_env` (OpenRouter's `OPENROUTER_API_KEY`) so litellm's
inner request builder — which reads that env var — sees the freshly
rotated key on the next attempt. The `SecretManager` subprocess carve-out
sanctions this specific pattern: rewrites of a small named set of env
vars whose consumer is a downstream process that cannot read
`SecretManager` directly.

Post-cutover, `binding.api_key_env` is data — any provider whose YAML
entry declares one now participates in the same republish path. Today
only OpenRouter (rotation enabled) reaches this branch, but a future
provider whose entry declares both `api_keys_env` and `api_key_env` will
transitively acquire the same `os.environ` rewrite. The guarantee that
`api_key_env` is a credential var the SecretManager subprocess carve-out
accepts is `providers.yaml`-authored — the schema does not enforce it.
If a future entry names a non-credential env var here, `_rotate_key` will
still rewrite it. Reviewer note in the PR that widens the rotation set.

## Provider bindings

Provider-specific transport knobs (endpoint URL, credential env-var names,
routability under a gateway, rotation env-var, `custom_llm_provider` litellm
routing hint, per-provider rate-limit text patterns, and Nova-shaped slug /
transport pinning) live in
[`tolokaforge_models/data/providers.yaml`](../tolokaforge_models/src/tolokaforge_models/data/providers.yaml).
The schema is
[`tolokaforge.core.llm.providers.ProviderBinding`](../tolokaforge/core/llm/providers.py)
— a frozen Pydantic model, `extra="forbid"`, one entry per shipped provider
(`openrouter`, `openai`, `anthropic`, `gemini`, `nova`, `mock`). Lookup key is
the first `/`-separated segment of `ModelConfig.provider`, lower-cased;
unknown names resolve to a default `ProviderBinding()` with every field inert.

`LLMClient.__init__` loads the binding into `self._provider_binding` once and
consults it at every provider-specific transport branch — endpoint pinning,
credential lookup, key rotation, slug rewrite, rate-limit text.

### What is data-driven

| Field | Consumer | Effect |
|---|---|---|
| `endpoint` + `api_base_env` | `LLMClient.__init__` and `_call_with_key_rotation` | When both are set the client `os.environ.setdefault(api_base_env, endpoint)` at construction, publishing the default base URL a deployment may override. When `kwargs_pin_transport=true` the endpoint is also pinned into `kwargs["api_base"]` per attempt. Nova's `NOVA_API_BASE` covers both roles. |
| `api_key_env` | `_call_with_key_rotation`; `_rotate_key`; `_load_api_keys` | Primary key env-var name. When `kwargs_pin_transport=true` the client reads it fresh per attempt via `SecretManager` and pins it into `kwargs["api_key"]`, failing loud (`RuntimeError`) if it resolves empty. Also the env var `_rotate_key` republishes into `os.environ` after picking the next key for the direct-provider path (OpenRouter's `OPENROUTER_API_KEY`). |
| `api_keys_env` | `_load_api_keys` | Rotation-list env-var name (comma-separated). `None` disables rotation. OpenRouter's `OPENROUTER_API_KEYS`; a second provider needing rotation is one YAML edit. |
| `key_file_env` | `_load_api_keys` | Env-var pointing at a fallback keys file (one key per line, `#` comments allowed, comma-separated fields taking the first). Populated only when `api_keys_env` is also set — the file is the second key source after the rotation env var. OpenRouter's `OPENROUTER_KEY_FILE` (defaulting to `keys.txt` in cwd). Older shape (`if binding.api_keys_env == "OPENROUTER_API_KEYS"`) was a model-name conditional in data-driven clothing; the field surfaces the same behaviour without a magic value. |
| `unroutable` | `ProxyConfig.applies_to`, `_parse_providers` | The proxy rejects providers whose binding declares `unroutable: true` even when named in `LLM_PROXY_PROVIDERS`. `mock` and `nova` — see § proxy above. |
| `custom_llm_provider` | `_call_with_key_rotation` | Value pinned into `kwargs["custom_llm_provider"]`. Nova: `"openai"`. OpenRouter: `"openrouter"`. When `None`, compound providers (`openrouter/google`) fall back to `provider.split("/")[0]`; simple providers let litellm default. |
| `rate_limit_patterns` | `LLMClient._is_rate_limit_exception` (tier-3 text fallback), `LLMClient.classify_loop_error` | Regex strings compiled once at construction. `DEFAULT_RATE_LIMIT_PATTERNS` in [`providers.py`](../tolokaforge/core/llm/providers.py) is the shipped default every non-mock provider declares verbatim; each entry is a shape an *engine wrapper* produces (`Error code: 429`, `HTTP/1.1 429`, `too many requests`, rate-limit prose in an error construction), not provider quota prose. |
| `slug_rewrite` | `_call_with_key_rotation` | Two-step rewrite of `kwargs["model"]` per attempt: strip `strip_prefix`, then ensure `ensure_prefix`. Nova's binding declares `strip_prefix: "nova/"` and `ensure_prefix: "openai/"` — turning `nova/busan-v1` into `openai/busan-v1` on the wire without a Python conditional on provider name. |
| `format_model_name_bare` | `providers.litellm_model_id` | When `true`, `litellm_model_id` returns `config.name` as-is (no `{provider}/` prefix). Nova only; preserves current log content. |
| `kwargs_pin_transport` | `_call_with_key_rotation` | When `true`, the client reads `endpoint` and `api_key_env` fresh per attempt and pins them into `kwargs["api_base"]` / `kwargs["api_key"]`. Fires the `NOVA_API_KEY is required for nova provider` fail-loud when `api_key_env` resolves empty. Nova only. |

Nova's three sites (init `NOVA_API_BASE` `os.environ.setdefault`,
`litellm_model_id` bare-name return, `_call_with_key_rotation` per-attempt
`api_base` / `api_key` / `custom_llm_provider` / slug rewrite) are expressed
entirely through the fields above — a provider whose transport matches Nova's
shape is a `providers.yaml` entry, not a `client.py` edit.

The `LLMClient.classify_loop_error(exc)` bound method closes over the
compiled `binding.rate_limit_patterns` and is what
[`tolokaforge.core.loop.ToolCallingLoop`](../tolokaforge/core/loop.py)
and the grading judge loop consume — the public seam threads the per-provider
patterns to `loop.py` without exposing the compiled tuple across the module
boundary.

### What stays engine code

Not every provider knob is data-shaped, and the schema is deliberately narrow
where the mechanism is genuinely per-provider:

- **`_configure_openrouter_base_url`** reconciles *two* env-var names
  (`OPENROUTER_BASE_URL` and `OPENROUTER_API_BASE`) into one pinned value. The
  single-field `api_base_env` schema cannot express dual-env coordination; a
  schema addition just for one provider is over-engineering.
- **`configure_openrouter_default_headers()`**
  ([`openrouter_headers.py`](../tolokaforge/core/llm/openrouter_headers.py))
  sets `HTTP-Referer`, `X-Title` and `X-Data-Collection-Opt-Out` from the
  `TOLOKAFORGE_OPENROUTER_REFERER` / `_TITLE` / `_OPT_OUT` env vars, and
  **`provider_order`** (upstream pinning) consumes `ModelConfig.openrouter`.
  Neither is a transport binding; both stay engine code.
- **Mock's `if self.provider == "mock": return self._mock_generate(...)`
  early-return** — mock's binding declares `unroutable: true` (captures the
  proxy behaviour), but the branch that never constructs kwargs stays
  engine-side. Half of mock is data (routability), half is code (the
  short-circuit); eliminating the last string would require a
  `dispatch_stub: Callable | None` field whose only consumer is mock.

### Fingerprint

`providers.yaml` ships in the `tolokaforge-models` wheel at
[`tolokaforge_models/data/providers.yaml`](../tolokaforge_models/src/tolokaforge_models/data/providers.yaml),
so `engine_run_state.json`'s `models_fingerprint.content_sha256`
covers `{presets, pricing, providers, certificates}` — a provider
binding edit changes the digest. See
[`docs/OUTPUT_FORMAT.md` § `engine_run_state.json`](OUTPUT_FORMAT.md#engine_run_statejson)
and [ADR-0030](adr/0030-tolokaforge-models-split.md) § "Fingerprinting
for auditability".

## `cache_policy`

Explicit prompt-caching marker injection. The policy runs in two phases
inside [`LLMClient.generate`](../tolokaforge/core/llm/client.py):

1. `apply` runs **after** prompt enrichment + tool-schema sanitisation and
   **before** `_convert_messages`, so the sanitizer never sees a
   `cache_control` key and the wire-level system + tools carry markers on
   their final cacheable prefix.
2. `apply_messages` runs on the wire-shape messages **after**
   `_convert_messages` populates them (inside `_build_kwargs`), since
   message-block marker attachment needs the exact list
   `litellm.completion` will receive.

```python
class CachePolicy(Protocol):
    def apply(
        self,
        system: str | list[dict] | None,
        tools: list[dict] | None,
        messages: list[dict],
    ) -> tuple[str | list[dict] | None, list[dict] | None, list[dict]]: ...

    def apply_messages(
        self, wire_messages: list[dict]
    ) -> list[dict]: ...
```

Two concrete policies ship today.

| Policy | Default for | Effect |
|---|---|---|
| `NoCache` | `default` / `openai_gpt5` / `xai_grok` / `qwen` / `aws_nova` | Pure passthrough on both hooks — inputs returned verbatim. |
| `AnthropicEphemeralCache` | `anthropic` / `anthropic_claude_4_7` | `apply` marks the **last** system content-block + **last** tools entry with `cache_control: {type: ephemeral}` (5-minute TTL, Anthropic default). `apply_messages` marks up to two message positions: the tail message (when its role is `user` or `tool`) and the most-recent `user` message distinct from the tail. |

### `AnthropicEphemeralCache` contract

The policy attaches Anthropic's ephemeral (5-minute TTL) `cache_control`
markers on three attach sites — system, tools, and up to two message
positions — so a second request with the same cacheable prefix reads from
the Anthropic cache. Observable via non-zero
`Metrics.usage.cache_read_input_tokens` on the second call. The same markers
reach an LLM gateway on both of its paths, and on a resolved route the same
signal comes back (see [Speaking to the gateway](#speaking-to-the-gateway)).

**4-breakpoint budget.** Anthropic's Messages API caps at 4 `cache_control`
markers per request. The policy uses at most:
system (1) + tools (1) + messages (up to 2) = **4** — exactly at the ceiling.

`AnthropicEphemeralCache.apply`:

* Accepts `system` as either `str`, a list-of-content-blocks, or `None`.
  Unknown types raise `TypeError` — no silent drop.
* Wraps a string `system` as `[{"type": "text", "text": <s>, "cache_control": {"type": "ephemeral"}}]`.
* When `system` is already a list of content-blocks (e.g. re-invoked on a
  cached payload), it marks the **last** block only — any prior
  `cache_control` on that block is replaced, not stacked.
* Empty string / empty list / `None` are no-ops — we never ship a cached
  empty block.
* Tools: when non-empty, marks the **last** entry with `cache_control` —
  this caches the whole tools-array prefix. Also replaces any caller-supplied
  `cache_control` on the last entry (idempotent).
* Operates on shallow copies — caller dicts are never mutated.
* The 5 m TTL is the Anthropic default; the policy exposes no TTL knob.

`AnthropicEphemeralCache.apply_messages` selects up to two message anchors
by walking the wire-shape list backward:

* **Tail anchor.** The last message, if its role is `user` or `tool`. These
  are the two roles litellm's Anthropic adapter routes onto user-side
  content blocks that accept `cache_control` verbatim.
* **Last-user anchor.** The most-recent `role: user` message distinct from
  the tail. In coding-agent trajectories the initial task message rarely
  changes, so this becomes a long-lived anchor that every subsequent turn's
  request re-marks at the same position — Anthropic's cache lookup hits
  the identical hash and reads the cached prefix.

`assistant` messages are skipped: they carry `tool_calls` alongside
`content` and litellm's adapter merges those into Anthropic's
content-blocks list in a version-sensitive way. `system` is already marked
upstream by `apply`. Empty-content anchors keep their position but no
marker is attached — Anthropic rejects an empty `text` block.

Marker attachment on a message: a string `content` becomes
`[{"type": "text", "text": <s>, "cache_control": {"type": "ephemeral"}}]`;
an already-list `content` gains `cache_control` on the last block only
(prior markers on that block are replaced, not stacked). Anchor messages
are shallow-copied so the caller's list and inner dicts stay untouched.

### Example — Anthropic request transformation

Input trajectory sent through `LLMClient.generate`:

```python
system = "You are a helpful assistant."
tools = [
    {"type": "function", "function": {"name": "a", "parameters": {}}},
    {"type": "function", "function": {"name": "b", "parameters": {}}},
]
messages = [
    Message(role=USER, content="task"),
    Message(role=ASSISTANT, content="thinking", tool_calls=[tc]),
    Message(role=TOOL, content="result", tool_call_id=tc.id),
]
```

Output sent to `litellm.completion`:

```python
{
  "messages": [
    {"role": "system", "content": [
        {"type": "text", "text": "You are a helpful assistant.",
         "cache_control": {"type": "ephemeral"}},
    ]},
    {"role": "user", "content": [
        {"type": "text", "text": "task",
         "cache_control": {"type": "ephemeral"}},
    ]},
    {"role": "assistant", "content": "thinking",
     "tool_calls": [{"id": "...", "type": "function", "function": {...}}]},
    {"role": "tool", "tool_call_id": "...", "content": [
        {"type": "text", "text": "result",
         "cache_control": {"type": "ephemeral"}},
    ]},
  ],
  "tools": [
    {"type": "function", "function": {"name": "a", "parameters": {}}},
    {"type": "function", "function": {"name": "b", "parameters": {}},
     "cache_control": {"type": "ephemeral"}},
  ],
}
```

Four `cache_control` markers total: system + tools + first user + tail
tool_result. LiteLLM forwards the content-blocks list untouched to the
Anthropic provider — this is the canonical Messages-API shape for prompt
caching.

### `effective_system_prompt` on `GenerationResult`

The cache policy transforms the system prompt into a list of content-blocks
on the wire, but
[`GenerationResult.effective_system_prompt`](../tolokaforge/core/llm/client.py)
is always a plain **`str`** — captured after prompt enrichment and **before**
cache policy application, so downstream consumers (trajectory writer,
analytics consumers) never have to flatten a
list-of-blocks back to text.

### User-visible configuration

`cache_policy` is preset-driven, not user-overridable via
`ModelConfig.capabilities`. To disable caching for an ablation study,
override the preset in
[`tolokaforge_models/data/model_presets.yaml`](../tolokaforge_models/src/tolokaforge_models/data/model_presets.yaml:22)
with `cache_policy: none`. The override path contract is documented in
`docs/ADD_NEW_MODEL.md`.

## `prompt_policy`

System-prompt enrichment. Today: `NoPromptEnrichment` (default) and
`DictMapHints` (injects explicit dict-map parameter hints to mitigate models
that silently drop `additionalProperties` parameters).

## `params_policy`

### Declaring a value a route will not take: `param_value_rules`

Providers refuse individual *values* of parameters we send, for two unrelated
reasons, and the response differs by reason:

```yaml
params:
  param_value_rules:
    tool_choice:
      auto:
        action: drop
        evidence: "2026-08-12, Cohere Chat API: no AUTO; omission is its documented equal"
    reasoning_effort:
      medium:
        action: reject
        evidence: "<date>, <transport and version>: <what the route does with this value>"
      # or, when an answer matters more than a like-for-like comparison:
      #   action: override
      #   with: low
```

- **`reject`** refuses to build the request and names the remaining choices plus
  the evidence. This is the right answer when there is no equivalent, e.g. a
  transport defect: the caller picks the workaround (another value, another
  route, or waiting for the upstream fix). It raises
  `ParamValueRefusedError`, which the outer retry controller treats as
  terminal: the refusal is settled from the preset before any request is sent,
  so a second attempt reads the same declaration.
  It is also how a model's effort ceiling is declared. The ladder is
  `low | medium | high | xhigh | max` (`ReasoningEffort`, one `Literal` in
  `tolokaforge/core/llm/reasoning.py`); `xhigh` and `max` are OpenAI tiers,
  and the Gemini presets `reject` both because `high` is Gemini's top tier.
  A level no rule names is sent as asked, so a model that gains a tier needs
  no declaration — only one that *lacks* a tier does.
- **`override`** sends a different value in place of the requested one, named
  by a required `with:` key.
- **`drop`** omits the parameter and lets the provider's default apply.
  Whether that is free depends on the parameter: omitting `tool_choice` is how
  the OpenAI-shaped envelope says "the model decides", which is exactly what
  `auto` names, so dropping it costs nothing. Omitting `reasoning_effort`, by
  contrast, yields the provider's default budget rather than the level asked
  for — the same warning as `override` applies.

**All three actions work on every rulable parameter.** The engine does not
decide which combination is sensible — that is a configuration choice, and the
operator making it knows their own tolerance for a changed request. What the
engine guarantees is that a declaration is never accepted and then ignored:
each action has a consult site for each parameter.

`RULABLE_PARAMS` lists the parameters a rule can reach. A rule on anything else
is refused, because nothing would ever read it — that is a typo, not a choice.
Adding a parameter means adding the site that consults it, which is an engine
change.

An `override` whose `with:` value is itself ruled in the same block is refused:
substituting into another declared gap would send a value the block already
calls unusable.

Rules merge per parameter and per value across `default:` → preset →
`providers:` → operator overlay. A shallow merge would let an overlay declaring
one rule delete every other rule, disarming a guard nobody touched.

One pre-existing exception, inherited from how overlays work generally: an
overlay `presets:` entry with the **same name** as a bundled preset replaces
that preset wholesale, rules included. Shadowing by name is a replacement, not
a merge. A bundled preset that carries rules loses them to a same-named overlay
entry, so declare rules on a differently-named preset if you mean to add rather
than replace.

`tool_choice` rules are inert on a call that sends no tools, because the
parameter is only ever attached alongside `tools`.

> [!WARNING]
> `override` silently satisfies a call the provider would have refused, and
> nothing in the response says so. `drop` can change the request too — omitting
> `reasoning_effort` is not free — but an override is the only action that sends
> a value the caller never asked for.
>
> Anything derived from a call that was overridden is **not directly comparable**
> with a call that sent the requested value. If you compare results across
> models, across providers, or across time, an override breaks that comparison
> for the affected calls, and it does so invisibly unless you look.
>
> The engine therefore logs a `WARNING` on every substitution, naming the
> requested value, the value actually sent, and the declared evidence. Callers
> that care about comparability should surface or record that, and should treat
> an overridden call as carrying a caveat rather than as a like-for-like result.
> Prefer `reject` when you can act on the failure; reach for `override` when
> getting an answer at all is worth more than comparing it.

`evidence` is required. A value gap is a claim about a provider on a date; the
Gemini entry above is already conditional on an upstream bug being open, and
without the date nobody can tell when to re-check it.

The block is legal wherever a `params:` block is, which is what makes it
reusable across layers: under `providers:` it describes a **route** (the Gemini
entry — the OpenRouter route is unaffected and carries no rule), under a preset
it describes a **model** (the Cohere entry — true on every route because it is
the vendor's API contract). Choosing the layer is choosing what the claim is
about.

`unsupported_effort_levels` is not a `params:` key. An operator overlay
carrying it fails loud at overlay *load*, with a `ValueError` naming the
file, the block, and the keys that are legal — before any model resolves.

### Base class

Generation-parameter adaptation. `ParamsPolicy` is the abstract base class;
every subclass declares `KNOWN_KEYS: ClassVar[frozenset[str]]` enumerating
the construction kwargs it accepts. The overlay validator reads the union of
every registered subclass's `KNOWN_KEYS` (`_params_slot_known_keys()` in
[`presets.py`](../tolokaforge/core/llm/presets.py)) to decide which preset
`params:` keys are legal — a subclass that forgets `KNOWN_KEYS` raises
`TypeError` at class-body evaluation, so silent drift between the constructor
and the validator is impossible.

```python
class ParamsPolicy(ABC):
    KNOWN_KEYS: ClassVar[frozenset[str]]

    @abstractmethod
    def adapt(
        self,
        kwargs: dict,
        config_temperature: float | None,
        config_seed: int | None,
        config_reasoning: ReasoningConfig,
        temperature: float | None,
        seed: int | None,
        reasoning: ReasoningConfig | None,
    ) -> dict: ...

    def declines_sampling_param(self, param: SamplingParam) -> bool:
        return False
```

`kwargs` arrives carrying the request's `top_p` (config or caller), so a
policy that drops sampling parameters drops it with the rest.
`declines_sampling_param` answers whether a config's `temperature` / `top_p`
is never sent (`SamplingParam` is `Literal["temperature", "top_p", "top_k"]`; any
other name answers `False`); `config validate` and the run-start sweep read it to warn on an
explicit value the policy drops.

`GenerationParams` declares its `KNOWN_KEYS` — the preset-driven flags below:

| Flag | Default | Effect |
|---|---|---|
| `fixed_temperature` | `None` | Send this `temperature` in place of the config's or caller's. Sent even when `supports_sampling_params` is `false`. |
| `supports_seed` | `true` | Forward `seed` kwarg when caller or config supplies one. |
| `supports_sampling_params` | `true` | `false` sends no `temperature` / `top_p` / `top_k` from the config or the caller (a `fixed_temperature` is still sent). For model families whose endpoints take no sampling parameters. An explicit `temperature` / `top_p` on such a config earns a warning from `config validate` and at run start. |
| `reasoning_via_extra_body` | `false` | Adaptive reasoning → `extra_body.reasoning={effort, enabled:true}` (OpenRouter non-Anthropic path). |
| `reasoning_via_thinking_kwarg` | `false` | Budget reasoning → top-level `thinking={"type":"enabled","budget_tokens":N}` (Anthropic-native). |
| `drop_sampling_when_thinking` | `false` | Pop `temperature` / `top_p` / `top_k`, from the config or the caller, whenever the `thinking` kwarg was emitted (OpenRouter silently strips them; Anthropic raw 400s). |
| `reasoning_budget_default` | `None` | Default `budget_tokens` when `ReasoningConfig(mode="budget")` omits its own budget. |

### Reasoning routing matrix

Which kwargs does `adapt` emit for each `ReasoningConfig.mode`?

| `mode`       | thinking-kwarg preset        | `reasoning_via_extra_body` preset | plain preset                |
|--------------|------------------------------|-----------------------------------|-----------------------------|
| `off`        | *(nothing)*                  | *(nothing)*                       | *(nothing)*                 |
| `adaptive`   | **`ValueError`** (mis-config) | `extra_body.reasoning={...}`      | `reasoning_effort=<hint>`   |
| `budget`     | `thinking={type,budget}` + drop sampling | effort fallback (uses `effort_hint` if set) | effort fallback             |

Rules made explicit:

1. **Fail-loud mis-configuration.** A preset that declares
   `reasoning_via_thinking_kwarg: true` but receives `ReasoningConfig.mode == "adaptive"`
   raises `ValueError`. Thinking-kwarg-native presets (e.g. Claude 4.7) have no
   adaptive path — surface the mis-config instead of silently stripping.
2. **Fail-loud missing budget.** `ReasoningConfig(mode="budget")` without
   `budget_tokens` AND no `reasoning_budget_default` on the preset raises
   `ValueError` at `adapt` time — we never ship an undefined request shape.
3. **`drop_sampling_when_thinking` is atomic with the `thinking` kwarg.**
   It only pops sampling params when the `thinking` kwarg was actually
   emitted; `mode="off"` on a thinking-kwarg-native preset keeps
   temperature / top_p / top_k intact.
4. **Non-Anthropic budget fallback.** Budget mode on a preset that lacks
   `reasoning_via_thinking_kwarg` re-uses the effort path — OpenAI has no
   canonical budget-tokens kwarg. Passing `budget_tokens=N` without an
   `effort_hint` on such a preset emits nothing (refuse to fabricate).

### Preset → routing table

| Preset | `reasoning_via_extra_body` | `reasoning_via_thinking_kwarg` | `drop_sampling_when_thinking` | `reasoning_budget_default` | `supports_sampling_params` |
|---|---|---|---|---|---|
| `anthropic_claude_4_7` (Claude 4.7 Opus + Sonnet) | `true`* | **`true`** | **`true`** | **`8000`** | `true` |
| `anthropic` (Claude 4.5 / 4.6 / Sonnet 3.x) | `true`* | `false` | `false` | — | `true` |
| `openai_gpt5` / `openai_gpt6` / `openai_o_series` | `true`* | `false` | `false` | — | **`false`** |
| `xai_grok` / `qwen` | `true`* | `false` | `false` | — | `true` |
| `default` / `aws_nova` | `false` | `false` | `false` | — | `true` |

\* `reasoning_via_extra_body` comes from the `openrouter` provider overlay, not
the preset itself. Anthropic direct (non-OpenRouter) would have `false`.

## `content_policy`

```python
class ToolContentPolicy(Protocol):
    @property
    def format(self) -> str: ...               # "openai" | "anthropic"
    @property
    def supports_images(self) -> bool: ...
    @property
    def wraps_part_reference_tool_results(self) -> bool: ...
```

Four implementations, selected via preset:

* `OpenAIContent` (default) — text-only tool result blocks;
  `supports_images=False`. Used by the `default`, `openai_gpt5`, `xai_grok`
  and `qwen` presets.
* `AnthropicContent` — Anthropic native content with image block support;
  `supports_images=True`. Used by both Anthropic presets.
* `NovaContent` — OpenAI-shape wire format (no native image blocks on the
  Bedrock OpenAI-passthrough path). Used by `aws_nova`.
* `GeminiContent` (models wheel, `tolokaforge_models.policies.gemini`) —
  `OpenAIContent` with `wraps_part_reference_tool_results=True`. Used by every
  Gemini preset.

`wraps_part_reference_tool_results` is read by `LLMClient._convert_messages`
on every `role: tool` message. When it is `True` and the message text is a JSON
object or array that holds a `{"$ref": "<non-empty string>"}` object at any
depth, the text goes out as `{"content": "<the original text>"}`
(`wrap_part_reference_tool_result` in `content_policy.py`). The Gemini API reads
such an object inside `function_response.response` as a reference to one of the
response's multimodal parts (by `display_name`) and refuses the request with
HTTP 400 `INVALID_ARGUMENT` when no part carries that name; an OpenAI-format
converter in front of Gemini (litellm's Gemini translation, and so any gateway
built on it) parses a JSON tool message into `response` verbatim. A tool whose
output embeds a JSON Schema fragment (`"$ref": "#/$defs/X"`) therefore ends the
trial at the next model call. Wrapped, the `$ref` sits inside a string and is
inert; the model reads the same text. Results without a part reference and
non-JSON text go out unchanged, so the structured view is kept for every
ordinary call. The policy is applied by model family, on every route: the
Gemini API direct (the engine's own pinned litellm carries the converter), an
OpenAI-format gateway in front of it, and OpenRouter, whose own converter passes
the raw object today — so a trial's wire shape does not depend on which
converter sits in front of the model. The attribute is part of the
`ToolContentPolicy` surface: `_merge_out_of_tree_policy_registrations` refuses a
`content_policy` registration that lacks it (or `format` / `supports_images`)
at import, so a missing attribute never surfaces as an `AttributeError` on the
first model call of a trial. The `supports_tool_images` / `tool_content_format`
capability overrides select by what a policy does, not by name, and keep the
preset policy's `wraps_part_reference_tool_results`: `supports_tool_images:
false` on a Gemini preset keeps `gemini`, and `supports_tool_images: true` on
one is refused with the gap named, since no registered policy sends image
blocks and wraps (`_select_content_policy` in `presets.py`). A name the
registry does not know is left alone for `_instantiate_slot` to refuse. The
wrap is applied on every `role: tool` path, including each text block kept
next to an image, so a registered image-capable policy that sets the
attribute is guarded without further engine changes. The models wheel checks
the other direction at import: `tolokaforge_models.policies.gemini` refuses to
load on an engine whose `OpenAIContent` lacks the attribute, which covers the
window before `minimum_engine_version` names the engine release that carries
it ([`docs/RELEASING.md`](RELEASING.md) § "When the models wheel starts
needing a newer engine").

## `message_assembly_policy`

```python
class MessageAssemblyPolicy(Protocol):
    @property
    def inject_empty_assistant_filler(self) -> bool: ...
    @property
    def empty_assistant_filler(self) -> str: ...
```

Decides whether empty / whitespace-only assistant `content` on tool-call
turns is substituted with a non-empty filler string, and what that string
is. The seam exists because two provider families reject empty assistant
content alongside `tool_calls` — Bedrock/Nova ("The text field in the
ContentBlock ... is blank") and Moonshot direct (HTTP 400 "the message at
position N with role 'assistant' must not be empty"). Every other
provider accepts the empty shape natively. Wired into
`LLMClient._convert_messages`: when `inject_empty_assistant_filler` is
`True`, the assistant dict's `content` becomes `empty_assistant_filler`;
otherwise it stays `""`.

Two implementations ship:

* `NullMessageAssembly` (default) — `inject_empty_assistant_filler=False`,
  `empty_assistant_filler=""`. Every preset outside the opt-in list below
  carries this. The provider APIs accept empty assistant content
  alongside `tool_calls`.
* `FillEmptyAssistantAssembly(empty_assistant_filler=...)` —
  `inject_empty_assistant_filler=True`; the filler string is data on the
  instance. Two presets opt in:
    * `aws_nova` and `aws_nova_openrouter` — filler defaults to
      `"I'll help you with that."` (Bedrock's rejection is silent on the
      filler shape, so a human-readable phrase is fine).
    * `moonshot_kimi_k3` — filler is a single space `" "` (Moonshot
      direct's rejection is likewise silent on shape, and Kimi K3 shares
      family lineage with the echo-back-prone Gemini line — a bare space
      is the minimum content that clears the check without introducing a
      phrase Kimi could echo back).

The filler string is per-instance data rather than an engine constant
because a universal filler caused the 2026-04-30 Gemini regression: Gemini
Pro pattern-matched the substituted string in past assistant turns and
echoed `"I'll help you with that."` back as its own response content
(~26-38 % of trials on ots_19_airlines). A future provider that needs
the filler declares its own string at the preset overlay layer via
`message_assembly_policy: {name: nova, params: {empty_assistant_filler: "..."}}`,
without touching engine code (registry key `"nova"` is preserved verbatim
as a compatibility surface — user overlay syntax and the
`resolve_policy_names` fingerprint). Routing pinned by
[`tests/canonical/test_message_assembly_filler_routing.py`](../tests/canonical/test_message_assembly_filler_routing.py).

### Actionless completions: reasoning without action, and empty

A generation that comes back with both `text == ""` and `tool_calls == []`
is *actionless*, and two different things produce that shape. The loop
separates them on evidence the result already carries, because reporting
one as the other names the wrong party:

- **Reasoning without action** — reasoning tokens were billed, or
  `finish_reason == "length"`. The provider did not return nothing; it
  returned deliberation and no action. Two sub-shapes occur in practice: a
  model cut off at its output ceiling mid-thought (`finish_reason: length`,
  reasoning filling the completion), and a model that deliberated briefly
  and then stopped of its own accord (`finish_reason: stop`, a few hundred
  reasoning tokens). Resampled under `capabilities.reasoning_stall_retry_count`
  with a `role=user` feedback turn, terminating on exhaustion with
  `TerminationReason.REASONING_WITHOUT_ACTION`, whose evidence string carries
  the `finish_reason` and the completion/reasoning token split it was read
  from. The budget defaults to **1** rather than 0: the billed output tokens
  are positive evidence that another sample is worth drawing, and a model
  that never stalls never pays for it.
- **Provider-side empty completion** — neither signal. The request
  round-tripped and the provider returned nothing, where a resample has no
  evidence behind it. Resampled up to `capabilities.empty_retry_count` times,
  terminating on the `(N + 1)`-th with `TerminationReason.EMPTY_COMPLETION`.
  The default `empty_retry_count = 0` keeps this one-shot terminal for models
  that do not opt in.
- **Provider content filter** — the same actionless shape, but with
  `finish_reason` (or the provider's own `native_finish_reason`, carried on
  `GenerationResult` for routes that post-map a refusal onto `"stop"`) naming a
  content filter. Terminates with `TerminationReason.PROVIDER_CONTENT_FILTER`,
  but what it spends first depends on which of two events arrived:
  - the provider declined the **request** — at or near turn 0, nothing billed.
    Terminal immediately, **no** resample: the verdict is on the content of the
    request, a resample re-sends that content unchanged, so the budget would
    buy a full prompt's input tokens per attempt for an answer that does not
    move.
  - the provider declined **mid-generation** having billed reasoning, which is
    the shape `_is_reasoning_only` recognises. That falls through to the
    reasoning-stall resample, because those turns demonstrably recover: before
    this reason existed they went down that path and came back. If the resample
    does not recover, it still terminates `PROVIDER_CONTENT_FILTER`.

  The reason never becomes `REASONING_WITHOUT_ACTION`. That one sits in
  `EXCLUDED_TYPED_REASONS`, so ending there would take the trial out of the
  measured denominator — which is exactly what the next paragraph says a
  refusal must not do.

All three are recognised immediately after `_generate` — before the assistant
message would be appended — and none advances the outer turn counter. All
terminate with `TrialStatus.FAILED`. The first two sit in
`EXCLUDED_TYPED_REASONS`, so a trial lost to either leaves the measured
denominator rather than scoring zero against the agent.
`PROVIDER_CONTENT_FILTER` deliberately does not: the provider answered the
request by declining it, so the agent had its turn, and the trial is graded a
synthesised failure instead of vanishing from every rate.

The metrics sink records every generation, resampled ones included, because
the trial paid for each call. Presets that observably recover on a resample
raise `empty_retry_count: <N>` on the model preset overlay; both budgets flow
from `capabilities` at `runner.py` construction time.

The distinction from `empty_assistant_filler` above is where the empty
content lives. `empty_assistant_filler` handles empty **content the loop
is about to send back to the provider on a tool-call turn** — Bedrock/Nova
and Moonshot direct reject a request whose assistant turn has empty
`content` alongside `tool_calls`, so those provider families opt in to a
non-empty filler string. Both actionless branches handle empty **content the
provider produced**: appending it would send a request whose tail is a
`role=model` turn with empty `content` and no `tool_calls` on the next
iteration, and Gemini rejects that as an API error. The Gemini-legal-tail
invariant holds across resamples on either branch because the empty
assistant message is still not appended on any of them; only the recovered non-empty result
lands on `messages`. The engine consumes this one wire-shape observation
directly rather than routing it through `classify_loop_error` so post-run
analysis can tell "the model produced nothing" apart from the API-error
class that would otherwise absorb it.

### Output-length retry

A generation that comes back with content and `finish_reason == "length"`
is a *max-tokens truncation*: the model produced tokens but the provider
cut the response at its output budget. `ToolCallingLoop._run_turn` reads
this signal directly from `GenerationResult.finish_reason` — sourced in
`_assemble_result` from `choice.finish_reason`, which litellm post-maps
every current provider's max-tokens reason (native OpenAI `"length"`,
Gemini `MAX_TOKENS`, Anthropic `max_tokens`) to the OpenAI-compatible
string `"length"`. When `capabilities.output_length_retry_count > 0`, the
loop discards the truncated response, appends a `role=user` feedback turn
advising the model that its previous reply was truncated at `max_tokens`
and asking it to split the next action into smaller pieces, and resamples
without appending the truncated assistant message and without advancing
the outer turn counter. On budget exhaustion the loop falls through to
accept-and-continue — the last (still-truncated) response lands as the
assistant turn and the trial continues — so the seam is strictly
recoverable and never a new terminal reason. The metrics sink records
every resampled generation because the trial paid for each call. The
default `output_length_retry_count = 0` accepts the truncated response
as the assistant turn unchanged — the seam is opt-in per preset.

The feedback turn is `MessageRole.USER` — not `MessageRole.SYSTEM` — and
this is load-bearing. Every other inline marker `_run_turn` inserts via
`_append_both` (the empty-completion terminal message, the
`TerminationDecision` system message, the summarize marker, the
`MAX_TURNS` marker) either terminates the loop or advances the outer
turn, so litellm's Anthropic-adapter convention of hoisting an inline
`role=system` message into the top-level `system` parameter of the next
request is inert for them. The output-length retry is the first
`_run_turn` path that inserts a marker *and continues the loop*, so a
`role=system` feedback turn here would be hoisted into the initial
system prompt on the resample rather than landing mid-conversation —
defeating the seam's intent. The `role=user` shape stays positional on
every adapter and mirrors the tool-response pattern that is already
provider-safe on Anthropic / OpenAI / Gemini / Bedrock. A future edit
that reshapes the feedback turn "for consistency" with the other markers
must preserve this constraint or move all four seams onto a shared
positional shape.

Orthogonal to `empty_retry_count` (which fires on empty-shape results
with no content and terminates on exhaustion) and to the loop-level
API-error retry (which replays a raised exception). Each retry class
owns a distinct trigger — content-carrying truncation, empty-shape
completion, raised transient exception — and a dedicated `LoopConfig`
field so a preset can tune them independently. The strictly-empty branch
of `_run_turn` still handles a `finish_reason == "length"` result whose
content is empty (reasoning-budget exhaustion) via `empty_retry_count`,
because the output-length branch nests *inside* the outer
content-carrying gate.

`LoopConfig.output_length_retry_count` flows from
`capabilities.output_length_retry_count` at
[`runner.py`](../tolokaforge/core/runner.py) construction time. No
preset opts in today; canonical
[`tests/canonical/test_output_length_retry_count_preset_routing.py`](../tests/canonical/test_output_length_retry_count_preset_routing.py)
enumerates every currently-registered preset and pins the default. An
observed-evidence opt-in for a specific preset requires the per-workload
truncation rate recorded in the preset comment (matching the discipline
`empty_retry_count`'s `moonshot_kimi_k3` / `anthropic_claude_opus_5`
opt-ins use).

### Parser-error retry

A generation whose `tool_call.function.arguments` string cannot be decoded
by `LLMClient._try_parse_tool_arguments`'s JSON / YAML / repair-JSON /
repair-YAML ladder is structurally malformed: the model produced a
tool_call, but its serialised arguments are not a dict any parser accepted.
`_assemble_result` records one `ParserError(tool_name, raw_arguments,
reason)` per failing call on the sidecar tuple `GenerationResult.parser_errors`
alongside the tolerant `{}` coercion the parser applies. The raw arguments
excerpt is bounded by `PARSER_ERROR_RAW_ARGS_EXCERPT_MAX_CHARS` (500 chars)
so a long garbage payload does not inflate the feedback turn.

When `capabilities.parser_error_retry_count > 0`, the loop discards the
assistant response, appends a `role=user` feedback turn naming the failing
tools, quoting the raw arguments excerpt, and reporting the parse reason,
and resamples without appending the discarded assistant message and without
advancing the outer turn counter. On budget exhaustion the loop falls
through to accept-and-continue — the last (still-malformed) response lands
as the assistant turn with its `{}`-coerced tool_calls preserved, and the
executor either surfaces an `INVALID_ARGUMENTS` tool_result (for tools with
a real schema that rejects `{}`) or runs the tool against empty args (for
no-arg tools). The seam is strictly recoverable and never a new terminal
reason. The metrics sink records every resampled generation because the
trial paid for each call. The default `parser_error_retry_count = 0`
accepts the `{}`-coerced response as the assistant turn unchanged — the
seam is opt-in per preset.

The feedback turn is `MessageRole.USER` — not `MessageRole.SYSTEM` — for
the same load-bearing reason § *Output-length retry* documents above: this
is the second `_run_turn` path that inserts a marker via `_append_both` AND
continues the loop, so a `role=system` marker would be hoisted into the
initial system prompt by litellm's Anthropic-adapter convention rather
than landing mid-conversation, defeating the seam's intent. The `role=user`
shape stays positional on every adapter and mirrors both the tool-response
pattern and the output-length-retry pattern already provider-safe there.

Orthogonal to `empty_retry_count` (empty-shape completion, terminates on
exhaustion), `output_length_retry_count` (content-carrying max-tokens
truncation), and the loop-level API-error retry (raised transient
exception). Each retry class owns a distinct trigger — structurally
malformed args, empty-shape completion, content-carrying truncation,
raised transient exception — and a dedicated `LoopConfig` field so a
preset can tune them independently. The parser-error branch nests
*inside* the outer `if result.text or result.tool_calls:` gate and fires
*before* the output-length branch, so a response that carries both
signals (parser errors AND `finish_reason == "length"`) resamples under
the parser-error budget first — the malformed args are the stronger
signal because the response is structurally broken, not just cut off.

`LoopConfig.parser_error_retry_count` flows from
`capabilities.parser_error_retry_count` at
[`runner.py`](../tolokaforge/core/runner.py) construction time. No
preset opts in today; canonical
[`tests/canonical/test_parser_error_retry_count_preset_routing.py`](../tests/canonical/test_parser_error_retry_count_preset_routing.py)
enumerates every currently-registered preset and pins the default. An
observed-evidence opt-in for a specific preset requires the per-workload
parse-error rate recorded in the preset comment (matching the discipline
`empty_retry_count`'s `moonshot_kimi_k3` / `anthropic_claude_opus_5`
opt-ins use).

### Context-window handoff

`ModelCapabilities.max_context_tokens: int | None` and
`ModelCapabilities.context_watermark: int | None` arm a first-class engine
seam: when the previous generation's `Usage.prompt_tokens +
context_watermark >= max_context_tokens`, `ToolCallingLoop._run_turn`
invokes its `SummarizePolicy` (see
[`tolokaforge/core/summarize_policy.py`](../tolokaforge/core/summarize_policy.py))
before the next `_generate` call and rewrites the wire message list to
`[first_user_message, Message(USER, content=recap)]`. The recorded
`Trajectory.messages` list keeps the full pre-summarize view — the grader's
timeline builder reads that, and every existing timeline construction rule
still holds. Both `None` disable the pre-turn watermark check; a preset
that declares only `max_context_tokens` (for other uses) but not
`context_watermark` never fires summarize either.

The reactive path catches a context-window error inside the same turn.
`is_context_window_exception` recognises one: `LLMClient` re-raises every
provider error wrapped, so it walks the cause chain, and litellm types the
error on some routes only, so a 400 or 413 whose text names the full window
counts too (OpenRouter, a gateway relaying another provider). The client does
not retry such a request.
With summarize armed, the loop calls the policy and
retries `_generate` once inline; without it, the loop ends the trial as
`TerminationReason.CONTEXT_WINDOW_EXCEEDED` rather than in the generic
`ERROR` bucket. Two overflows are left to `classify_loop_error` and are not
the agent's failure: one on the agent's first request, which is a fault of the
set-up, and one the user simulator's own call raised.

Three loud-fail terminals all map to
`TerminationReason.CONTEXT_WINDOW_EXCEEDED` and `TrialStatus.FAILED`:

* The summarize policy returned an empty recap (`SummarizerFailedError`).
* The summarize policy's own `generate` raised
  `ContextWindowExceededError` — the pre-summarize history alone
  exceeds the window. A recap reads the conversation the agent was last
  sent, so after a restart it covers the earlier recap and what followed.
* The post-summarize `_generate` retry raised
  `ContextWindowExceededError` — the compacted wire prompt still
  exceeds the window.

The engine does not iterate summarize: one summarize is one summarize. A
restart also switches the watermark check off until the new conversation has
been measured, because the last prompt size on record is still the old one's.

`LoopConfig.max_context_tokens`, `LoopConfig.context_watermark` and
`LoopConfig.summarize_policy` flow from `ModelCapabilities` at
[`runner.py`](../tolokaforge/core/runner.py) construction time. The
default `SummarizePolicy` implementation `LLMSummarizer` reuses the
trial's own `LLMClient` — the same reasoning model that produced the
history summarizes it. The summarize `generate` call is billed through
the shared `MetricsSink` so its `Usage` and `cost_usd` land in the
trial's `Metrics` alongside the agent's turns; the `MetricsSink`
Protocol exposes `last_prompt_tokens: int | None` for the pre-turn
watermark check and defaults to `None` for subclasses that do not
override.

Composes above the turn budget: a summarize event does not reset the
turn counter, and the `_maybe_summarize` hook fires at the top of every
turn before `_generate`. A summarize on turn `N` records a `role: system`
message `"Context summarized before turn N (...); wire history reset."`
in `Trajectory.messages`; per `docs/GRADING.md` G3/N3 that message is not
an event and the grader threads through it. Grading reads
`Trajectory.messages` (the recorded view), so the pre-summarize timeline
survives end-to-end. Only the wire prompt on subsequent turns sees the
compacted view.

Compatibility surface: the two `ModelCapabilities` slots and the three
`LoopConfig` fields are additive with `None`/no-op defaults, so a preset
that does not name them inherits current behaviour byte-for-byte. The
new `TerminationReason.CONTEXT_WINDOW_EXCEEDED` enum value counts against
the measured denominator (not excluded — a summarize-opted preset that
failed here failed on a measurable in-scope condition; a non-opted
preset had no recovery path so its failure is the model's real long-tail
behaviour). Loop and preset-routing behaviour are pinned by
[`tests/unit/test_tool_calling_loop.py`](../tests/unit/test_tool_calling_loop.py)
and
[`tests/unit/test_failure_attribution.py`](../tests/unit/test_failure_attribution.py).

**Preset opt-ins.** Three shipped presets restart from a recap today:

* `moonshot_kimi_k2` — `max_context_tokens: 120000`,
  `context_watermark: 8000`, on the K3 grounds below.
* `moonshot_kimi_k3` — `max_context_tokens: 128000`,
  `context_watermark: 8000`. Kimi K3's documented 128 K window is the
  provider ceiling; the 8 K free-token watermark is ~6 % headroom sized
  for one reasoning turn plus its tool-call reply. Reasoning-heavy
  multi-turn trajectories on tool-rich packs exhaust the window before
  the turn budget does, and the preset's earlier defences
  (`empty_retry_count`, `tool_output_max_chars`, provider pin) attack
  the growth rate rather than the reset-when-full case.
* `anthropic_claude_4_7` (Opus + Sonnet) — `max_context_tokens:
  200000`, `context_watermark: 12000`. Claude 4.7's documented 200 K
  window fills on signed-thinking-heavy trajectories even under the
  `anthropic_ephemeral` cache (cache read savings do not shrink the
  prompt). 12 K free tokens is ~6 % headroom sized for one
  adaptive-thinking turn (8 K default extended-thinking budget + 4 K
  reply).

Preset routing pinned by
[`tests/canonical/test_context_window_preset_routing.py`](../tests/canonical/test_context_window_preset_routing.py).
Every other shipped preset resolves to both slots `None`; new opt-ins
land alongside the run data that justified the chosen watermark.

#### The model's own note

`ModelCapabilities.context_note: ContextNote | None` replaces the recap with a
note the model writes to itself. The seam and its two thresholds are the same;
what differs is who is asked, what they see and what the restarted conversation
says:

| | recap (`context_note: null`) | note (`context_note: {...}`) |
|---|---|---|
| Asked | a separate conversation, no tools | the conversation that is about to go, with its tools |
| Reads | every step, the first 2,048 characters of each tool result | the conversation as the model was last sent it |
| Restarted wire | opening messages, recap, marker | opening messages, `resume` around the note, a user's message not answered yet |
| Per trial | as often as the window fills | `max_notes` |

```yaml
default:
  max_context_tokens: 1000000
  context_watermark: 150000
  context_note: {}          # or any of the three keys below
```

| Key | Default | Meaning |
|---|---|---|
| `request` | `DEFAULT_REQUEST` | The user message that asks for the note |
| `resume` | `DEFAULT_RESUME` | The user message the model goes on from; holds `{note}` exactly once |
| `max_notes` | `1` | How many times one trial may be asked |

An overlay's `default:` lies under every preset, so the example also turns the
note on for the presets that ship a recap, on their own thresholds. Set
`context_note: null` on those that should keep it.

The default texts explain the situation and name nothing to keep, because what is
worth keeping differs per task. A pack whose agent may speak only once should say
so in `resume`: under `agent_only` a turn without a tool call ends the trial, a
bare "understood" included.

A wrong value is refused when the overlay is loaded, and a note without
`max_context_tokens` and `context_watermark` when the capabilities are built. The
watermark has to leave room for one step's results, the request and the note itself
with its reasoning.

* **The ask** is the conversation as it stands with one more user message. Its calls are
  billed to the trial and are not turns. An answer that calls a tool or says nothing is no note:
  its calls are not executed, and the model is asked once more.
* **No note at the watermark** leaves the trial running on its conversation as it was.
  Over the limit there is nothing to run on, and the trial ends as
  `CONTEXT_WINDOW_EXCEEDED`.
* **A conversation that does not fit** — one step jumped over the limit — is asked
  without its end. Tool results over 2,000 characters are replaced by a line saying that
  the call was executed and its result withheld, or all of the step's results when none
  is that long; a user's message is left out, since the restart repeats it. Earlier
  messages do not change, which a route with signed reasoning requires.
* **Once the notes are spent** the watermark no longer fires. The trial may use the
  rest of the window, and the provider's refusal ends it as
  `CONTEXT_WINDOW_EXCEEDED`.
* **The record.** `Trajectory.messages` keeps the whole conversation and a
  `role: system` marker where the model was asked; the note is in
  `Trajectory.context_note_events`, so no grader reads it as something the agent said.

No shipped preset declares `context_note`. Behaviour is pinned by
[`tests/unit/test_context_note.py`](../tests/unit/test_context_note.py).

### Tool-output truncation

The `content` a `role=tool` message carries into the next prompt is capped
along three axes and the tighter set candidate wins. Ordered narrowest-first
by scope:

- `tools.agent.<tool_name>.output_max_chars: int | None` is the task-yaml
  override — a pack author's per-tool cap on the tool as used in this pack.
  Reserved sibling to the block's per-tool init kwargs. A
  `tools.agent.output_max_chars` sibling of `enabled` is the actor-wide
  default for every tool the block enables, MCP-server tools included; a
  per-tool key replaces it for that tool, and a per-tool `null` leaves the
  tool with no task-side cap. Both are positive ints or `null`, else the
  loader rejects them at authoring time. Only the agent's block takes
  them: the user simulator's tool results are not capped, so the loader
  refuses `output_max_chars` anywhere under `tools.user`, and the engine
  reads the caps off the agent's slice of the registered schemas. See
  [TASKS.md § Capping tool output](TASKS.md#capping-tool-output).
- `ToolPolicy.output_max_chars: int | None` is the per-tool declared bound
  a tool sets on its own output — a status poll that always returns ≤512
  chars declares that shape once at registration and every loop composes it
  correctly.
- `ModelCapabilities.tool_output_max_chars: int | None` is the per-model
  backstop; a preset that names the key applies its cap uniformly to every
  trial that runs on that model. A run config sets it, or clears a preset's
  with `null`, through `models.<role>.capabilities.tool_output_max_chars`
  ([CONFIG.md](CONFIG.md#model-capability-presets) "Available overrides");
  it applies to the agent's loop.

The composition runs at two sites, each using the same shape (`min` of the
set candidates, `None` when none is set). The adapter site
(`native._actor_tool_schemas`) folds the task-yaml override and the
tool-declared bound into the emitted `ToolSchema.output_max_chars`. The
loop site (`ToolCallFunnel.cap_tool_message_content`) folds that emitted
value with the per-model backstop into the per-call effective cap.

Middle-elision uses `keep_head_and_tail` from
[`tolokaforge/core/tool_output_truncation.py`](../tolokaforge/core/tool_output_truncation.py:1)
so accumulated context stays predictable across trials whose tools return
unbounded strings (browser tool DOM dumps, database result sets, RAG hit
lists, task-pack MCP tool output). Reasoning-heavy models are the norm; a
first-class engine policy for bounding tool-output size that lands on the
message history is a general improvement rather than a per-model
workaround. Absent all three axes, tool messages pass through verbatim —
the baseline for presets that do not name the key on tools that do not
declare a cap in a pack that does not override it.

The cap sits **below** the trial's recorder and the grader. The recorder
call inside `ToolCallFunnel.execute` reads the full text through
`resolve_tool_output(tool_result)` before the truncation runs, so the
trial's ordered tool-call record and the grader inputs carry the
untruncated tool output regardless of the cap. Only the string the model
sees on the next prompt is capped.

The marker splices between the preserved head and tail:

```
\n...[{N} of {M} chars omitted; narrow the request to see the rest]...\n
```

`{N}` is the number of chars removed and `{M}` the length of the full
content. The hint is the one recovery that holds for every tool — ask for
less — so a model that would otherwise re-issue the same call learns to add
a filter, a page size or an id. Head and tail are each
`effective_cap // 2` chars long, taken verbatim from the input — so a
compilation output whose first failure is at the top and whose final
error is at the bottom keeps both edges (the two most common tool-output
patterns). Only `Message.content` is capped: `Message.content_blocks`
(multimodal payloads like browser-tool screenshots) passes through
untouched, because a fixed-size per-call image would break if partially
clipped. The `Error: ...` branch — a failed tool call whose message text
prefixes `Error:` for the model — flows through the same cap, so a
runaway error string cannot silently blow past the guarantee.

The cap is a **defensive backstop** above per-tool truncation the tool
itself performs, not a replacement. `persistent_shell` and
`str_replace_editor` truncate their own output at 16 KB chars inside the
tool, with a tool-authored marker that names actionable recovery intent
(`"[…output truncated…]" — re-run with a narrower selector`). Those
markers own semantics the loop layer cannot supply, so the two layers
compose: the tool's own truncation runs first, and whichever of the two
loop caps is tighter absorbs whatever text still reaches the
message-append site. Tools that do not cap themselves (browser DOM, RAG
search, MCP tool output) rely on the loop caps alone.

`LoopConfig.tool_output_max_chars` flows from
`ModelCapabilities.tool_output_max_chars` at
[`runner.py`](../tolokaforge/core/runner.py:1) construction time.
`ToolCallingLoop.tool_output_max_chars_by_tool` — the per-tool map — is
wired from
[`ToolRegistry.output_max_chars_by_tool`](../tolokaforge/tools/registry.py:1)
by the callers that construct the loop over a live registry. Task-pack
tools reach the harness through the runner: the native adapter composes
`ToolPolicy.output_max_chars` with the task-yaml override into
[`ToolSchema.output_max_chars`](GRPC_PROTOCOL.md#toolschemaoutput_max_chars),
the runner emits it on the wire, the harness reads it back via `HasField`,
the conductor lifts the set-only subset into a per-trial map on
`_TrialSetup`, and the map is threaded into `TrialRunner.__init__` and on
into the loop. Preset routing is pinned by
[`tests/canonical/test_tool_output_max_chars_preset_routing.py`](../tests/canonical/test_tool_output_max_chars_preset_routing.py);
the loop-layer behaviour and the helper contract are pinned by
[`tests/unit/test_tool_calling_loop.py`](../tests/unit/test_tool_calling_loop.py)
and
[`tests/unit/test_tool_output_truncation.py`](../tests/unit/test_tool_output_truncation.py).

### Preset-level reply contract

`ModelCapabilities.default_agent_prompt_contract: str | None` names the reply
contract a model gets when it works a task on its own. It is preset data of the
same shape as `default_max_turns`: a value the run can still override, resolved
to text by
[`resolve_agent_prompt_contract`](../tolokaforge/core/agent_prompt_contract.py)
and composed ahead of the task's own document by `build_system_prompt`.

Not every model needs one. Some narrate their reasoning unprompted and some stop
when nothing rewards it, and on a benchmark whose grader reads the container
rather than the transcript, nothing does. The measured spread is wide — one
model wrote text on 5 of 2,239 assistant turns here against 100% under a harness
whose prompt asks for it, scoring 0.321 against 0.826 on the same tasks. The knob
is per-preset because the behaviour is per-model. See
[ADR-0052](adr/0052-agent-reply-contract.md).

Precedence, lowest to highest:

1. `ModelCapabilities.default_agent_prompt_contract` — this model's preset.
   Applies **only** when `TaskConfig.interaction_mode` is `agent_only`: the
   shipped text tells an agent that a message carrying no tool call ends the
   task, which is what `AgentOnlyTurnPolicy` does and what a conversational turn
   policy does not.
2. `TaskConfig.agent_prompt_contract` — this task names one, in either mode.
3. `task.policies["agent_system_prompt"]` — an inline prompt, reproduced byte
   for byte; no contract is composed onto it.

`None` (the default) leaves a solo task on the prompt-authoring chain alone.

### Per-model turn-budget default

`ModelCapabilities.default_max_turns: int | None` is the preset-level value
default for the per-trial turn budget when the task did not declare its own
`TaskConfig.max_turns`. Different models converge to a done state in
different numbers of steps on the same task: a model whose per-turn edit
style is more granular (more per-turn tool calls, smaller diffs per call)
exhausts a given absolute budget on a task that a coarser-grained model
completes in fewer turns. A first-class preset knob for the per-trial base
budget is a general-harness improvement rather than a per-model workaround.
`None` (the default) leaves the engine-wide fallback
`DEFAULT_MAX_TURNS = 50` in place for presets that do not name the key.

The conductor's
[`resolve_max_turns`](../tolokaforge/core/conductor.py) composes three
inputs into the effective per-trial budget:

* `TaskConfig.max_turns` — task-declared. When set, it is authoritative for
  the task's own semantics.
* `OrchestratorConfig.max_turns` — the operator's run-level ceiling. Always
  applies as a `min(base, run_cap)` clamp when set.
* `ModelCapabilities.default_max_turns` — the preset-level value default.
  Consulted only when the task did not pin its own budget; it supplies the
  base value that the operator's cap then ceilings.

Precedence:

1. Task pinned `max_turns` → effective = `min(task_max_turns, run_cap)` when
   both set, else `task_max_turns`.
2. Task did not pin `max_turns` → base = `default_max_turns` when set, else
   `DEFAULT_MAX_TURNS = 50`; effective = `min(base, run_cap)` when the run
   cap is set, else `base`.

Preset routing is pinned by
[`tests/canonical/test_default_max_turns_preset_routing.py`](../tests/canonical/test_default_max_turns_preset_routing.py);
the precedence body is pinned by
[`tests/unit/test_conductor.py`](../tests/unit/test_conductor.py)
(`TestResolveMaxTurns`).

Two presets opt in at `default_max_turns: 90`, for the same reason:
`gemini_31_pro_preview` and `moonshot_kimi_k2`. Both lines have a
per-turn edit style more granular than the framework baseline, so the
same absolute budget exhausts earlier on tasks a coarser-grained model
completes in fewer turns; 90 is the conservative lift over the 50-turn
framework default. Kimi K2 is the finer-grained of the two — median 260
completion tokens per turn against 419 for `claude-sonnet-4.6` and 756
for `gpt-5.6-sol` on one ten-task sample.
The overlay carries the generic `gemini` policy trio (`reasoning_codec`,
`schema_sanitizer`, `response_policy`) verbatim, so the preset's only
functional divergence from the shared `gemini` route is the turn-budget
default. Exact-match globs (`google/gemini-3.1-pro-preview` and its
OpenRouter-prefixed variant) sit BEFORE the generic `gemini` block in
[`model_presets.yaml`](../tolokaforge_models/src/tolokaforge_models/data/model_presets.yaml)
so first-match-wins picks up the overlay; adjacent Pro slugs (2.5, 3.0,
3.1 GA) and every Flash lineage member continue to route through the
generic `gemini` preset and inherit the framework default.

## `response_policy`

Tool-call argument post-processing.

```python
class ResponsePolicy(Protocol):
    def parse_arguments(
        self,
        arguments: dict[str, Any],
        *,
        param_types: Mapping[str, str] | None = None,
        param_schema: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]: ...
```

Implementations:

* `StandardResponse` — no-op (default for OpenAI / Anthropic).
* `UnwrapInputResponse` — strips Nova/Bedrock's `{input: {...}}` wrapper.
* `JsonCoerceResponse` — defence against open-weights stringification:
  decodes JSON-encoded array / object arguments back to native shape,
  except for a parameter the schema declares `string`: it carries text the
  tool parses itself, so it is never decoded. A union of `string` with a
  container (`str | list[str]`) is not a `string` parameter and is decoded as
  before. When `param_types` is supplied, also coerces `''` → `[]` /
  `''` → `{}` for declared `array` / `object` parameters (the qwen
  `equipment: ''` bug class).
* `ArrayDictMapResponse` — composes `JsonCoerceResponse` plus the reverse
  pivot of `StrictSchema`'s dict-map → array conversion. Used by
  `openai_gpt5`, `openai_gpt6`, `xai_grok`, `gemini` and the other
  `strict`-lineage presets. With `param_schema` the pivot is
  [`reverse_dict_map_arrays`](../tolokaforge/core/llm/response_policy.py):
  it walks the arguments and the tool's **original** schema together and
  fires wherever that schema declares `additionalProperties: {schema}` —
  root parameters, fields of nested objects (`arguments.path`), array
  items, `Optional[...]` branches, the values of other dict-maps — and
  nowhere else, so a `list[Model]` whose model has a field named `key` is
  never mistaken for a map. "Dict-map" is the sanitiser's own definition
  ([`typed_dict_map_value_schema`](../tolokaforge/core/llm/schema_sanitizer.py)),
  so a node that also declares `properties` reverses too. `allOf` branches
  all apply; an `anyOf` / `oneOf` picks the branch whose discriminator
  (`const`) agrees with the value, then the one sharing the most property
  names, then the first whose JSON type fits. A `str` where the schema
  declares an object or array is JSON-decoded (the nested counterpart of
  `coerce_json_strings`). The scalar carriage (`[{key, value}]`) unwraps to
  the bare value; the `{k: {"value": v}}` wrapper some models emit natively
  unwraps only when `v` fits the value schema, so a genuine inner map on a
  `Dict[str, Dict[str, str]]` stays one. A bare `{key, value}` on a scalar
  map is read as a single pivoted item only when `value` fits the value
  schema. Without `param_schema` the historical root-level shape heuristic
  applies.
* `MinimaxM3TagRecoveryResponse` — composite for the MiniMax-M3 `tags`
  corruption (`minimax` preset, registry name `minimax_m3_tags`), shipped
  by [`tolokaforge-models`](../tolokaforge_models/src/tolokaforge_models/policies/minimax.py).
  M3's XML → JSON tool-call conversion mangles the `tags` array on every
  emission (`{"item": X}` 76 %, JSON-encoded / empty string 23 %). The
  composite chains `JsonRecursiveCoerceResponse` (stringified-list → list,
  `''` → `[]`) then `ItemRecursiveUnwrapResponse` (`{"item": X}` → list,
  recursing into the parent so `{"item": {"item": "a"}}` flattens to
  `["a"]`). Both recurse into the `updates` / `item` parent but are scoped
  to the `ARRAY_SITES` allowlist (`updates.tags`, `item.tags`) — the
  empty-string → `[]` coercion is tied to those declared-array sites so
  it can never fire on a scalar field. Scalar strings are never promoted,
  `None` is never touched, multi-key dicts are left unchanged, and
  already-valid `list[str]` tags pass through unchanged (zero false
  positives). M2.7 emits native `tags` lists and is not in this preset.
  See AGENTS.md gotcha #25.

`param_types` is a `Mapping[str, str]` from root-level parameter name to
its post-sanitised JSON-Schema `type`. `LLMClient._assemble_result` builds
this map once per call from the post-`schema_sanitizer` tool list and
passes it on every `parse_arguments` invocation, so schema-aware recovery
fires automatically without policy-level branching. When the model emits
an argument whose root-level shape is wrong (empty string for an array,
JSON-encoded array of `{key,…}` objects for a dict-map), the response
policy recovers the correct native shape before the tool implementation
sees it.

`param_schema` is the called tool's **original** `parameters` JSON Schema
(pre-sanitiser, `$defs` included). The client passes it on every
`parse_arguments` invocation whose policy declares the keyword (checked
once per policy class via `inspect.signature`), so a policy written against
the two-argument contract — an older `tolokaforge-models` wheel, an
out-of-tree plugin — keeps working and simply falls back to its root-level
heuristics.

## `assistant_text_policy`

```python
class AssistantTextPolicy(Protocol):
    def parse_assistant_text(
        self, text: str, *, model_config: ModelConfig
    ) -> str: ...
```

Reshapes the assistant's textual reply between litellm's parse and
`GenerationResult.text` — the string that lands in `trajectory.yaml`,
transcript graders, and LLM-judge input. Wired into
[`LLMClient._assemble_result`](../tolokaforge/core/llm/client.py): after
`text = message.content or ""` the client calls
`self.capabilities.assistant_text_policy.parse_assistant_text(text, model_config=self.config)`
and stores the return value. The full text is passed unmodified so a
subclass can dispatch on structure (start/end markers, template tokens)
rather than on a pre-digested slice; `ModelConfig` is threaded through so
a single subclass can match by resolved model name, provider, or
capability overrides.

The mock-generator path at `_assemble_result`'s synthetic branch is
deliberately excluded — offline tests inject deterministic strings and
must stay policy-agnostic, otherwise every offline fixture couples to
whatever preset the run resolves.

One implementation ships:

* `PassthroughAssistantText` (default) — returns the text unchanged.
  Every shipped preset resolves to this class, so wire output is
  byte-identical to a hookless client.

**Load-bearing case — Cohere marker stripping ([#929](https://github.com/Toloka/tolokaforge/issues/929)).**
Cohere Command-A+ wraps every reply in `<|START_TEXT|>…<|END_TEXT|>`
delimiters on the wire; `ResponsePolicy` reshapes only tool-call
arguments, so pre-slot the delimiters flowed into `trajectory.yaml` and
depressed LLM-judge scores. Under this slot a `CohereMarkerAssistantText`
subclass in `tolokaforge_models/policies/` strips the markers without any
engine edit — proven by
[`tests/unit/llm/test_assistant_text_policy_seam.py`](../tests/unit/llm/test_assistant_text_policy_seam.py),
which threads a fixture-scope subclass through
`build_capabilities` → `_assemble_result` and asserts the markers are
gone.

## `capabilities`

```python
@dataclass(frozen=True)
class ModelCapabilities:
    schema_sanitizer:        ToolSchemaSanitizer   = field(default_factory=PassthroughSchema)
    prompt_policy:           SystemPromptPolicy    = field(default_factory=NoPromptEnrichment)
    content_policy:          ToolContentPolicy     = field(default_factory=OpenAIContent)
    params_policy:           GenerationParams      = field(default_factory=GenerationParams)
    response_policy:         ResponsePolicy        = field(default_factory=StandardResponse)
    reasoning_codec:         ReasoningCodec        = field(default_factory=NoReasoningCodec)
    cache_policy:            CachePolicy           = field(default_factory=NoCache)
    message_assembly_policy: MessageAssemblyPolicy = field(default_factory=NullMessageAssembly)
    assistant_text_policy:   AssistantTextPolicy   = field(default_factory=PassthroughAssistantText)
```

## `presets`

`build_capabilities(model_name, provider, overrides)` walks the merge order
`default → matched preset → provider overlay → overrides` and constructs a
fresh `ModelCapabilities`. Presets live in
[`tolokaforge_models/data/model_presets.yaml`](../tolokaforge_models/src/tolokaforge_models/data/model_presets.yaml).

### Preset coverage

Per-preset policy wiring as shipped today. The `StrictSchema` presets
(`openai_gpt5`, `xai_grok`) cover `Decimal` look-ahead regex and typed
`Dict[str, T]` parameters with `strict` + `array_dict_map`. `openai_gpt5`,
`openai_gpt6` and `openai_o_series` also declare `supports_sampling_params:
false` (§ litellm OpenRouter routing caveat). Keep this table in sync with
[`model_presets.yaml`](../tolokaforge_models/src/tolokaforge_models/data/model_presets.yaml).

| Preset                 | Match globs                                                                                                               | `schema_sanitizer` | `response_policy` | `prompt_policy`  | `content_policy` | `reasoning_codec` | `message_assembly_policy` | `assistant_text_policy` |
|------------------------|---------------------------------------------------------------------------------------------------------------------------|--------------------|-------------------|------------------|------------------|-------------------|---------------------------|-------------------------|
| `default`              | *(fallthrough)*                                                                                                           | `passthrough`      | `standard`        | `none`           | `openai`         | `none`            | `null`                    | `passthrough`           |
| `anthropic_claude_4_7` | `anthropic/claude-{opus,sonnet}-4.7*`, `*claude-{opus,sonnet}-4.7*`                                                       | `passthrough`      | `standard`        | `none`           | `anthropic`      | `anthropic`       | `null`                    | `passthrough`           |
| `anthropic`            | `anthropic/*`, `*/anthropic/*`, `*claude*`                                                                                | `passthrough`      | `standard`        | `none`           | `anthropic`      | `anthropic`       | `null`                    | `passthrough`           |
| `openai_gpt5`          | `openai/gpt-5*`, `*gpt-5*`                                                                                                | `strict`           | `array_dict_map`  | `none`           | `openai`         | `openai`          | `null`                    | `passthrough`           |
| `openai_gpt6`          | `openai/gpt-6*`, `*gpt-6*`                                                                                                | `strict`           | `array_dict_map`  | `none`           | `openai`         | `openai`          | `null`                    | `passthrough`           |
| `openai_o_series`      | `openai/o{1,3,4}*`, bare `o1` / `o3`, their tiers (`o3-mini*`, dated `o3-20*`, …) and `o4-mini*`, and their `*/` siblings | `passthrough`      | `standard`        | `none`           | `openai`         | `none`            | `null`                    | `passthrough`           |
| `xai_grok`             | `x-ai/*`, `xai/*`, `*/x-ai/*`, `*/xai/*`, `grok*`, `*/grok*`                                                              | `strict`           | `array_dict_map`  | `none`           | `openai`         | `openai_summary_replay` | `null`              | `passthrough`           |
| `qwen`                 | `qwen/*`, `*/qwen/*`, `qwen3*`, `*/qwen3*`                                                                                | `passthrough`      | `json_coerce`     | `dict_map_hints` | `openai`         | `openai_summary_replay` | `null`              | `passthrough`           |
| `aws_nova`             | `nova*` (+ provider `nova`)                                                                                               | `passthrough`      | `unwrap_input`    | `none`           | `nova`           | `none`            | `nova`                    | `passthrough`           |
| `moonshot_kimi_k3`     | `moonshotai/kimi-k3*`, `*kimi-k3*`                                                                                        | `passthrough`      | `standard`        | `none`           | `openai`         | `openai_summary_replay` | `nova` (filler `" "`) | `passthrough`           |
| `gemini`               | `google/gemini-*`, `*/google/gemini-*`, `gemini/gemini-*`, `*/gemini/gemini-*`, `*gemini-3*`, `*gemini-2.5*`              | `gemini`           | `array_dict_map`  | `none`           | `gemini`         | `gemini`          | `null`                | `passthrough`           |

Order matters — first match wins. `anthropic_claude_4_7` is declared
*before* the generic `anthropic` preset so Claude 4.7 picks up its
thinking-kwarg routing instead of falling through to the adaptive-effort
path that 4.7 ignores (see
[plans/eval_output_new_diagnosis.md](../plans/eval_output_new_diagnosis.md)
Part 4).

A route prefix does not change the preset, except for presets that route by
`match_provider` (`aws_nova`, whose `nova` prefix is a litellm provider
namespace, not a vendor segment). For every glob G that does not start with
`*`, `<route>/G` resolves to the preset that owns G: G has an anchored `*/G`
sibling unless a leading-`*` glob in the same preset already covers the routed
name (`*gpt-5*` covers `openrouter/openai/gpt-5.5`). So
`openrouter/qwen/qwen3-coder`, `litellm_proxy/qwen/qwen3-coder` and
`self-hosted/qwen3.6-35b-a3b` resolve to `qwen` exactly as `qwen/qwen3-coder`
does. A leading-`*` glob is anchored on a `/` boundary (`*/qwen3*`, not
`*qwen3*`, which would claim any name that merely contains `qwen3`); the
anywhere-matching globs shipped today are a frozen list.

A model-specific preset declared ahead of its family preset also lists its
vendor-dropped name (`gemini-3.5-flash` and `*/gemini-3.5-flash` on
`gemini_35_flash_recursive`), so a gateway that serves the model without the
vendor segment does not land in the family preset. Three
`openai_summary_replay` presets measured on the OpenRouter route alone
(`xai_grok_4_6`, `z_ai_glm_5_3`, `deepseek_v4_flash_0731_resolve`) are the
exception: their replay rebuilds OpenRouter's `reasoning_details` envelope, and
a vendor-dropped name is never an OpenRouter slug. What ties them to the route
is where they were measured, not the codec: `cohere_command_a_plus_05_2026`
shares the codec but was measured on `azure_ai`. The three claim only
vendor-anchored names under any route prefix, so `self-hosted/grok-4.6`
resolves to `xai_grok` and `self-hosted/glm-5.3` to
`openrouter_dict_stringify_recovery`. The test names them in
`_OPENROUTER_TIED_REPLAY_PRESETS`.

[`test_preset_route_prefix_routing.py`](../tests/canonical/test_preset_route_prefix_routing.py)
enforces all of this for every bundled glob and every `pricing.json` slug. A
failure names the `preset:glob` whose routed name resolves elsewhere and
suggests the `*/G` sibling to add.

Because the match is whole-entry and first-match-wins, a slug that lands on a
broad multi-vendor preset inherits that preset's silence on every budget knob
even when a near-identical sibling slug routes to a narrower preset that
declares several. `scripts/analysis/audit_preset_fallthrough.py` reports that
asymmetry — resolved preset, declared knobs and OpenRouter context window per
slug, plus the presets whose `max_context_tokens + context_watermark`
disagrees with the smallest real window their globs cover. See
[`scripts/README.md`](../scripts/README.md) § Preset fall-through audit.

`qwen` keeps the dict schema (`passthrough`) and pairs `dict_map_hints` with
`json_coerce`: Qwen never picks the array shape, so the prompt hint names the
dict format and `json_coerce` decodes the arguments Qwen sends as stringified
JSON. The hint is baked in because every Qwen call with a typed dict-map needs
it. Other presets opt in to the hint via the `capabilities:
{dict_map_prompt_hints: true}` override on the model config — see the
translation layer in
[`tolokaforge/core/llm/presets.py`](../tolokaforge/core/llm/presets.py) §
`_apply_config_overrides`.

### Fingerprint helpers

Three public helpers on [`tolokaforge.core.llm.presets`](../tolokaforge/core/llm/presets.py)
produce the JSON-serialisable preset fingerprint landed on
`task.yaml.model_config.<role>.resolved` (see
[`docs/OUTPUT_FORMAT.md`](OUTPUT_FORMAT.md) § `task.yaml`).

* `resolve_effective_preset(model_name, provider) -> str` — mirrors
  `_match_preset`'s first-match-wins routing but returns the preset
  identifier only. Returns `"default"` when no preset matched. Use this
  to label a run with its effective preset name.
* `resolve_policy_names(capabilities) -> dict[str, str]` — reverse-lookup
  from policy instances on a `ModelCapabilities` to the registry names
  (`schema_sanitizer`, `prompt_policy`, `content_policy`,
  `response_policy`, `reasoning_codec`, `cache_policy`,
  `message_assembly_policy`, `assistant_text_policy`). `params_policy`
  is intentionally omitted — it is a stateful `GenerationParams`
  dataclass whose constructor kwargs are already serialised alongside
  the fingerprint via `model_config.<role>.capabilities`, not a
  single-named policy.
* `resolve_context_controls(capabilities) -> dict[str, Any]` — the
  context-control values the route actually runs under:
  `reasoning_history`, `observation_window`,
  `observation_window_polling`, `tool_output_max_chars` (the per-model cap
  after a run config's override or `null`), `max_context_tokens`,
  `context_watermark` and `context_note`. `reasoning_history` is the **effective**
  setting from
  [`effective_reasoning_history`](../tolokaforge/core/llm/reasoning_history.py),
  so a codec declaring `forced_history` is recorded as what it forced,
  not as what the preset asked for. Compare it against the requested
  `model_config.<role>.capabilities.reasoning_history` to assert that a
  setting survived resolution.

`resolve_effective_preset` and `resolve_policy_names` raise `ValueError`
on unknown inputs rather than returning
placeholders — per AGENTS.md rule #1 we surface drift immediately. Unit
guard: [`tests/unit/llm/test_preset_fingerprint.py`](../tests/unit/llm/test_preset_fingerprint.py)
parametrises over every preset in
[`model_presets.yaml`](../tolokaforge_models/src/tolokaforge_models/data/model_presets.yaml) and
plants a rogue policy instance to confirm the raise path.

Next to `resolve_effective_preset`,
`unclaimed_route_family(model_name, provider) -> UnclaimedRouteFamily | None`
reports a route-prefixed name whose full name resolves to `"default"` while
its last `/` segment resolves to a preset, and `None` otherwise. The frozen
`UnclaimedRouteFamily` carries `model_name`, `provider`, `last_segment` and
`family` (the preset the last segment matches), plus the `remedy` text. It
reads the merged table, overlays included. `unclaimed_route_families(models)`
returns `(path, finding)` for every hit across a run's model configs,
fallbacks included. `config validate` reports each as a WARNING at
`<path>.name` with the remedy as its hint; the run logs each once after its
tasks load as the `UNCLAIMED_ROUTE_FAMILY` event, with the finding's fields
and `path` as context. Unit guard: [`tests/unit/llm/test_route_family_warning.py`](../tests/unit/llm/test_route_family_warning.py).

`ignored_sampling_params(models)` returns `(path, IgnoredSamplingParam)` for
every explicit, non-null `temperature` / `top_p` across a run's model configs,
fallbacks included and `models.user.temperature` excluded, that the config's
capabilities (its own `capabilities` overrides applied) do not send. The frozen
`IgnoredSamplingParam` carries `field`, `model_name`, `provider` and `preset`,
plus the `remedy` text; `path` is `<config path>.<field>`. `config validate`
reports each as a WARNING at that path with the remedy as its hint; the run logs
each once after its tasks load as the `IGNORED_SAMPLING_PARAM` event, with the
finding's fields and `path` as context. `capability_override_errors(models)`
returns `(path, CapabilityOverrideError)` for every model config, fallbacks
included, whose capabilities do not build, whether or not it sets a sampling
value or the run builds that role. The keyword-only error carries `path` and
`reason`, and pickles. `path` is `<config path>.capabilities` when the config's
own `capabilities` block is the cause: a key outside the recognised overrides, or
a recognised one the matched preset's policies cannot take (`OpenAIReasoningCodec()
takes no arguments`). It is `(presets)` when the same name and provider do not
build without that block either (a preset or overlay conflict), and such a
conflict several configs share is named once with `build_capabilities`'s own
message. `config validate` reports each as an ERROR at `err.path`, `run` /
`prepare` / `worker` refuse to start naming all of them, and
`ignored_sampling_params` passes every such config over while still reporting the
others. Unit guards:
[`tests/unit/test_sampling_temperature.py`](../tests/unit/test_sampling_temperature.py),
[`tests/unit/llm/test_preset_overrides.py`](../tests/unit/llm/test_preset_overrides.py).

### Startup validation

Two install-time gates fire at
[`tolokaforge.core.llm.presets`](../tolokaforge/core/llm/presets.py) import
— before any `RunConfig` load, before the orchestrator or runner spawn any
child — so a bad `tolokaforge-models` install pair fails the process at
boot rather than at the first LLM call.

1. **Minimum-engine-version gate.**
   [`_check_minimum_engine_version()`](../tolokaforge/core/model_data.py)
   imports `tolokaforge_models` and reads
   `tolokaforge_models.minimum_engine_version`. Two failure branches:

   * `tolokaforge_models` is not importable → `RuntimeError` naming the
     `pip install tolokaforge-models` install instruction, chained from
     the underlying `ImportError`.
   * The installed engine version does not satisfy the specifier →
     `RuntimeError` naming both the installed engine version and the
     models-wheel floor (`>=0.17,<0.18`), with the actionable "upgrade
     the engine or downgrade the models wheel" hint.

   Engine version resolution goes through
   [`_resolve_engine_version()`](../tolokaforge/core/model_data.py), which
   tries the `tolokaforge` distribution first and falls back to
   `tolokaforge-runner-subset`; the same gate fires unchanged inside the
   runner subset image, whose distribution name differs from the base
   wheel.

2. **Class-name-existence gate.**
   [`_check_class_names_resolve()`](../tolokaforge/core/llm/presets.py)
   walks the bundled `model_presets.yaml` — every slot on the `default`
   block, every entry under `presets`, every entry under `providers` —
   and asserts that every referenced policy name (either a bare
   `schema_sanitizer: gemini` string or the `name` key of a
   `{name, params}` mapping) is a key of the merged `_POLICY_REGISTRIES`.
   Unresolved names raise `RuntimeError` naming every offending
   `(where, slot, policy)` triple with a
   [`difflib.get_close_matches`](https://docs.python.org/3/library/difflib.html#difflib.get_close_matches)
   suggestion drawn from the registry's live keyset. Runs after the
   `tolokaforge-models` entry-point merge, so it covers both engine
   defaults and out-of-tree registrations.

Canonical locks:
[`tests/canonical/test_models_wheel_absent.py`](../tests/canonical/test_models_wheel_absent.py),
[`tests/canonical/test_minimum_engine_version_gate.py`](../tests/canonical/test_minimum_engine_version_gate.py),
[`tests/canonical/test_class_name_existence_gate.py`](../tests/canonical/test_class_name_existence_gate.py).

## Public helper API

Every engine-general helper and base-class hook a per-model policy subclass
composes with is documented public API. Each name below carries the compat
guarantee **"stable within the v0.17.x minor series; removal or signature
change requires a deprecation announcement."** — the same guarantee ADR-0030
§ Requirements (4) makes the seam meet for out-of-tree per-model classes.
The [ADR-0030](adr/0030-tolokaforge-models-split.md) cutover
([#938](https://github.com/Toloka/tolokaforge/issues/938)) relocates the
per-model subclasses on top of exactly this surface.

### Engine-general helpers

Free functions, re-exported from `tolokaforge.core.llm`:

| Helper | Module | What it does |
|---|---|---|
| [`coerce_json_strings`](../tolokaforge/core/llm/response_policy.py) | `response_policy` | Decode stringified JSON arrays / objects in tool-call arguments back to native values. Heuristic: a `str` whose first non-whitespace character is `[` or `{` and whose `json.loads` returns a `list` / `dict`. Scalar JSON literals (`"42"` → `42`) are never promoted — string IDs would silently corrupt. With `param_types`, a parameter declared `string` carries text the tool parses itself and is never decoded. |
| [`coerce_empty_containers`](../tolokaforge/core/llm/response_policy.py) | `response_policy` | Schema-aware recovery: coerces `""` → `[]` / `""` → `{}` for declared `array` / `object` / `dict_map` parameters. No-op without `param_types`; `""` on a `string` parameter passes through. |
| [`find_additional_properties`](../tolokaforge/core/llm/dict_maps.py) | `dict_maps` | Locate an `additionalProperties` declaration on a property schema or any of its `anyOf` / `oneOf` branches. Handles the Pydantic `Optional[Dict[str, T]]` shape (`anyOf=[{additionalProperties:T}, {null}]`). |

All three are consumed by shipped per-model policies — `JsonCoerceResponse`
and `ArrayDictMapResponse` compose `coerce_json_strings` / `coerce_empty_containers`
(engine-side); the models-wheel `MinimaxM3TagRecoveryResponse` reuses
`coerce_json_strings` for its tags-site recovery, and `RefResolvingDictMapHints`
composes `find_additional_properties`. Both are the intended entry points for
out-of-tree recovery classes.

### `StrictSchema` public hooks

`StrictSchema` is the extensible base for strict-validator sanitisers
(`openai_gpt5`, `xai_grok`, `qwen`, `gemini` presets). Two hook shapes:

**Overridable classmethod:**

* [`inline_refs_in_tool(cls, tool)`](../tolokaforge/core/llm/schema_sanitizer.py) — resolves per-tool `$ref` against the tool's parameter-level `$defs` block and drops the now-stale `$defs`. Subclasses that need cycle tolerance override this hook rather than reaching into `_inline_refs` (see [`GeminiRecursiveSchema`](../tolokaforge_models/src/tolokaforge_models/policies/gemini.py) — it substitutes a permissive open-object schema at any point of cyclic re-entry).

**Class-attribute hooks** — six flags on the class body, declared with
`ClassVar[…]` so a subclass method that mis-writes `self.<hook> = ...`
surfaces as a type-checker error rather than a silent instance-attribute
shadow:

| Attribute | Type | Default | Effect when overridden |
|---|---|---|---|
| `KEY_FIELD` | `ClassVar[str]` | `"key"` | Name of the synthetic key field on dict-map → array conversion. |
| `VALUE_FIELD` | `ClassVar[str]` | `"value"` | Name of the synthetic scalar-value field (only emitted when `carry_scalar_dict_map_value` is `True`). |
| `carry_scalar_dict_map_value` | `ClassVar[bool]` | `True` | Emit a synthetic `value` field for scalar-valued dict-maps so `Dict[str, str]` items are `{key, value}`, not a value-less `{key}`. `ArrayDictMapResponse` reverses it by the original schema. Override to `False` only with a response policy that expects the value-less shape. |
| `flatten_oneof_discriminator` | `ClassVar[bool]` | `False` | Flatten `oneOf` discriminated unions into a single object schema — Gemini needs this because its tool spec is a JSON-Schema subset that does not document `oneOf` / `discriminator`. |
| `strip_parameters_root_description` | `ClassVar[bool]` | `True` | Strip Pydantic's class-docstring artefact at the parameters root (redundant with `function.description` for strict validators). Gemini sets `False` — evidence shows the strip hurts on some flat tool schemas. |
| `strip_re2_incompatible_patterns` | `ClassVar[bool]` | `True` | Remove `pattern` values containing lookarounds / backreferences (OpenAI / xAI / Qwen-strict raise 500 on these). Gemini appears to pass RE2-incompatible patterns through unchanged and overrides to `False`. |

The defaults preserve the shipped OpenAI / xAI Grok behaviour.
[`GeminiSchema`](../tolokaforge_models/src/tolokaforge_models/policies/gemini.py) subclasses
`StrictSchema` and toggles the four booleans plus `VALUE_FIELD`;
`GeminiRecursiveSchema` subclasses `GeminiSchema` and additionally overrides
`inline_refs_in_tool`. Neither reaches into any `_`-prefixed symbol.

### `DictMapHints` public hook

`DictMapHints.build_hints(self, tools)` — public overridable instance method
on [`prompt_policy.py`](../tolokaforge/core/llm/prompt_policy.py). Called
by `enrich` when both `system` and `tools` are non-empty; returns the hint
text to append to the system prompt. Subclasses that need to close over
instance state (e.g. `RefResolvingDictMapHints` — the `$ref`-resolving +
one-level-nested variant used by the `thinkingmachines/inkling` route)
override the method directly (see
[`RefResolvingDictMapHints`](../tolokaforge_models/src/tolokaforge_models/policies/inkling.py) for
the shipped example); the shape is an instance method so the override needs
no `# type: ignore[override]` marker.

### Public-API boundary guardrail

[`tests/unit/llm/test_public_api_boundary.py`](../tests/unit/llm/test_public_api_boundary.py)
locks the invariant that every currently-shipped per-model subclass /
composite class reaches the engine through public API only. Four static /
runtime checks parse each entry's source via `ast` and walk
`_POLICY_REGISTRIES`:

* **`test_no_private_symbol_imports`** — rejects any `from tolokaforge.core.llm.<mod> import _<name>` in the subclass module.
* **`test_no_private_base_method_override`** — rejects a subclass method starting with `_` that shadows a base-class method of the same name (via `inspect.getmembers` on the concrete base).
* **`test_no_private_attribute_access_on_self_or_super`** — rejects `self._<attr>` / `cls._<attr>` / `super()._<attr>` reads whose `<attr>` is not defined locally in the subclass body.
* **`test_no_per_model_subclass_is_registered_engine_side`** — walks `_POLICY_REGISTRIES` and asserts no class registered from `tolokaforge.core.llm.*` extends another registered class. That shape is a per-model subclass sitting on the engine side of the boundary, exactly what the auto-integration would recreate if a resolve agent wrote into an engine module.

A per-model subclass added to a preset registry that regresses into a
`_`-prefixed name fails one of the four checks at test-import time — before
the [#938](https://github.com/Toloka/tolokaforge/issues/938) cutover can
bake the violation into `tolokaforge_models/policies/`. When adding a new
per-model subclass, put it under `tolokaforge_models/.../policies/<family>.py` (the guardrail
derives its audit set from the registries, so there is no list to update) and either compose the
public helpers above or promote the private you need to public API in the
same PR (see [ADR-0030 § Follow-ups (8)](adr/0030-tolokaforge-models-split.md)).

## `client`

`LLMClient(config: ModelConfig, *, rate_limit_probe: RateLimitProbeConfig | None = None)`
composes a `ModelCapabilities` and wraps litellm's `completion()`.
`generate(...)` returns a `GenerationResult` carrying `text`, `tool_calls`,
`usage: Usage`, `latency_s`, `cost_usd`,
`reasoning: StructuredReasoning | None`, and `effective_system_prompt`.
See § `usage` above for the full Usage schema and accumulation contract.

`BuiltinUserSimulator` wraps `LLMClient` for tau-bench-style user simulation with
`scripted` or `llm` modes. An `llm`-mode reply is delivered only if it survives
the guard described in § `BuiltinUserSimulator` request and reply contract;
`GenerationResult.guard_rejections` carries the defects of the attempts
discarded before it, and is empty everywhere else.

### `JudgeModelProvider` construction path

[`LiteLLMJudgeModelProvider`](../tolokaforge/core/grading/default_judge_model_provider.py)
— the only shipping `JudgeModelProvider` impl — builds a `JudgeModel` by
constructing `LLMClient(model_config)` directly through this same path;
`LLMClient` structurally satisfies `JudgeModel` (`.generate` and
`.classify_loop_error`) without an adapter. Two call sites build against
it: the runner-inline judge (`CompositeGraderKind.evaluate`, see
[docs/JUDGE_KINDS.md § Protocol contract](JUDGE_KINDS.md#protocol-contract))
resolves it by name through the `tolokaforge.judge_model_providers`
entry-point (`load_judge_model_provider`); the offline
[`tools/judge-kind-ab`](../tools/judge-kind-ab) live-A/B framework (see
[docs/JUDGE_KINDS.md § Live A/B](JUDGE_KINDS.md#live-ab-cross-kind-κ-and-cost-on-real-trials))
constructs `LiteLLMJudgeModelProvider` directly instead, since it only
ever compares registered `JudgeKind`s against this one provider. A
signature or behaviour change to `LLMClient` construction — or to the
`empty_retry_count` / `output_length_retry_count` / `parser_error_retry_count`
capabilities-based retry opt-in this client exposes to `ToolCallingLoop`
(see § *Actionless completions* above) — must account for both
consumers, not just the runner.

### Session header

A model config's `session: {header: <name>}` ([CONFIG.md](CONFIG.md)) makes the
engine add `<name>` with a conversation id to every request that model sends, for
backends that keep one conversation on one replica so its prefix cache stays warm.
It is a property of the model config, not of the gateway: the engine adds the header
to every request's `extra_headers`, gateway on or off. Wire delivery is pinned for litellm's
`openai` and `openrouter` transports by
[`tests/canonical/test_litellm_extra_headers_contract.py`](../tests/canonical/test_litellm_extra_headers_contract.py).

- **Value.** `LLMClient.generate` reads `LLMCallObservation.session_id`. A trial's
  `TrialRunner` sets it on its two observations from the trial attempt's trace id,
  `conversation_session_id(trace_id, role)` = `<trace_id>-agent` / `<trace_id>-user`;
  a blank `trace_id` is refused at construction. That is the trace id live tracing
  uses ([OBSERVABILITY.md](OBSERVABILITY.md)), so a gateway that logs the header can
  join its request log to the trace. It covers the attempt, so an orchestrator retry
  of a trial is a new conversation. A call that carries no conversation id (no
  observation, or `session_id=None`: the summarizer, the rubric judge, warm-up,
  certification) gets one fresh UUID4 for that `generate()` call. Either value is
  fixed before the outer retry starts, so every outer attempt, timeout retry and the
  OpenAI SDK's own re-sends of one call send the same value, and so does a fallback
  hop, which forwards the same observation to the next client.
- **Merge.** The header is added to `extra_headers` after the OpenRouter defaults
  (seeded from the global `litellm.openai_headers`) and the gateway's
  `request_headers()`, so its value wins over theirs; it is never written to
  `litellm.openai_headers`. A config without `session` sends no session header, even
  when its observation carries an id.
- **Reserved names.** `ModelSessionConfig` refuses, case-insensitively, a header
  litellm or the engine sets itself, since the session value would replace it:
  `authorization`, `content-type`, `content-length`, `host`, the provider auth
  headers `x-api-key` and `api-key`, and `anthropic-version` / `anthropic-beta`.
- **Collision refusal.** A session header whose name (case-insensitively) is also an
  `LLM_PROXY_HEADERS` key or the `LLM_PROXY_REQUEST_ID_HEADER` name, for a provider
  the gateway routes, or one of the engine's OpenRouter defaults, for an OpenRouter
  provider, is refused. Every site judges the env-resolved `resolve_proxy_config()`
  before any catalog lookup: `LLMClient` construction (`session_header_conflict`),
  and `session_header_conflicts` for the `run` / `prepare` / `worker` start sweep
  over every model and fallback and for `config validate`. A config whose gateway
  headers the catalog would drop at runtime is therefore still refused. The sweep
  and `config validate` read the gateway environment only when some model config
  declares `session`, so a malformed one is reported (`(environment)` in validate)
  for those configs alone.

### Outer retry controllers

`generate()` builds a fresh `tenacity.Retrying` per call, so a stubbed
`_retry_sleep` and the call's `LLMCallObservation` are both read at call time
(the client instance is shared across concurrent trials).

| Controller | Selected when | `stop` | `wait` |
|---|---|---|---|
| default (`_build_retrying`) | always, unless probe mode is on | `stop_after_attempt(5)` | `wait_exponential(multiplier=2, min=4, max=60)` |
| probe (`_build_probe_retrying`) | `rate_limit_probe` resolves to an enabled config | 429: `seconds_since_start >= per_call_budget_s`; other: 5 **non-429** attempts | 429: `wait_fixed(retry_interval_s)`, combined with `wait_random(+/- jitter_fraction x interval)` unless the fraction is `0`; other: the same exponential |

Both install the same `before_sleep` hook (`_make_before_sleep`), so
`llm_retry_scheduled` events are identical on either path. `retry` is
`_should_retry_exception` on both. It re-attempts every error except three,
which end the call after one outer attempt:

- `LLMApiTimeoutError` — the per-call timeout budget is already spent;
- `openai.AuthenticationError` (which litellm's `AuthenticationError`
  subclasses for every provider) — a 401 does not clear on retry;
- `litellm.UnsupportedParamsError` — litellm refuses the parameter set
  in-process, before any request is sent, so every attempt is refused the same.

`_call_with_key_rotation` re-raises provider errors as `RuntimeError(...) from
e`, so the predicate finds these types anywhere in the `__cause__` chain
(bounded by `_EXCEPTION_CAUSE_DEPTH`), not only on the outer exception.

The probe's split accounting is load-bearing: a 5xx must not inherit the
multi-hour 429 budget, so the non-429 attempt cap counts only non-429
attempts. The non-429 exponential reads the *global* attempt number, so after
a long 429 stretch a later 5xx resumes the curve rather than restarting it —
waits only ever get longer, and the five-attempt cap is unchanged. The jitter
applies only to the 429 wait; it is symmetric, so the mean interval is exactly
`retry_interval_s` and the `1 / retry_interval_s` poll-rate arithmetic the mode
exists for survives in expectation.

429 classification on the probe path is `_is_rate_limit_exception`. It answers
"is this a **transient** 429?" in three tiers, walking the `__cause__` chain
because `_call_with_key_rotation` re-raises provider errors as
`RuntimeError(...) from e`:

1. **Type / status** — `isinstance(exc, openai.RateLimitError)` (which litellm's
   `RateLimitError` subclasses) or `status_code == 429`.
2. **Terminal-condition veto** — `AllApiKeysExhaustedError`. Key rotation is
   triggered by OpenRouter's own per-key **429** ("Key limit exceeded") and the
   final raise chains that typed 429 as its `__cause__`, so tier 1 would classify
   a spent credential set as transient and hand it the multi-hour budget —
   permanently, since `_rotate_key` only ever advances its index. The type stops
   the walk and returns `False`, so the condition takes the ordinary
   five-attempt exponential branch instead. `_should_retry_exception` does
   not treat it as terminal, so a probe-off run gives it the same five
   attempts.
3. **Anchored text** (`binding.rate_limit_patterns` — see § Provider bindings),
   last resort: a 429 must sit in a status position (`Error code: 429`,
   `status_code=429`, `HTTP/1.1 429`), or the message must carry the HTTP reason
   phrase or rate-limit prose in an error construction. An unanchored
   `"429" in str(exc)` matched token counts (`you requested 4429`), request ids
   (`req_8f429ab2`) and JSON bodies. This tier runs **only when no link in the
   chain carried an HTTP status at all** — i.e. for the shape it exists for, a
   wrapper that stringified the provider error instead of chaining it. An
   authoritative non-429 status beats prose, because the outermost message is
   `RuntimeError(f"LLM API call failed: {e}")` and `e`'s message can embed a
   response body that echoes request content: a task conversation about rate
   limiting would otherwise hand a deterministic 400 the multi-hour budget.
   Untyped chains still text-match — under-matching a real 429 is the more
   expensive direction, since the absorption is the whole feature. Every shipped
   provider carries the same anchored default list (`DEFAULT_RATE_LIMIT_PATTERNS`
   in [`providers.py`](../tolokaforge/core/llm/providers.py)); the field is
   per-provider so onboarding a provider whose rate-limit prose differs is a
   `providers.yaml` edit.

The text tier is a catalogue of *engine-wrapper* shapes, not of provider quota
prose. Vertex `RESOURCE_EXHAUSTED`, OpenAI `insufficient_quota`, `TPM limit
reached` and Anthropic `overloaded_error` match nothing there on purpose: they
arrive typed through litellm, so tier 1 catches them.

`core/loop.py`'s `classify_loop_error(exc, patterns)` shares the type tiers
through `is_typed_rate_limit_exception`, because `TerminationReason.RATE_LIMIT`
excludes a trial from every benchmark rate and prose is not evidence strong
enough to spend that (see [`docs/GRADING.md`](GRADING.md:1) § Infrastructure
aborts produce no grade). It uses `matches_rate_limit_text` only as a
diagnostic: a rate-limit-shaped message with no typed exception behind it
terminates as a *counted* reason, not as an abort. The public seam callers use
is `LLMClient.classify_loop_error(exc)` — a bound method that closes over the
compiled `binding.rate_limit_patterns` so the compiled tuple never crosses a
module boundary. `ToolCallingLoop` receives it via
`classify_error=llm_client.classify_loop_error`. The remaining text-matching
classifiers (`core/runner.py`'s user-simulator retry, `core/resume.py`) are
separate and unaffected — `AllApiKeysExhaustedError` subclasses `RuntimeError`.

### Bounded API-error retry

`ToolCallingLoop.run` retries a classified `TerminationReason.API_ERROR` in
place, without incrementing the outer turn counter. `LoopConfig.api_error_retries`
bounds the retry budget (default `1` — one retry, then fail loud);
`LoopConfig.api_error_backoff_s` is the sleep between attempts (default
`1.0` s). Sleep is dispatched through `ToolCallingLoop.retry_sleep`, which
defaults to `time.sleep` and is swapped for a no-op in unit tests.

The retry class at this layer is `API_ERROR` only. `RATE_LIMIT`, `API_TIMEOUT`
and `TRIAL_LOST` stay one-shot terminal because each already owns a dedicated
path — typed 429 handling in the `_build_retrying` / `_build_probe_retrying`
outer controllers above, transport-timeout retry in
`_call_completion_with_timeout_retry`, substrate re-registration in the runner
protocol. Retrying them at the loop level would double-count the exclusion and
confuse the denominator.

The empty-completion retry, the reasoning-stall retry, the output-length
retry and the parser-error retry are four separate classes that live in
`_run_turn`, each under its own budget on `LoopConfig.empty_retry_count`,
`LoopConfig.reasoning_stall_retry_count`,
`LoopConfig.output_length_retry_count` and
`LoopConfig.parser_error_retry_count`. The five retry classes are
orthogonal — each fires on a distinct trigger: the API-error retry
replays a *raised exception*, the empty-completion retry resamples a
*returned actionless result with no reasoning billed*, the
reasoning-stall retry appends a `role=user` feedback turn and resamples a
*returned actionless result that did carry reasoning* (see § *Actionless
completions* above for both, the resample mechanics and the
Gemini-legal-tail invariant), the output-length retry appends a `role=user`
feedback turn and
resamples a *returned content-carrying truncation* under its own budget
before falling through to accept-and-continue (see § *Output-length
retry* above), and the parser-error retry appends a `role=user` feedback
turn naming the failing tools and resamples a *returned response with
un-parseable tool_call arguments* under its own budget before falling
through to accept the `{}`-coerced response (see § *Parser-error retry*
above). Each owns a dedicated `LoopConfig` field so a preset can tune
them independently.

`TerminationReason.CONTEXT_WINDOW_EXCEEDED` is a further wire-shape reason
(parallel to `EMPTY_COMPLETION`), not routed through the API-error retry.
It fires when the provider returns
`litellm.exceptions.ContextWindowExceededError`, and — with the summarize
seam armed — after one loud-fail summarize+retry attempt. See §
*Context-window handoff* above.

The retry budget resets to zero at the start of every outer iteration, so a
successful turn 0 followed by an API-error turn 1 gets a fresh budget. The
`messages` mutation invariant on a failed attempt is what makes replay safe:
`_run_turn` mutates `messages` only after `_generate` succeeds
(`messages.append(self._assistant_message(...))` sits after the `_generate`
call), so a raise before that line leaves `messages` unchanged and the retry
attempts against the same prefix.

Composition with the judge's own retry: `RubricJudge` runs a bounded retry loop
around `submit_report` validation errors inside its `LLMJudge` shell; a bad
provider response inside one rubric turn retries once at the loop level, and the
outer judge loop retries `submit_report` semantics on top. The two retries are
orthogonal — one covers wire-level API-error transience, the other covers
grader-contract validation — so composing them does not double-count the
budget.

### Probe telemetry recording sites

Both sides of throughput are recorded by the two ends of the same pair of hooks
`generate()` already installs, so no new plumbing crosses the client boundary:

| Census | Hook | Recorded |
|---|---|---|
| failure (429s) | `_make_before_sleep` | `retries`, `wait_s`, the 429 window |
| success (goodput) | `_record_probe_success`, called from `_fire_call_finished` | successful calls, summed `duration_s`, prompt + completion tokens |

Both are keyed by the call's `role` and the client's model slug — both already in
scope at those sites, which is the whole reason the recording lives there — and
both are gated the same two ways: the trial must carry a `RateLimitProbeStats`
*and* this client's own probe must be active. The second half is load-bearing: a
default-path client (the rubric judge, a fallback-chain member) must never
contribute to a measurement it is not part of.

The agent and the user simulator are different models in an arena config, so
their counters never merge; and `Metrics.usage` cannot answer the same questions —
`usage.calls` records only served responses (no 429s, no retries). At the trial
level it holds the agent's and any in-trial user-simulator calls, each stamped
with its actor `role`. See [OUTPUT_FORMAT.md](OUTPUT_FORMAT.md:1) § `rate_limit_*` / `probe_*`.

`duration_s` is the *outer* per-attempt wall time (`generate` brackets
`_generate_once`), i.e. how long the client actually held the call in flight —
summed over successes and divided by wall time it is the Little's-law in-flight
concurrency the provider served. Tokens come off the `Usage` that
`_assemble_result` already built for that call, so nothing is re-extracted and
`usage.calls` is never double-counted.

Successes are additionally bucketed into fixed-width windows whose boundary is
`floor(epoch / bucket_width_s) * bucket_width_s` — **absolute time, not run
start** — so windows emitted by simultaneous run legs in separate processes align
and can be summed window by window. See
`RateLimitProbeStats.bucket_start` for the boundary contract and the bucket-cap
drop policy.

Probe mode is a run policy, not a model property: it is configured under
`orchestrator.rate_limit_probe` (see
[CONFIG.md](CONFIG.md:1) § `rate_limit_probe`), never through the preset
registry, so `effective_preset` in the run artifacts stays the model's real
preset. There is no env override — the passed config block is the only
activation channel, so the paths that must never probe (the rubric judge, a
`--fallback-models` chain) cannot be armed by an environment variable, and the
budget assertions cannot be bypassed.

The client is only half the mode. The orchestrator arms this client; the
**conductor** wires the user-simulator probe, the per-task effective-budget
re-check and the per-trial telemetry accumulator. Conductors are a plugin group,
so `build_trial_execution_unit` and `run_trial` both refuse to start an armed
run on a conductor that does not declare `supports_rate_limit_probe` — otherwise
the run would absorb 429s while writing all-default `rate_limit_*` / `probe_*`
metrics, and nothing in the artifacts would show it.

### Per-call output format and sampling evidence

`LLMClient.generate(response_format={"type": "json_object"})` passes an explicit
output format to the transport. `GenerationResult.sent_sampling` records only
the sampling keys actually sent after model policy (an empty dict means none;
`None` means unobserved). Consumers must not infer sent values from the model
config. `models.<role>.capabilities.api_call_timeout_s` accepts a finite positive
number and overrides the call timeout for that model only.
`generate(retry_policy="single_attempt")` makes exactly one request: the outer,
timeout, LiteLLM and key-rotation retries are off for that call, and it refuses to
run while the process-wide `litellm.num_retries` or `litellm.model_fallbacks` is
set, since either would send a second request. The default is `"default"`.
