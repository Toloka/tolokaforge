"""Live integration test for the LLM gateway transport.

Answers one question that unit tests structurally cannot: *does a real gateway
accept what this engine sends it?* Everything in
``tests/unit/llm/test_llm_proxy.py`` stops at the kwargs dict, and the two
failure modes that matter most in production live past that boundary — the
gateway resolving our model name to a route we did not intend, and a gateway
rejecting a request shape litellm produced.

Spend isolation
---------------

This test bills to its **own** credential, ``LLM_PROXY_INT_TEST_API_KEY``, not to
whatever ``LLM_PROXY_API_KEY`` the ambient environment holds. The fixture
installs a SecretManager that overrides that name for the test's duration, so a
CI budget for integration tests stays separate from a deployment's production
gateway budget, and a local ``.env`` cannot accidentally charge the wrong key.

Up to seven calls reach the network, each capped at a few hundred output
tokens: three always, two more for the both-paths ``gpt-5.2`` check, and one
each for the opt-in effort and pinned-upstream probes.

Environment contract
--------------------

``LLM_PROXY_INT_TEST_API_KEY`` (required)
    Gateway credential dedicated to integration testing. Absent → every test
    here skips, which is the state of any checkout without the secret.

``LLM_PROXY_INT_TEST_MODEL`` (required once the key is set)
    Model name **as the gateway routes it**, e.g. a LiteLLM proxy's
    ``openrouter/<vendor>/<model>``. Required rather than defaulted because
    every gateway names its routes differently, and a wrong guess would test
    the gateway's fallback behaviour instead of this transport. Discover the
    available names with ``GET {base_url}/models``.

    Not a credential — in CI this belongs in the workflow's ``env:``, not in a
    secret. Missing it while the key *is* present **fails** rather than skips:
    otherwise a pipeline holding the secret would report green while testing
    nothing.

``LLM_PROXY_INT_TEST_BASE_URL`` (optional)
    Gateway base URL. Falls back to ``LLM_PROXY_BASE_URL``. Must include
    whatever path prefix the gateway serves its OpenAI-compatible route under
    (commonly ``/v1``) — litellm appends ``/chat/completions`` to it.

``LLM_PROXY_INT_TEST_PROVIDER`` (optional, default ``openai``)
    Provider whose litellm transport carries the request. ``openai`` is the
    default because litellm strips exactly one provider prefix, so
    ``provider=openai`` + a gateway route name leaves that name intact on the
    wire. See ``docs/LLM_LAYER.md`` § proxy.

``LLM_PROXY_HEADERS`` / ``LLM_PROXY_REQUEST_ID_HEADER`` (optional)
    Carried over from the ambient environment, so gateways that mandate
    attribution headers are exercised as configured.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from tolokaforge.core.llm.client import LLMClient
from tolokaforge.core.llm.proxy import (
    ENV_API_KEY,
    ENV_BASE_URL,
    ENV_HEADERS,
    ENV_PREFERRED_ROUTE,
    ENV_PROVIDERS,
    ENV_REQUEST_ID_HEADER,
    ENV_TRUST_WILDCARDS,
)
from tolokaforge.core.llm.reasoning import ReasoningConfig
from tolokaforge.core.models import Message, MessageRole, ModelConfig
from tolokaforge.core.run_display_events import _NULL_EVENTS, LLMCallObservation
from tolokaforge.secrets import DictProvider, SecretManager, get_default
from tolokaforge.secrets import manager as secrets_manager
from tolokaforge.secrets.expand import iter_secret_refs

pytestmark = [pytest.mark.integration]

ENV_TEST_API_KEY = "LLM_PROXY_INT_TEST_API_KEY"
ENV_TEST_MODEL = "LLM_PROXY_INT_TEST_MODEL"
ENV_TEST_BASE_URL = "LLM_PROXY_INT_TEST_BASE_URL"
ENV_TEST_PROVIDER = "LLM_PROXY_INT_TEST_PROVIDER"
# Optional pinned-upstream check (skipped when unset): an OpenRouter-namespace
# slug plus the exact OpenRouter provider name expected to serve it. Needs a
# gateway that forwards openrouter/... routes AND an OPENROUTER_API_KEY for the
# retroactive /generation lookup.
# Optional reasoning-effort probe (skipped when unset). The effort to send;
# ``LLM_PROXY_INT_TEST_EFFORT_MODEL`` overrides the route for it alone, so a
# gateway whose default test route has no reasoning tier can still be used
# for the rest of this file.
ENV_TEST_EFFORT = "LLM_PROXY_INT_TEST_EFFORT"
ENV_TEST_EFFORT_MODEL = "LLM_PROXY_INT_TEST_EFFORT_MODEL"
ENV_TEST_PINNED_MODEL = "LLM_PROXY_INT_TEST_PINNED_MODEL"
ENV_TEST_PINNED_PROVIDER = "LLM_PROXY_INT_TEST_PINNED_PROVIDER"
SESSION_HEADER = "x-session-id"

_WEATHER_TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Look up the current weather for a city.",
        "parameters": {
            "type": "object",
            "properties": {
                "city": {"type": "string", "description": "City name"},
                "unit": {"type": "string", "enum": ["c", "f"]},
            },
            "required": ["city", "unit"],
        },
    },
}


def _secret(secrets: SecretManager, name: str) -> str:
    """Read a configuration value through ``SecretManager``.

    Not ``os.environ``: the repo's secrets contract routes credential reads
    through ``SecretManager`` (see ``AGENTS.md``), and it also means a value
    living only in ``.env`` resolves deterministically rather than depending on
    a dependency's import-time ``load_dotenv`` side effect.
    """
    return (secrets.get_secret(name) or "").strip()


def _gateway_base_url(secrets: SecretManager) -> str:
    return _secret(secrets, ENV_TEST_BASE_URL) or _secret(secrets, ENV_BASE_URL)


@pytest.fixture(scope="module")
def ambient_secrets() -> SecretManager:
    """The process SecretManager before any test here swaps it.

    ``gateway_client`` keeps its gateway-only manager installed until module
    teardown, so a test that reads ``get_default()`` after it would see only
    the gateway's names.
    """
    return get_default()


@pytest.fixture(scope="module")
def gateway_key(ambient_secrets: SecretManager) -> str:
    """The dedicated integration-test credential, or skip."""
    api_key = _secret(ambient_secrets, ENV_TEST_API_KEY)
    if not api_key:
        pytest.skip(f"{ENV_TEST_API_KEY} not set — skipping live gateway test.")
    return api_key


@pytest.fixture(scope="module")
def gateway_client(ambient_secrets: SecretManager, gateway_key: str) -> Iterator[LLMClient]:
    """An ``LLMClient`` pointed at the gateway, billed to the test credential.

    Skips unless the dedicated key and a gateway route name are both present, so
    a checkout without the CI secret is quiet rather than failing.
    """
    # Past this point the credential exists, which is an explicit signal that
    # this environment intends to run the test. A missing companion is therefore
    # a misconfiguration, not an opt-out, and must fail rather than skip — a
    # pipeline that holds the secret but lacks the route name would otherwise go
    # green while testing nothing.
    model = _secret(ambient_secrets, ENV_TEST_MODEL)
    if not model:
        pytest.fail(
            f"{ENV_TEST_API_KEY} is set but {ENV_TEST_MODEL} is not. The gateway's own "
            f"route name is required — list candidates with GET {{base_url}}/models. "
            f"Unset {ENV_TEST_API_KEY} to disable this test deliberately."
        )

    base_url = _gateway_base_url(ambient_secrets)
    if not base_url:
        pytest.fail(
            f"{ENV_TEST_API_KEY} is set but neither {ENV_TEST_BASE_URL} nor "
            f"{ENV_BASE_URL} is. Set a gateway base URL, or unset "
            f"{ENV_TEST_API_KEY} to disable this test deliberately."
        )

    provider = _secret(ambient_secrets, ENV_TEST_PROVIDER) or "openai"

    original = secrets_manager._default_manager
    secrets_manager._default_manager = _gateway_secrets(ambient_secrets, base_url, gateway_key)
    try:
        client = LLMClient(_test_model_config(provider, model))
        assert client._proxy is not None, (
            "gateway did not claim this provider; check LLM_PROXY_INT_TEST_PROVIDER "
            "against DEFAULT_ROUTED_PROVIDERS"
        )
        yield client
    finally:
        secrets_manager._default_manager = original


def _gateway_secrets(ambient: SecretManager, base_url: str, gateway_key: str) -> SecretManager:
    """The gateway transport billed to the test credential, even when a production
    ``LLM_PROXY_API_KEY`` is present in .env or the environment."""
    secrets: dict[str, str] = {ENV_BASE_URL: base_url, ENV_API_KEY: gateway_key}
    for passthrough in (
        ENV_HEADERS,
        ENV_REQUEST_ID_HEADER,
        ENV_PROVIDERS,
        ENV_PREFERRED_ROUTE,
        ENV_TRUST_WILDCARDS,
    ):
        value = _secret(ambient, passthrough)
        if not value:
            continue
        if passthrough == ENV_HEADERS:
            # Carry the names the headers reference, not their values. The proxy
            # expands each header value after parsing the JSON, so substituting
            # into the raw string here would let a resolved value containing a
            # double quote reshape the object -- adding or dropping headers --
            # before the proxy ever parsed it.
            for name in iter_secret_refs(value):
                referenced = _secret(ambient, name)
                if referenced:
                    secrets[name] = referenced
        secrets[passthrough] = value
    return SecretManager([DictProvider(secrets)])


def _test_model_config(
    provider: str,
    model: str,
    reasoning: ReasoningConfig | None = None,
    **extra: Any,
) -> ModelConfig:
    return ModelConfig(
        provider=provider,
        name=model,
        temperature=0.0,
        # Enough headroom for a tool call from a model that emits
        # preamble or reasoning text first. At 64 a Cohere model
        # truncated before emitting the call, which surfaces as an empty
        # response and reads like a gateway fault rather than a cap.
        max_tokens=256,
        reasoning=reasoning if reasoning is not None else ReasoningConfig(mode="off"),
        **extra,
    )


def test_request_is_addressed_to_the_gateway(gateway_client: LLMClient, gateway_key: str) -> None:
    """The transport is applied and billed to the test key. No network spend."""
    kwargs = gateway_client._build_kwargs(
        system="Be terse.",
        messages=[Message(role=MessageRole.USER, content="ping")],
        tools=None,
        tool_choice=None,
        temperature=None,
        seed=None,
        reasoning=None,
        top_p=None,
        max_tokens=None,
    )

    assert kwargs["api_base"] == gateway_client._proxy.base_url
    # Spend isolation: the call carries the test credential, not whatever
    # production gateway key the ambient environment holds.
    assert kwargs["api_key"] == gateway_key

    # A route the catalog resolved goes out under the gateway's own route name;
    # otherwise the model string must survive intact — re-prefixing it would
    # silently miss the pricing table (see docs/LLM_LAYER.md § proxy).
    if gateway_client._gateway_route is not None:
        expected_model = str(gateway_client._gateway_route)
    elif gateway_client.config.name.startswith(f"{gateway_client.config.provider}/"):
        expected_model = gateway_client.config.name
    else:
        expected_model = f"{gateway_client.config.provider}/{gateway_client.config.name}"
    assert kwargs["model"] == expected_model, (
        f"model string was rewritten: {kwargs['model']!r} != {expected_model!r}; "
        f"a re-prefix breaks normalize_model_name and degrades cost_source"
    )

    for header in gateway_client._proxy.headers:
        assert header in kwargs["extra_headers"]
    if gateway_client._proxy.request_id_header:
        assert kwargs["extra_headers"][gateway_client._proxy.request_id_header]


def test_gateway_serves_a_completion(gateway_client: LLMClient) -> None:
    """The gateway accepts what litellm sends and returns usable text."""
    result = gateway_client.generate(
        system="Answer with a single word.",
        messages=[Message(role=MessageRole.USER, content="Say OK")],
    )

    assert result.text.strip(), "gateway returned empty text"
    assert result.usage.prompt_tokens > 0, "no prompt tokens reported"
    assert result.usage.completion_tokens > 0, "no completion tokens reported"

    # cost_source is recorded either way. Which value depends on whether the
    # gateway reports cost in the response; a gateway that does not leaves
    # "unknown" unless a pricing.json entry covers the formatted model string.
    sources = [call.cost_source for call in result.usage.calls]
    assert sources, "no per-call usage recorded"


def test_gateway_serves_a_tool_call(gateway_client: LLMClient) -> None:
    """Tool calling round-trips — the arena's actual requirement of a gateway."""
    result = gateway_client.generate(
        system="Use the provided tool to answer. Fill every required field.",
        messages=[Message(role=MessageRole.USER, content="Weather in Budapest, in celsius?")],
        tools=[_WEATHER_TOOL],
    )

    assert result.tool_calls, f"no tool call; model replied {result.text!r}"
    call = result.tool_calls[0]
    assert call.name == "get_weather", f"unexpected tool {call.name!r}"

    arguments = call.arguments
    assert isinstance(arguments, dict), f"arguments not parsed into a dict: {arguments!r}"
    # Both fields are `required` in the schema, so a gateway that mangles the
    # tool payload shows up as a missing key rather than a silent pass.
    assert "city" in arguments
    assert "unit" in arguments


def test_a_session_header_rides_a_live_completion(gateway_client: LLMClient) -> None:
    """A model declaring ``session`` still gets a completion, and its request
    carries the conversation id. The gateway cannot echo the header back, so wire
    delivery is pinned by tests/canonical/test_session_header_per_conversation.py."""
    client = LLMClient(
        _test_model_config(
            gateway_client.config.provider,
            gateway_client.config.name,
            session={"header": SESSION_HEADER},
        )
    )
    observation = LLMCallObservation(
        events=_NULL_EVENTS, trial_id="live:0", role="agent", session_id="live-smoke-agent"
    )
    kwargs = client._build_kwargs(
        system="Be terse.",
        messages=[Message(role=MessageRole.USER, content="ping")],
        tools=None,
        tool_choice=None,
        temperature=None,
        seed=None,
        reasoning=None,
        top_p=None,
        max_tokens=None,
        session_id=client._session_id_for_call(observation),
    )
    assert kwargs["extra_headers"][SESSION_HEADER] == "live-smoke-agent"

    result = client.generate(
        system="Answer with a single word.",
        messages=[Message(role=MessageRole.USER, content="Say OK")],
        observation=observation,
    )
    assert result.text.strip(), "gateway returned empty text"


def test_the_declared_effort_reaches_the_gateway(
    ambient_secrets: SecretManager, gateway_key: str
) -> None:
    """A reasoning effort this engine declares is one a real gateway accepts.

    Unit tests stop at the kwargs dict, so they cannot tell a level the engine
    is willing to emit from one the route will actually serve. That gap is the
    whole question for a newly added tier: ``max`` reads as valid everywhere in
    this repo and is still a 400 if the deployment behind the gateway has never
    heard of it.

    Opt-in: set ``LLM_PROXY_INT_TEST_EFFORT`` (and, when the default test route
    has no reasoning tier, ``LLM_PROXY_INT_TEST_EFFORT_MODEL``).
    """
    effort = _secret(ambient_secrets, ENV_TEST_EFFORT)
    if not effort:
        pytest.skip(f"{ENV_TEST_EFFORT} not set - skipping the reasoning-effort probe.")

    model = _secret(ambient_secrets, ENV_TEST_EFFORT_MODEL) or _secret(
        ambient_secrets, ENV_TEST_MODEL
    )
    if not model:
        pytest.fail(
            f"{ENV_TEST_EFFORT} is set but neither {ENV_TEST_EFFORT_MODEL} nor "
            f"{ENV_TEST_MODEL} names a route to send it to."
        )

    base_url = _gateway_base_url(ambient_secrets)
    if not base_url:
        pytest.fail(f"{ENV_TEST_EFFORT} is set but no gateway base URL is.")

    provider = _secret(ambient_secrets, ENV_TEST_PROVIDER) or "openai"

    original = secrets_manager._default_manager
    secrets_manager._default_manager = _gateway_secrets(ambient_secrets, base_url, gateway_key)
    try:
        client = LLMClient(
            _test_model_config(
                provider,
                model,
                reasoning=ReasoningConfig(mode="adaptive", effort_hint=effort),
            )
        )

        # The engine's side of the contract: the level leaves here as asked.
        # A preset that refuses it raises before this point, which is the
        # engine-side ceiling and a separate, deliberate outcome.
        kwargs = client._build_kwargs(
            system="Be terse.",
            messages=[Message(role=MessageRole.USER, content="ping")],
            tools=None,
            tool_choice=None,
            temperature=None,
            seed=None,
            reasoning=None,
            top_p=None,
            max_tokens=None,
        )
        sent = kwargs.get("reasoning_effort") or kwargs.get("extra_body", {}).get(
            "reasoning", {}
        ).get("effort")
        assert (
            sent == effort
        ), f"engine did not put {effort!r} on the wire for {model!r}; kwargs carried {sent!r}"

        # The gateway's side: it serves the request rather than refusing the level.
        result = client.generate(
            system="Answer with a single word.",
            messages=[Message(role=MessageRole.USER, content="Say OK")],
        )
    finally:
        secrets_manager._default_manager = original

    assert result.text.strip(), f"gateway returned empty text at effort {effort!r}"
    assert result.usage.completion_tokens > 0, "no completion tokens reported"


def test_pinned_provider_reaches_the_upstream(
    ambient_secrets: SecretManager, gateway_key: str
) -> None:
    """A provider-pinned call through the gateway is served by THE pinned upstream.

    This is the check the request shape cannot give: litellm's proxy may or may
    not forward ``extra_body.provider`` to OpenRouter depending on its version,
    and an upstream silently ignoring the field is invisible in the response
    body. OpenRouter's ``/generation`` endpoint reports which provider actually
    served the call, keyed by the generation id the engine already extracts
    (``usage.openrouter_generation_id``).
    """
    import json
    import urllib.request

    pinned_model = _secret(ambient_secrets, ENV_TEST_PINNED_MODEL)
    pinned_provider = _secret(ambient_secrets, ENV_TEST_PINNED_PROVIDER)
    if not pinned_model or not pinned_provider:
        pytest.skip(
            f"{ENV_TEST_PINNED_MODEL} / {ENV_TEST_PINNED_PROVIDER} not set - "
            "skipping the pinned-upstream check."
        )
    openrouter_key = _secret(ambient_secrets, "OPENROUTER_API_KEY")
    if not openrouter_key:
        pytest.fail(
            f"{ENV_TEST_PINNED_MODEL} is set but OPENROUTER_API_KEY is not - the "
            "/generation lookup needs it. Unset the pinned-model envs to disable "
            "this test deliberately."
        )

    base_url = _gateway_base_url(ambient_secrets)
    if not base_url:
        pytest.fail(
            f"{ENV_TEST_PINNED_MODEL} is set but no gateway base URL is; set "
            f"{ENV_TEST_BASE_URL} or {ENV_BASE_URL}."
        )

    original = secrets_manager._default_manager
    secrets_manager._default_manager = _gateway_secrets(ambient_secrets, base_url, gateway_key)
    try:
        client = LLMClient(
            ModelConfig(
                provider="openrouter",
                name=pinned_model,
                temperature=0.0,
                max_tokens=64,
                reasoning=ReasoningConfig(mode="off"),
                openrouter={"provider_order": [pinned_provider], "allow_fallbacks": False},
            )
        )
        assert client._proxy is not None, "gateway did not claim the openrouter provider"
        result = client.generate(
            system="Answer with a single word.",
            messages=[Message(role=MessageRole.USER, content="Say OK")],
        )
    finally:
        secrets_manager._default_manager = original

    generation_ids = [
        call.openrouter_generation_id
        for call in result.usage.calls
        if call.openrouter_generation_id
    ]
    assert generation_ids, (
        "no OpenRouter generation id on the response: either the gateway does not "
        "forward upstream response headers (attribution is then impossible on this "
        "route) or the call never reached OpenRouter"
    )

    request = urllib.request.Request(
        f"https://openrouter.ai/api/v1/generation?id={generation_ids[-1]}",
        headers={"Authorization": f"Bearer {openrouter_key}"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        payload = json.load(response)
    served_by = (payload.get("data") or {}).get("provider_name")
    assert served_by == pinned_provider, (
        f"the pin did not hold through the gateway: pinned {pinned_provider!r}, "
        f"served by {served_by!r} - the proxy dropped extra_body.provider"
    )


def test_a_gpt5_default_config_succeeds_routed_and_direct(
    ambient_secrets: SecretManager, gateway_key: str
) -> None:
    """``openai/gpt-5.2`` on the default config (``temperature`` left at 0.0) succeeds
    through the gateway's resolved route and directly on OpenRouter. That neither
    request carries a sampling parameter is pinned by
    tests/canonical/test_sampling_params_wire_parity.py."""
    openrouter_key = _secret(ambient_secrets, "OPENROUTER_API_KEY")
    if not openrouter_key:
        pytest.skip("OPENROUTER_API_KEY not set - skipping the direct half.")
    base_url = _gateway_base_url(ambient_secrets)
    if not base_url:
        pytest.fail(f"{ENV_TEST_API_KEY} is set but no gateway base URL is.")
    config = ModelConfig(provider="openrouter", name="openai/gpt-5.2", max_tokens=256)
    paths = {
        "routed": _gateway_secrets(ambient_secrets, base_url, gateway_key),
        "direct": SecretManager([DictProvider({"OPENROUTER_API_KEY": openrouter_key})]),
    }

    original = secrets_manager._default_manager
    try:
        for path, secrets in paths.items():
            secrets_manager._default_manager = secrets
            client = LLMClient(config)
            if path == "routed" and client._gateway_route is None:
                pytest.skip("the gateway's catalog serves no route for openai/gpt-5.2")
            assert (client._proxy is None) == (path == "direct")
            result = client.generate(
                system="Answer with a single word.",
                messages=[Message(role=MessageRole.USER, content="Say OK")],
            )
            assert result.text.strip(), f"empty completion on the {path} path"
    finally:
        secrets_manager._default_manager = original
