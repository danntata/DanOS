"""The LLM council adapter, driven through httpx's MockTransport.

No network, no keys, no cost. Every test here drives a specific way a provider
can misbehave, because the failure modes are the point: this adapter's job is
to turn a confused or broken response into a LOUD failure rather than a quiet
neutral opinion that sizes a real position.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from danos_contracts import ConsensusOutcome, Side
from danos_contracts.events import DebateRequest, MarketContext, NewsItem
from danos_decision import (
    Council,
    CouncilError,
    FakeCouncil,
    RankingPolicy,
    run_cycle,
)
from danos_decision.llm import LlmConfig, LlmCouncil, load_llm_config
from decision_builders import make_forecast, make_governor

REQUEST = DebateRequest(
    symbol="XAUUSD",
    edge_score=1.2,
    budget_granted_usd=Decimal("0.054"),
    estimated_tokens=10_000,
    snapshot_id="snap-1",
    forecast_summary="XAUUSD bias=UP p_up=0.800 dispersion=0.0200",
)

GOOD_BODY: dict[str, Any] = {
    "choices": [
        {
            "message": {
                "content": json.dumps(
                    {
                        "stance": "buy",
                        "confidence": 0.75,
                        "votes": {"macro": "buy", "technical": "buy"},
                        "reasoning": "Dollar weakness corroborates the move.",
                    }
                )
            }
        }
    ],
    "usage": {"prompt_tokens": 8123, "completion_tokens": 214},
}


def config(**over: Any) -> LlmConfig:
    base: dict[str, Any] = {
        "provider": "deepseek",
        "api_key": "test-key-not-real",
        "model": "deepseek-chat",
    }
    base.update(over)
    return LlmConfig(**base)


def council_returning(body: Any, *, status: int = 200) -> LlmCouncil:
    def handler(_request: httpx.Request) -> httpx.Response:
        if isinstance(body, str):
            return httpx.Response(status, text=body)
        return httpx.Response(status, json=body)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return LlmCouncil(config(), client=client)


def vault(**entries: str) -> Callable[[str], str | None]:
    """A stand-in for the sealed store: name in, value or None out."""

    def get(name: str) -> str | None:
        return entries.get(name)

    return get


def body_with_content(content: str) -> dict[str, Any]:
    return {
        "choices": [{"message": {"content": content}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20},
    }


class TestConfigResolution:
    def test_known_providers_resolve_their_own_url(self) -> None:
        assert config(provider="groq").resolve_base_url().endswith("/openai/v1")
        assert "deepseek.com" in config().resolve_base_url()

    def test_a_foreign_wire_format_is_refused_clearly(self) -> None:
        """anthropic and google do not speak this shape. Selecting one must
        produce an explanation, not a puzzling 404 at debate time."""
        with pytest.raises(ValueError, match="own adapter"):
            config(provider="anthropic")
        with pytest.raises(ValueError, match="own adapter"):
            config(provider="google")

    def test_ollama_needs_no_key_but_needs_a_url(self) -> None:
        cfg = LlmConfig(provider="ollama", api_key="", model="llama3", base_url="http://x:11434/v1")
        assert cfg.resolve_base_url() == "http://x:11434/v1"

    def test_the_server_ROOT_is_promoted_to_the_openai_compatible_path(self) -> None:
        """`ollama_endpoint` reads as the server root - which is what the
        container advertises and what an operator types. Ollama's own API is
        at /api/chat and its OpenAI-compatible layer is at /v1, so without
        this http://ollama:11434 became .../chat/completions and every debate
        returned 404. The desk degraded to kronos_only exactly as designed,
        which is a correct response to a misconfiguration nobody had made."""
        cfg = LlmConfig(provider="ollama", api_key="", model="qwen2.5:3b",
                        base_url="http://ollama:11434")
        assert cfg.resolve_base_url() == "http://ollama:11434/v1"

    def test_it_does_not_double_up_when_v1_is_already_there(self) -> None:
        cfg = LlmConfig(provider="ollama", api_key="", model="x",
                        base_url="http://ollama:11434/v1/")
        assert cfg.resolve_base_url() == "http://ollama:11434/v1"

    def test_openai_compatible_is_left_ALONE(self) -> None:
        """Only ollama gets this. A custom OpenAI-compatible endpoint may
        legitimately live anywhere, and appending /v1 to someone's proxy URL
        would break a working configuration to fix a different product's."""
        cfg = LlmConfig(provider="openai_compatible", api_key="k", model="x",
                        base_url="https://proxy.internal/llm")
        assert cfg.resolve_base_url() == "https://proxy.internal/llm"

        with pytest.raises(ValueError, match="requires llm_base_url"):
            LlmConfig(provider="ollama", api_key="", model="llama3").resolve_base_url()

    def test_a_hosted_provider_without_a_key_is_refused(self) -> None:
        with pytest.raises(ValueError, match="llm_api_key"):
            config(api_key="")

    def test_an_unknown_provider_lists_the_known_ones(self) -> None:
        with pytest.raises(ValueError, match="known:"):
            config(provider="notaprovider").resolve_base_url()

    def test_missing_model_is_refused(self) -> None:
        with pytest.raises(ValueError, match="llm_model"):
            config(model="  ")


class TestLoadingFromTheVault:
    """`off` and `misconfigured` must not look the same.

    No provider selected is the system's resting state. A half-filled provider
    block is somebody's intent that did not land, and quietly running
    kronos-only would hide that they believed debates were switched on.
    """

    def test_no_provider_means_the_council_is_simply_off(self) -> None:
        assert load_llm_config(vault()) is None
        assert load_llm_config(vault(llm_provider="   ")) is None

    def test_a_provider_with_no_key_raises_rather_than_running_silently(self) -> None:
        with pytest.raises(ValueError, match="llm_api_key"):
            load_llm_config(vault(llm_provider="deepseek", llm_model="deepseek-chat"))

    def test_a_provider_with_no_model_raises(self) -> None:
        with pytest.raises(ValueError, match="llm_model"):
            load_llm_config(vault(llm_provider="deepseek", llm_api_key="k"))

    def test_a_complete_block_builds(self) -> None:
        cfg = load_llm_config(
            vault(llm_provider="openrouter", llm_api_key="k", llm_model="some/model")
        )
        assert cfg is not None
        assert "openrouter.ai" in cfg.resolve_base_url()

    def test_ollama_falls_back_to_its_own_endpoint_key(self) -> None:
        """Operators set `ollama_endpoint` on the vault page, not
        `llm_base_url`. Requiring the latter would look broken to them."""
        cfg = load_llm_config(
            vault(
                llm_provider="ollama",
                llm_model="llama3",
                ollama_endpoint="http://localhost:11434/v1",
            )
        )
        assert cfg is not None
        assert cfg.resolve_base_url() == "http://localhost:11434/v1"


class TestHappyPath:
    async def test_a_well_formed_verdict_is_returned(self) -> None:
        verdict = await council_returning(GOOD_BODY).deliberate(REQUEST)
        assert verdict.stance is Side.BUY
        assert verdict.confidence == 0.75
        assert verdict.agent_votes == {"macro": "buy", "technical": "buy"}
        assert verdict.symbol == "XAUUSD"

    async def test_real_token_usage_is_reported_not_estimated(self) -> None:
        """The governor settles against these numbers; they are the only thing
        that can reveal a broken estimator."""
        verdict = await council_returning(GOOD_BODY).deliberate(REQUEST)
        assert verdict.tokens_in == 8123
        assert verdict.tokens_out == 214

    async def test_abstention_is_a_valid_answer(self) -> None:
        body = body_with_content(json.dumps({"stance": "abstain", "confidence": 0.4}))
        verdict = await council_returning(body).deliberate(REQUEST)
        assert verdict.stance is None

    async def test_code_fences_are_tolerated(self) -> None:
        """Models add fences despite instructions. That alone is not a failure."""
        fenced = '```json\n{"stance": "sell", "confidence": 0.6}\n```'
        verdict = await council_returning(body_with_content(fenced)).deliberate(REQUEST)
        assert verdict.stance is Side.SELL

    async def test_long_and_short_are_read_as_sides(self) -> None:
        for word, side in (("long", Side.BUY), ("short", Side.SELL)):
            body = body_with_content(json.dumps({"stance": word, "confidence": 0.7}))
            verdict = await council_returning(body).deliberate(REQUEST)
            assert verdict.stance is side


class TestItRefusesToInventAView:
    """Each of these could plausibly be 'handled' by returning a neutral
    verdict. Each would put a number the model never said in front of the
    risk mandate."""

    async def test_prose_instead_of_json_fails(self) -> None:
        body = body_with_content("I think gold looks bullish here, honestly.")
        with pytest.raises(CouncilError, match="did not return JSON"):
            await council_returning(body).deliberate(REQUEST)

    async def test_an_unreadable_stance_fails(self) -> None:
        body = body_with_content(json.dumps({"stance": "maybe?", "confidence": 0.7}))
        with pytest.raises(CouncilError, match="unreadable stance"):
            await council_returning(body).deliberate(REQUEST)

    async def test_confidence_out_of_range_is_not_clamped(self) -> None:
        """1.4 is not 1.0. It means the model answered a different question."""
        body = body_with_content(json.dumps({"stance": "buy", "confidence": 1.4}))
        with pytest.raises(CouncilError, match="outside"):
            await council_returning(body).deliberate(REQUEST)

    async def test_non_numeric_confidence_fails(self) -> None:
        body = body_with_content(json.dumps({"stance": "buy", "confidence": "high"}))
        with pytest.raises(CouncilError, match="non-numeric"):
            await council_returning(body).deliberate(REQUEST)

    async def test_a_json_array_is_not_a_verdict(self) -> None:
        body = body_with_content(json.dumps([{"stance": "buy"}]))
        with pytest.raises(CouncilError, match="not an object"):
            await council_returning(body).deliberate(REQUEST)

    async def test_empty_content_fails(self) -> None:
        with pytest.raises(CouncilError, match="empty content"):
            await council_returning(body_with_content("   ")).deliberate(REQUEST)


class TestItRefusesToInventUsage:
    async def test_missing_usage_is_a_failure(self) -> None:
        """A budget that cannot be reconciled against actuals is not a budget.
        One degraded cycle beats blinding the circuit breaker."""
        body = {"choices": [{"message": {"content": '{"stance":"buy","confidence":0.7}'}}]}
        with pytest.raises(CouncilError, match="no token usage"):
            await council_returning(body).deliberate(REQUEST)

    async def test_malformed_usage_is_a_failure(self) -> None:
        body = {
            "choices": [{"message": {"content": '{"stance":"buy","confidence":0.7}'}}],
            "usage": {"prompt_tokens": "lots", "completion_tokens": 20},
        }
        with pytest.raises(CouncilError, match="malformed token usage"):
            await council_returning(body).deliberate(REQUEST)

    async def test_negative_usage_is_a_failure(self) -> None:
        body = {
            "choices": [{"message": {"content": '{"stance":"buy","confidence":0.7}'}}],
            "usage": {"prompt_tokens": -5, "completion_tokens": 20},
        }
        with pytest.raises(CouncilError, match="negative token usage"):
            await council_returning(body).deliberate(REQUEST)


class TestTransportFailures:
    async def test_an_http_error_is_a_council_error(self) -> None:
        with pytest.raises(CouncilError, match="HTTP 429"):
            await council_returning(GOOD_BODY, status=429).deliberate(REQUEST)

    async def test_the_error_does_not_echo_the_request_body(self) -> None:
        """Some gateways echo the request - including the Authorization header -
        back in the error body. Status and provider only."""
        leaky = {"error": "bad key: test-key-not-real"}
        with pytest.raises(CouncilError) as exc:
            await council_returning(leaky, status=401).deliberate(REQUEST)
        assert "test-key-not-real" not in str(exc.value)

    async def test_a_timeout_is_a_council_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("too slow", request=request)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with pytest.raises(CouncilError, match="timed out"):
            await LlmCouncil(config(), client=client).deliberate(REQUEST)

    async def test_a_non_json_response_is_a_council_error(self) -> None:
        with pytest.raises(CouncilError, match="not JSON"):
            await council_returning("<html>502 Bad Gateway</html>").deliberate(REQUEST)

    async def test_a_missing_choices_array_is_a_council_error(self) -> None:
        with pytest.raises(CouncilError, match="no message content"):
            await council_returning({"usage": {}}).deliberate(REQUEST)


class TestItComposesWithTheLoop:
    """The adapter is only useful if it satisfies the port. Structural typing
    means nothing checks that until something actually substitutes it."""

    def test_it_satisfies_the_council_protocol(self) -> None:
        assert isinstance(council_returning(GOOD_BODY), Council)
        assert isinstance(FakeCouncil(), Council)

    async def test_a_real_adapter_drives_a_full_cycle(self) -> None:
        g = make_governor()
        result = await run_cycle(
            [make_forecast()],
            policy=RankingPolicy(min_edge_score=0.10, max_debates_per_cycle=5),
            governor=g,
            council=council_returning(GOOD_BODY),
            max_dispersion=0.10,
        )
        assert result.debates_run == 1
        assert result.scores[0].outcome is ConsensusOutcome.AGREEMENT
        # Settled against the provider's reported usage, not the estimate.
        assert g.ledger.actuals[-1] > 0

    async def test_a_provider_failure_degrades_the_cycle_rather_than_raising(self) -> None:
        """CouncilError must not escape run_cycle. A 429 from one vendor is a
        degraded cycle, not a crashed service."""
        result = await run_cycle(
            [make_forecast()],
            policy=RankingPolicy(min_edge_score=0.10, max_debates_per_cycle=5),
            governor=make_governor(),
            council=council_returning(GOOD_BODY, status=429),
            max_dispersion=0.10,
        )
        assert result.council_failures == 1
        assert result.scores[0].outcome is ConsensusOutcome.KRONOS_ONLY


class TestTheKeyIsNotLeaked:
    async def test_the_key_is_sent_as_a_bearer_header_only(self) -> None:
        seen: dict[str, Any] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["auth"] = request.headers.get("authorization")
            seen["url"] = str(request.url)
            seen["body"] = request.content.decode()
            return httpx.Response(200, json=GOOD_BODY)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        await LlmCouncil(config(), client=client).deliberate(REQUEST)

        assert seen["auth"] == "Bearer test-key-not-real"
        assert "test-key-not-real" not in seen["url"], "never in a URL"
        assert "test-key-not-real" not in seen["body"], "never in the body"


class TestTheVerdictReportsWhatItKnew:
    """`had_independent_basis` decides whether a contrary stance becomes a
    VETO or merely sizes down. Hardcoding it to True survived every test that
    built a DebateVerdict directly - the council's own wiring was uncovered.
    """

    async def test_no_context_produces_a_verdict_that_says_so(self) -> None:
        verdict = await council_returning(GOOD_BODY).deliberate(REQUEST)
        assert verdict.had_independent_basis is False

    async def test_real_context_produces_a_verdict_that_says_so(self) -> None:
        with_news = REQUEST.model_copy(
            update={
                "context": MarketContext(
                    symbol="XAUUSD",
                    fetched_at=datetime.now(UTC),
                    headlines=[
                        NewsItem(
                            published_at=datetime.now(UTC),
                            title="Dollar firms after hawkish minutes",
                            source="wire",
                        )
                    ],
                    source="test",
                )
            }
        )
        verdict = await council_returning(GOOD_BODY).deliberate(with_news)
        assert verdict.had_independent_basis is True

    async def test_an_empty_context_object_does_not_claim_a_basis(self) -> None:
        """A news outage returns an empty MarketContext rather than raising, so
        the desk keeps trading on bars. The object existing is not information."""
        empty = REQUEST.model_copy(
            update={
                "context": MarketContext(
                    symbol="XAUUSD", fetched_at=datetime.now(UTC), source="test"
                )
            }
        )
        verdict = await council_returning(GOOD_BODY).deliberate(empty)
        assert verdict.had_independent_basis is False
