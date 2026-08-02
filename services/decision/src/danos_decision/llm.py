"""The real council: an OpenAI-wire-format LLM behind the Council port.

Provider-agnostic by construction. Everything from OpenAI to a laptop running
llama.cpp speaks the same /v1/chat/completions shape, so one adapter covers the
list in the vault - and switching vendors is a config change, not a code change.

THREE THINGS THIS REFUSES TO DO, each because the alternative fails silently:

1. GUESS A STANCE. A response that is not the JSON we asked for raises
   CouncilError. It does not become "BUY at 0.5 confidence". A model that
   answered in prose has not given us a view, and inventing a neutral one puts
   a number the model never said in front of the risk mandate.

2. INVENT TOKEN USAGE. The governor reserves an estimate and settles against
   the real number; that settlement is the only thing that can tell us the
   estimator is broken. A provider that does not report `usage` gets treated as
   a failure, because a budget that cannot be reconciled is not a budget. The
   cost of that strictness is one degraded cycle. The cost of the alternative
   is an unbounded bill with a drift meter reading zero.

3. CLAMP A NONSENSE CONFIDENCE. 1.4 is not 1.0. It means the model did not
   answer the question we asked, and silently rounding it into range would let
   a confused response size a real position.

All three degrade the same way: CouncilError -> the loop records the failure ->
that candidate reaches the desk as kronos_only. Loud, counted, and never
mistaken for an abstention.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx
from danos_contracts import Side
from danos_contracts.events import DebateRequest, DebateVerdict

from danos_decision.council import CouncilError

log = logging.getLogger("danos.decision.llm")

TIMEOUT = httpx.Timeout(60.0, connect=10.0)

# Chat-completions base URLs for the OpenAI wire format. `openai_compatible`
# and `ollama` resolve from operator-supplied config instead.
PROVIDER_BASE_URLS: dict[str, str] = {
    "openai": "https://api.openai.com/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "groq": "https://api.groq.com/openai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "together": "https://api.together.xyz/v1",
    "mistral": "https://api.mistral.ai/v1",
    "xai": "https://api.x.ai/v1",
}

# Providers whose wire format is NOT OpenAI's. Named explicitly so an operator
# who selects one gets a clear refusal instead of a puzzling 404.
FOREIGN_WIRE_FORMATS = frozenset({"anthropic", "google"})

SYSTEM_PROMPT = """You are a trading council. You receive a quantitative \
forecast that a statistical model has already produced, and your job is to \
supply the NARRATIVE view: does the market context corroborate it or not?

You are NOT being asked to agree. A council that agrees with the model is \
worth nothing, because the model already said that. Disagreement is the \
valuable output.

Reply with ONLY a JSON object, no prose and no code fences:
{"stance": "buy" | "sell" | "abstain",
 "confidence": <number between 0 and 1>,
 "votes": {"<agent>": "<its stance>"},
 "reasoning": "<one sentence>"}

Use "abstain" when the context genuinely does not support a side. Abstaining \
is a respected answer; a guess dressed as a view is not."""


@dataclass(frozen=True, slots=True)
class LlmConfig:
    """Resolved council configuration. Built from the vault, never from env."""

    provider: str
    api_key: str
    model: str
    base_url: str | None = None

    def __post_init__(self) -> None:
        provider = self.provider.strip().lower()
        if not provider:
            msg = "llm_provider is not set"
            raise ValueError(msg)
        if provider in FOREIGN_WIRE_FORMATS:
            msg = (
                f"{provider} does not speak the OpenAI wire format and needs its own "
                f"adapter. Select an OpenAI-compatible provider, or use "
                f"openai_compatible with llm_base_url."
            )
            raise ValueError(msg)
        if not self.model.strip():
            msg = "llm_model is not set"
            raise ValueError(msg)
        # Ollama is local and needs no key; everything else does.
        if provider != "ollama" and not self.api_key.strip():
            msg = f"llm_api_key is not set for provider {provider!r}"
            raise ValueError(msg)

    def resolve_base_url(self) -> str:
        provider = self.provider.strip().lower()
        if provider in {"openai_compatible", "ollama"}:
            if not self.base_url:
                msg = f"{provider} requires llm_base_url (or ollama_endpoint)"
                raise ValueError(msg)
            base = self.base_url.rstrip("/")
            # OLLAMA'S OPENAI-COMPATIBLE LAYER LIVES AT /v1. Its own API is at
            # /api/chat, and `ollama_endpoint` naturally reads as the server
            # root - which is what an operator types, and what the container
            # advertises. Without this, http://ollama:11434 becomes
            # .../chat/completions and every debate returns 404.
            #
            # Appended HERE rather than documented in the vault help, because a
            # help string only reaches the operators who read it, and the
            # failure is a silent degradation to kronos_only.
            if provider == "ollama" and not base.endswith("/v1"):
                base = f"{base}/v1"
            return base
        url = PROVIDER_BASE_URLS.get(provider)
        if url is None:
            known = ", ".join([*sorted(PROVIDER_BASE_URLS), "ollama", "openai_compatible"])
            msg = f"unknown provider {provider!r}; known: {known}"
            raise ValueError(msg)
        return url


def load_llm_config(get: Callable[[str], str | None]) -> LlmConfig | None:
    """Build the council config from the vault, or return None.

    Takes a GETTER rather than a SecretStore so the decision service does not
    import the config service to read four strings. The wiring supplies a
    getter backed by the sealed store; tests supply a dict lookup.

    None is the resting state, not an error: no provider selected means no
    council, no debates and no tokens. It must stay distinguishable from a
    MISCONFIGURED council, which raises - a half-filled provider block is
    someone's intent that did not land, and silently running kronos-only would
    hide that they thought debates were on.
    """
    provider = (get("llm_provider") or "").strip()
    if not provider:
        log.info("no llm_provider configured; the council is off and no tokens will be spent")
        return None

    base_url = (get("llm_base_url") or "").strip()
    if provider.strip().lower() == "ollama" and not base_url:
        base_url = (get("ollama_endpoint") or "").strip()

    return LlmConfig(
        provider=provider,
        api_key=(get("llm_api_key") or "").strip(),
        model=(get("llm_model") or "").strip(),
        base_url=base_url or None,
    )


class LlmCouncil:
    """Council backed by a real model. One request, one verdict."""

    def __init__(
        self,
        config: LlmConfig,
        *,
        client: httpx.AsyncClient | None = None,
        max_output_tokens: int = 700,
    ) -> None:
        self._config = config
        self._client = client
        self._max_output_tokens = max_output_tokens
        self._chat_url = f"{config.resolve_base_url()}/chat/completions"

    @property
    def model(self) -> str:
        return self._config.model

    async def deliberate(self, request: DebateRequest) -> DebateVerdict:
        payload = {
            "model": self._config.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": _user_prompt(request)},
            ],
            "max_tokens": self._max_output_tokens,
            # Deterministic-ish: a council that returns a different side on a
            # retry is not an epistemology, it is a coin flip with a bill.
            "temperature": 0.2,
        }
        body = await self._post(payload)
        content, tokens_in, tokens_out = _extract(body)
        verdict = _parse_verdict(content)

        return DebateVerdict(
            symbol=request.symbol,
            stance=verdict.stance,
            confidence=verdict.confidence,
            agent_votes=verdict.votes,
            # Carried onto the verdict so the consensus stage does not have to
            # re-read the request. Without an independent basis a contrary
            # stance is not a divergence, and consensus.classify enforces that.
            had_independent_basis=request.has_independent_basis,
            transcript_ref=verdict.reasoning[:500],
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            # The governor prices tokens itself from configured rates; a number
            # invented here would compete with the ledger's own arithmetic.
            cost_usd_actual=Decimal(0),
            model=self._config.model,
        )

    async def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        headers = {"Content-Type": "application/json"}
        if self._config.api_key.strip():
            headers["Authorization"] = f"Bearer {self._config.api_key}"

        try:
            if self._client is not None:
                resp = await self._client.post(self._chat_url, json=payload, headers=headers)
            else:
                async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                    resp = await client.post(self._chat_url, json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            msg = f"council timed out after {TIMEOUT.read}s"
            raise CouncilError(msg) from exc
        except httpx.HTTPError as exc:
            msg = f"council transport error: {type(exc).__name__}"
            raise CouncilError(msg) from exc

        if resp.status_code != httpx.codes.OK:
            # The body can echo the request, which can contain the key on some
            # gateways. Status and provider only.
            msg = f"council returned HTTP {resp.status_code} from {self._config.provider}"
            raise CouncilError(msg)

        try:
            body: dict[str, Any] = resp.json()
        except ValueError as exc:
            msg = "council response was not JSON"
            raise CouncilError(msg) from exc
        return body


@dataclass(frozen=True, slots=True)
class _Verdict:
    stance: Side | None
    confidence: float
    votes: dict[str, str]
    reasoning: str


MAX_HEADLINES_IN_PROMPT = 8
MAX_SUMMARY_CHARS = 280


def _context_block(request: DebateRequest) -> str:
    """The news and macro the council reasons from - or an explicit admission
    that there is none.

    THE ABSENT CASE IS SPELLED OUT, not left blank. This prompt used to ask
    "does the current market context corroborate this?" while supplying no
    context at all, so the model answered from the forecast summary and its
    own priors and returned a confident stance. Saying "you have been given no
    context" is what makes abstention the obvious answer instead of invention.
    """
    context = request.context
    if context is None or context.is_empty:
        return (
            "MARKET CONTEXT: NONE AVAILABLE. You have been given no news, no "
            "macro readings and no fundamentals for this symbol - only the "
            "model's own output above. You cannot corroborate or contradict it "
            "from information you do not have. Abstain unless the forecast is "
            "internally implausible on its face.\n\n"
        )

    lines = [f"MARKET CONTEXT (fetched {context.fetched_at.isoformat()}):"]
    for item in context.headlines[:MAX_HEADLINES_IN_PROMPT]:
        summary = (item.summary or "")[:MAX_SUMMARY_CHARS]
        lines.append(
            f"- [{item.published_at.isoformat()}] {item.title} ({item.source})"
            + (f" - {summary}" if summary else "")
        )
    for key, value in context.macro.items():
        lines.append(f"- MACRO {key}: {value}")
    return "\n".join(lines) + "\n\n"


def _user_prompt(request: DebateRequest) -> str:
    return (
        f"Quantitative forecast:\n{request.forecast_summary}\n\n"
        f"{_context_block(request)}"
        f"Symbol: {request.symbol}\n"
        f"Does the context above corroborate this forecast, contradict it, or "
        f"is it genuinely unclear? Reply with the JSON object only."
    )


def _extract(body: dict[str, Any]) -> tuple[str, int, int]:
    """Pull the content and the REAL token counts out of the response."""
    try:
        content = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        msg = "council response had no message content"
        raise CouncilError(msg) from exc

    if not isinstance(content, str) or not content.strip():
        msg = "council returned empty content"
        raise CouncilError(msg)

    usage = body.get("usage")
    if not isinstance(usage, dict):
        # See the module docstring: a budget that cannot be reconciled against
        # actuals is not a budget. Degrading one cycle beats blinding the
        # circuit breaker that stops an overnight retry loop.
        msg = "council reported no token usage; the budget cannot be reconciled"
        raise CouncilError(msg)

    tokens_in = usage.get("prompt_tokens")
    tokens_out = usage.get("completion_tokens")
    if not isinstance(tokens_in, int) or not isinstance(tokens_out, int):
        msg = "council reported malformed token usage"
        raise CouncilError(msg)
    if tokens_in < 0 or tokens_out < 0:
        msg = "council reported negative token usage"
        raise CouncilError(msg)

    return content, tokens_in, tokens_out


def _parse_verdict(content: str) -> _Verdict:
    """Strict. A response we cannot read is a failure, never a neutral stance."""
    text = content.strip()
    # Models add fences despite being told not to; that alone is not a failure.
    if text.startswith("```"):
        text = text.split("```")[1] if "```" in text[3:] else text[3:]
        if text.startswith("json"):
            text = text[4:]
        text = text.strip()

    try:
        raw = json.loads(text)
    except ValueError as exc:
        msg = "council did not return JSON"
        raise CouncilError(msg) from exc

    if not isinstance(raw, dict):
        msg = "council returned JSON that was not an object"
        raise CouncilError(msg)

    stance_raw = str(raw.get("stance", "")).strip().lower()
    match stance_raw:
        case "buy" | "long":
            stance: Side | None = Side.BUY
        case "sell" | "short":
            stance = Side.SELL
        case "abstain" | "neutral" | "unclear":
            stance = None
        case _:
            msg = f"council returned an unreadable stance {stance_raw!r}"
            raise CouncilError(msg)

    confidence_raw = raw.get("confidence")
    if not isinstance(confidence_raw, int | float) or isinstance(confidence_raw, bool):
        msg = "council returned a non-numeric confidence"
        raise CouncilError(msg)
    confidence = float(confidence_raw)
    if not 0.0 <= confidence <= 1.0:
        # NOT clamped. Out of range means the model answered a different
        # question, and rounding it into range would let that size a position.
        msg = f"council returned confidence {confidence} outside [0, 1]"
        raise CouncilError(msg)

    votes_raw = raw.get("votes")
    votes = {str(k): str(v) for k, v in votes_raw.items()} if isinstance(votes_raw, dict) else {}
    reasoning = str(raw.get("reasoning", "")).strip()

    return _Verdict(stance=stance, confidence=confidence, votes=votes, reasoning=reasoning)
