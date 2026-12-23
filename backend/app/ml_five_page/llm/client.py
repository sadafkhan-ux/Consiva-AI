"""Provider-agnostic LLM client layer for the Consent Agent.

    BaseLLMClient (shared: retry loop, deadline budget, schema validation,
                   retry-on-invalid-output feedback, structured-output contract)
        |-- NvidiaLLMClient    (chat + embeddings -- embeddings are NVIDIA-only, see below)
        |-- GroqLLMClient      (chat only)
        |-- SelfHostedLLMClient (chat only -- the self-hosted "gemma-server" llama.cpp box)
        `-- ClaudeLLMClient    (chat only -- Anthropic's Messages API)

NvidiaLLMClient/GroqLLMClient/SelfHostedLLMClient wrap the SAME generic
`openai.AsyncOpenAI` transport pointed at a different OpenAI-compatible base_url
(verified against current docs: NVIDIA NIM -> https://integrate.api.nvidia.com/v1,
Groq -> https://api.groq.com/openai/v1) -- no provider-specific SDK, no
provider-specific business logic anywhere outside this file. ClaudeLLMClient is the
one exception: Anthropic's Messages API is not OpenAI-compatible, so it talks to the
official `anthropic` SDK directly instead (see its own docstring below) while still
honoring the shared `generate_structured()` contract every caller uses.
`get_reasoning_llm_client()` is the ONE place that reads `settings.llm_provider` and
picks a concrete fallback class; every caller (agents/consent_agent/nodes/llm_reasoning.py)
only ever calls the shared `generate_structured()` contract.

Primary-provider selection (generate_structured_with_fallback): ANTHROPIC_API_KEY, if
set, makes ClaudeLLMClient the primary reasoning provider, in place of the self-hosted
"gemma-server" box (LLM_PRIMARY_BASE_URL/LLM_PRIMARY_MODEL). If ANTHROPIC_API_KEY is
unset, behavior is exactly as before: LLM_PRIMARY_* is tried first if configured, else
settings.llm_provider's client runs directly.

Embeddings stay NVIDIA-only regardless of `LLM_PROVIDER`: confirmed live against
Groq's real /v1/models endpoint that its catalog is chat/audio-only (no embedding
model at all) -- RAG retrieval/ingestion (app/rag/retriever.py, app/rag/ingest.py)
already instantiate NvidiaLLMClient directly and are deliberately left untouched, per
"keep the current RAG implementation unchanged."
"""

import asyncio
import functools
import json
import logging
import re
import time
import uuid
from typing import Literal, TypeVar

import httpx
import openai
from anthropic import AsyncAnthropic
from anthropic import AuthenticationError as AnthropicAuthenticationError
from anthropic import BadRequestError as AnthropicBadRequestError
from anthropic import ConflictError as AnthropicConflictError
from anthropic import NotFoundError as AnthropicNotFoundError
from anthropic import PermissionDeniedError as AnthropicPermissionDeniedError
from anthropic import UnprocessableEntityError as AnthropicUnprocessableEntityError
from openai import (
    AsyncOpenAI,
    AuthenticationError,
    BadRequestError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    UnprocessableEntityError,
)
from pydantic import BaseModel, ValidationError
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry_if_not_exception_type,
    stop_after_attempt,
    stop_after_delay,
    wait_exponential,
)

from app.config import Settings, get_settings
from app.core.exceptions import LLMOutputValidationError
from app.ml_five_page.llm import usage_tracking
from app.ml_five_page.llm.prompts import RETRY_SUFFIX

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

# A bad API key / malformed request / unknown model is a permanent failure that will
# never succeed on retry -- retrying it 3x with exponential backoff just adds up to
# ~15s of pure waste before the real error finally surfaces. Only these are excluded;
# everything else (connection errors, timeouts, rate limits, 5xx) still retries.
# These are all generic `openai` SDK exception types -- provider-agnostic already,
# since both NVIDIA and Groq are driven through the same SDK.
_NON_RETRYABLE_ERRORS = (
    AuthenticationError,
    BadRequestError,
    NotFoundError,
    PermissionDeniedError,
    UnprocessableEntityError,
    ConflictError,
)

# Same reasoning as _NON_RETRYABLE_ERRORS above, but for the `anthropic` SDK's own
# exception classes -- ClaudeLLMClient talks to the Messages API directly rather than
# through the shared openai.AsyncOpenAI transport, so it needs its own non-retryable set.
_ANTHROPIC_NON_RETRYABLE_ERRORS = (
    AnthropicAuthenticationError,
    AnthropicBadRequestError,
    AnthropicNotFoundError,
    AnthropicPermissionDeniedError,
    AnthropicUnprocessableEntityError,
    AnthropicConflictError,
)

# Bounds on what a schema-repair attempt carries forward. A pydantic ValidationError
# over a large schema can itself run to thousands of characters, and the failed
# response is unbounded by definition when the failure IS that it ran too long -- so
# both are excerpted. ~1,200 chars is roughly 300 tokens: enough of the previous
# attempt to show its shape, small enough that three repairs cannot meaningfully move
# the prompt against a 4k context.
_REPAIR_EXCERPT_CHARS = 1_200
_REPAIR_ERROR_CHARS = 600


def _record_chat_retry(provider: str, retry_meta: dict | None, retry_state: RetryCallState) -> None:
    """tenacity before_sleep hook -- records each retried attempt of _chat's OWN
    network-level retry (distinct from generate_structured's schema-validation retry
    loop) into the caller's retry_meta dict, if one was passed. Exists because a slow
    `llm_analysis` stage duration was otherwise indistinguishable between "one
    genuinely slow response" and "several retried attempts stacked inside one
    stage" -- a real gap surfaced during a latency audit, not decorative telemetry.

    Bound via functools.partial (provider/retry_meta as explicit closure args) rather
    than read off retry_state.args/kwargs, because _chat now builds its AsyncRetrying
    instance manually (see _chat's docstring for why) instead of using the `@retry`
    decorator -- manual retrying never populates retry_state.args/kwargs from the
    enclosing call, so those would silently read as None here otherwise."""
    exc = retry_state.outcome.exception() if retry_state.outcome else None
    logger.warning("%s chat request failed, retrying (attempt %d): %s", provider, retry_state.attempt_number, exc)
    if retry_meta is not None:
        retry_meta.setdefault("chat_retries", []).append({
            "attempt": retry_state.attempt_number,
            "error": f"{type(exc).__name__}: {exc}" if exc else None,
            "seconds_since_start": round(retry_state.seconds_since_start, 2),
        })


def _strict_json_schema(schema: dict) -> dict:
    """Add `additionalProperties: false` to every object in a JSON schema.

    Required by the OpenAI strict structured-outputs spec, which Groq enforces and
    llama.cpp does not. Sending the schema as pydantic emits it got:

        400 invalid JSON schema for response_format 'ConsentAnalysisResponse':
        /$defs/ConsentFindingLLM: `additionalProperties:false` must be set on every object

    Applied here rather than as `extra="forbid"` on the models, because this changes
    only what goes on the wire. Setting it on the pydantic models would also make them
    REJECT a response carrying an unexpected field, turning something currently
    harmless into a failed validation and an extra repair round trip.

    Recursive over $defs, properties, items and the composition keywords, so nested
    finding objects are covered too -- the error above is about a $def, not the root.
    """
    if not isinstance(schema, dict):
        return schema
    out = {k: v for k, v in schema.items()}
    if out.get("type") == "object" or "properties" in out:
        out.setdefault("additionalProperties", False)
        # Strict mode also demands every property be listed in `required`; pydantic
        # omits fields that have defaults, which Groq rejected for RegWatch's
        # `_Interpretation` ("`required` ... must include every key in properties").
        # Wire-only, like the line above: the model still validates with defaults.
        if isinstance(out.get("properties"), dict):
            out["required"] = list(out["properties"])
    for key in ("properties", "$defs", "definitions", "patternProperties"):
        if isinstance(out.get(key), dict):
            out[key] = {k: _strict_json_schema(v) for k, v in out[key].items()}
    if isinstance(out.get("items"), dict):
        out["items"] = _strict_json_schema(out["items"])
    for key in ("anyOf", "oneOf", "allOf", "prefixItems"):
        if isinstance(out.get(key), list):
            out[key] = [_strict_json_schema(v) for v in out[key]]
    return out


async def hedged(make, *, hedge_after: float, extra: int, deadline: float, base_url: str = "http://hedged.invalid"):
    """The first successful result of `make()`, sending a further identical request alongside it every `hedge_after` seconds that nothing has
    answered, up to `extra` more, and giving up after `deadline` seconds in all. The slower requests are cancelled once one answers.

    For an endpoint that either answers fast or not at all: waiting for a hung request wastes the whole timeout, and retrying only after it
    expires multiplies that. A request that fails outright (a refusal, a 400) is raised at once for the caller to handle; only a failure
    that could be transient (a timeout, a dropped connection, a 5xx) lets the others carry on."""
    loop = asyncio.get_running_loop()
    end = loop.time() + deadline
    pending: set[asyncio.Task] = {asyncio.ensure_future(make())}
    launched = 1
    last: BaseException | None = None
    try:
        while pending:
            remaining = end - loop.time()
            if remaining <= 0:
                break
            can_hedge = launched <= extra
            done, pending = await asyncio.wait(
                pending, timeout=min(hedge_after, remaining) if can_hedge else remaining, return_when=asyncio.FIRST_COMPLETED,
            )
            for task in done:
                exc = task.exception()
                if exc is None:
                    return task.result()
                if isinstance(exc, (openai.BadRequestError, openai.AuthenticationError, openai.PermissionDeniedError, openai.NotFoundError)):
                    raise exc
                last = exc
            if can_hedge and loop.time() < end:
                pending.add(asyncio.ensure_future(make()))
                launched += 1
    finally:
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    raise last or openai.APITimeoutError(request=httpx.Request("POST", base_url))


class BaseLLMClient:
    """Shared OpenAI-compatible chat implementation -- the "LLM Provider Interface".
    Every concrete provider sets `provider`/`model_name` and constructs the transport
    via `_init_transport`; nothing else differs between providers at this layer."""

    provider: str
    model_name: str
    # Class-level defaults so the transport-shaped attributes always exist even when a
    # subclass instance is built without _init_transport (the __new__ + injected fake
    # `_client` pattern the mocked tests use). _init_transport overrides all of them.
    _call_timeout: float = 60.0
    _max_output_tokens: int = 4000
    _supports_grammar: bool = False
    _extra_body: dict = {}  # noqa: RUF012 -- read-only default, always replaced per instance

    def _init_transport(
        self, *, base_url: str, api_key: str, model: str, extra_body: dict | None = None,
        timeout: float = 60.0, max_output_tokens: int = 4000, supports_grammar: bool = False,
    ) -> None:
        self.model_name = model
        self._extra_body = extra_body or {}
        # The per-call ceiling _chat falls back to when no shared deadline_epoch is
        # given, and the upper bound it never exceeds even when one is (see _chat).
        self._call_timeout = timeout
        # Ceiling on generated tokens. Measured across 47 real llm_analysis attempts in
        # this project's own history, the largest completion ever produced was 1,995
        # tokens -- so 4000 is roughly 2x headroom.
        #
        # This does NOT reserve context away from the prompt on the self-hosted server:
        # that server's own refusal names the prompt alone against n_ctx (see
        # SelfHostedLLMClient), so the prompt has to fit by itself and the output takes
        # what is left. A context-constrained provider still lowers this, to stop a
        # generation running on until the remaining context is exhausted.
        self._max_output_tokens = max_output_tokens
        # Grammar-constrained decoding (response_format=json_schema) makes
        # schema-invalid output structurally impossible, which removes entire
        # generate_structured repair attempts -- each of which costs a full
        # prefill+decode round trip. Confirmed working live on the self-hosted
        # llama.cpp server; left OFF for providers where it has not been verified,
        # since an unsupported response_format is a 400, not a graceful degrade.
        self._supports_grammar = supports_grammar
        self._client = AsyncOpenAI(
            base_url=base_url, api_key=api_key, timeout=timeout,
            # The openai SDK retries internally (default max_retries=2), and those
            # retries are INVISIBLE to the tenacity loop in _chat: one `await
            # .create()` becomes up to 3 HTTP requests, so a tenacity "attempt"
            # bounded to a 60s call_timeout could really burn 180s. stop_after_delay
            # only re-checks BETWEEN attempts, so it cannot interrupt that, and the
            # shared deadline_epoch silently overruns. Measured live: a request
            # surfaced APITimeoutError at seconds_since_start=181.62 -- 3x60s -- and
            # the tenacity retry then added a second one, making one llm_analysis
            # stage take 365.7s. This is the same multiplied-timeout failure _chat's
            # docstring describes fixing at the application layer; the SDK layer
            # underneath it was still multiplying. Retry policy belongs in exactly
            # one place, and _chat is the layer that knows the remaining budget.
            max_retries=0,
            # A clear, honest, self-identifying User-Agent -- normal practice for a
            # backend service calling an API, not stealth/evasion (this does NOT
            # touch the openai SDK's own x-stainless-* diagnostic headers, which
            # stay exactly as the SDK sets them; see SelfHostedLLMClient's docstring
            # for the real, confirmed-live case where a WAF in front of a
            # self-hosted server blocks on those SDK headers specifically -- the fix
            # for that lives on the server/WAF side, not by disguising this client).
            default_headers={"User-Agent": "Consiva-ConsentAgent/1.0 (+internal LLM client)"},
        )

    def _response_format(self, schema: type[BaseModel] | None) -> dict:
        """json_schema (grammar-enforced) where the provider is known to support it,
        plain json_object everywhere else -- both keep the existing "valid JSON only"
        contract, the former just also guarantees the shape."""
        if schema is not None and self._supports_grammar:
            return {
                "type": "json_schema",
                "json_schema": {
                    "name": schema.__name__,
                    "schema": _strict_json_schema(schema.model_json_schema()),
                    "strict": True,
                },
            }
        return {"type": "json_object"}

    async def _chat(
        self, messages: list[dict], *, retry_meta: dict | None = None, deadline_epoch: float | None = None,
        schema: type[BaseModel] | None = None,
    ) -> tuple[str, dict]:
        """Bounded by BOTH a fixed per-call timeout (self._call_timeout) and, when
        `deadline_epoch` is given, the shared wall-clock budget passed down from
        generate_structured -- neither the per-call timeout nor the retry loop's own
        3 attempts can run past whatever time is actually left on that budget.

        This replaced a static `@retry(stop=stop_after_attempt(3), ...)` decorator
        after a real, live bug: with a fixed 3-attempt/60s-timeout retry regardless of
        remaining budget, a single _chat() call could burn up to ~3x its own timeout,
        and calling it again for a fallback provider after the primary's retries were
        exhausted ADDED another ~3x on top -- exactly the "multiplied timeouts" the
        primary/fallback design is required not to do. Observed for real: one
        llm_analysis stage ran 907s against a configured 480s deadline (self-hosted
        primary hit genuine "context size exceeded" errors, NVIDIA fallback was
        independently slow that same run, and neither retry loop knew about the
        other's spent time). Building the retry manually per-call lets both the
        per-call timeout and the stop condition shrink to whatever budget is
        actually left, so total elapsed time across primary+fallback stays bounded
        by deadline_epoch (plus at most one in-flight call's own timeout), matching
        what generate_structured's docstring already promises callers."""
        if deadline_epoch is not None:
            remaining = deadline_epoch - time.time()
            if remaining <= 0:
                raise LLMOutputValidationError(
                    "LLM wall-clock deadline already exceeded before this request could be sent."
                )
            call_timeout = min(self._call_timeout, remaining)
            stop_condition = stop_after_attempt(3) | stop_after_delay(remaining)
        else:
            call_timeout = self._call_timeout
            stop_condition = stop_after_attempt(3)

        retrying = AsyncRetrying(
            reraise=True,
            stop=stop_condition,
            wait=wait_exponential(multiplier=1, min=1, max=10),
            retry=retry_if_not_exception_type(_NON_RETRYABLE_ERRORS),
            before_sleep=functools.partial(_record_chat_retry, self.provider, retry_meta),
        )
        async for attempt in retrying:
            with attempt:
                response = await self._client.chat.completions.create(
                    model=self.model_name,
                    messages=messages,
                    response_format=self._response_format(schema),
                    temperature=0.1,
                    max_tokens=self._max_output_tokens,
                    extra_body=self._extra_body,
                    timeout=call_timeout,
                )
        usage = response.usage.model_dump() if response.usage else {}
        if getattr(response, "id", None):
            usage["request_id"] = response.id   # the provider's own id for this request, kept beside its token counts
        return response.choices[0].message.content or "", usage

    async def generate_structured(
        self, *, system: str, user: str, schema: type[T], max_attempts: int = 3,
        usage_sink: dict | None = None, deadline_epoch: float | None = None,
    ) -> T:
        """`usage_sink`, if given, is populated with `{"attempts": N, "usage_by_attempt": [...]}`
        -- token-level cost data for latency/optimization analysis, kept out of the return
        type so callers that don't need it aren't forced to unpack a tuple.

        `deadline_epoch` (epoch seconds), if given, is a shared wall-clock budget that is
        now genuinely enforced at every layer: no new attempt starts past it, AND it is
        passed down into _chat, which caps both each individual request's timeout and its
        own retry loop to whatever budget is left. This is the caller-owned cross-layer
        budget -- this loop's max_attempts and _chat's retries are each individually
        bounded but multiply together without it (see _chat for the real 907s-vs-480s
        incident that motivated pushing the deadline all the way down)."""
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        last_error: Exception | None = None
        usage_by_attempt: list[dict] = []
        retry_meta: dict = {}

        for attempt in range(1, max_attempts + 1):
            if deadline_epoch is not None and time.time() > deadline_epoch:
                raise LLMOutputValidationError(
                    f"LLM wall-clock deadline exceeded before attempt {attempt}/{max_attempts} "
                    f"(shared budget across all retry layers); last error: {last_error}"
                )
            try:
                raw, usage = await self._chat(
                    messages, retry_meta=retry_meta, deadline_epoch=deadline_epoch, schema=schema
                )
            except Exception as exc:
                billed = getattr(exc, "usage", None)   # set by a provider that answered and was then rejected (a refusal)
                if billed:
                    usage_by_attempt.append(billed)
                if usage_sink is not None:
                    usage_sink["attempts"] = attempt
                    usage_sink["usage_by_attempt"] = usage_by_attempt
                    usage_sink["chat_retries"] = retry_meta.get("chat_retries", [])
                raise
            usage_by_attempt.append(usage)
            try:
                parsed = schema.model_validate_json(raw)
            except (ValidationError, json.JSONDecodeError) as exc:
                logger.warning("LLM output failed validation (attempt %d/%d): %s", attempt, max_attempts, exc)
                last_error = exc
                # Rebuild the conversation instead of growing it.
                #
                # This used to append the failed response AND the correction to
                # `messages` and carry both into every later attempt, so each repair
                # made the prompt permanently bigger. On a context-constrained server
                # that turns one recoverable failure into an unrecoverable one, and it
                # was observed doing exactly that on a live projectflow scan: the first
                # attempt came back as truncated JSON ("EOF while parsing at line 37"),
                # the retry re-sent that truncated blob plus the error, and the request
                # grew from ~3,300 to 4,204 tokens against an n_ctx of 4,096 --
                # "exceeds the available context size", primary abandoned, 548 seconds
                # spent failing over to a provider that then timed out.
                #
                # Truncation is the case that matters here: the response was too LONG
                # to finish, so feeding it back in full is both the least useful
                # context and the most expensive. Keeping a bounded excerpt preserves
                # what the repair actually needs (the shape the model was producing)
                # while making prompt growth constant rather than cumulative.
                #
                # EXCEPT when the response is degenerate -- near-empty after stripping
                # whitespace (e.g. '{' followed by thousands of blank lines until
                # max_tokens cuts it off). Replaying that back as the model's own
                # "assistant" turn primes it to continue the exact same pattern: seen
                # live on a real scan (dd23d45b-...), where NVIDIA's nemotron-3.5-lightning
                # returned blank-whitespace JSON on attempt 1, and feeding that excerpt
                # back made attempts 2 and 3 repeat it identically, every time,
                # confirmed reproducible 3/3 by replaying the exact excerpt-and-retry
                # messages a repair step like this builds. A genuinely truncated-but-
                # substantive response (the scenario this repair exists for) always has
                # far more than a few dozen non-whitespace characters by the time it's
                # cut off, so this threshold only catches the pathological case.
                non_whitespace_chars = len("".join(raw.split()))
                if non_whitespace_chars < 40:
                    messages = [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                        {
                            "role": "user",
                            "content": (
                                "Your previous response was empty or contained only "
                                "whitespace. Respond with the complete JSON object "
                                "matching the schema -- do not repeat that empty response."
                            ),
                        },
                    ]
                else:
                    excerpt = raw[:_REPAIR_EXCERPT_CHARS]
                    if len(raw) > _REPAIR_EXCERPT_CHARS:
                        excerpt += "\n... (truncated; your previous response did not finish)"
                    messages = [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                        {"role": "assistant", "content": excerpt},
                        {"role": "user", "content": RETRY_SUFFIX.format(error=str(exc)[:_REPAIR_ERROR_CHARS])},
                    ]
                continue
            if usage_sink is not None:
                usage_sink["attempts"] = attempt
                usage_sink["usage_by_attempt"] = usage_by_attempt
                usage_sink["chat_retries"] = retry_meta.get("chat_retries", [])
            return parsed

        if usage_sink is not None:
            usage_sink["attempts"] = max_attempts
            usage_sink["usage_by_attempt"] = usage_by_attempt
            usage_sink["chat_retries"] = retry_meta.get("chat_retries", [])
        raise LLMOutputValidationError(
            f"LLM failed to produce valid {schema.__name__} after {max_attempts} attempts: {last_error}"
        )


class NvidiaLLMClient(BaseLLMClient):
    """NVIDIA NIM's OpenAI-compatible API (verified against current NVIDIA docs:
    base_url=https://integrate.api.nvidia.com/v1 for both chat completions and
    /v1/embeddings). The ONLY provider that implements `embed()` -- see module
    docstring for why."""

    def __init__(self, settings: Settings | None = None):
        self._settings = settings or get_settings()
        self.provider = "nvidia"
        self._init_transport(
            base_url=self._settings.nvidia_api_base_url,
            api_key=self._settings.nvidia_api_key,
            model=self._settings.nvidia_llm_model,
            # nemotron-3.5-lightning is a reasoning model: with chat_template_kwargs.thinking
            # left on, it burns thousands of tokens on a hidden reasoning trace before ever
            # emitting the answer (measured: still mid-thought at 1500 completion tokens,
            # ~70 tok/s free-form / ~21 tok/s under json_object mode) -- an unbounded call
            # can run several minutes. 60s is a hard ceiling once thinking is disabled below
            # (measured ~15-20s for this prompt size). Nemotron-specific -- not sent to Groq.
            extra_body={"chat_template_kwargs": {"thinking": False}},
            timeout=60.0,
        )

    async def embed(self, texts: list[str], *, input_type: Literal["query", "passage"]) -> list[list[float]]:
        # Hedged and bounded: see Settings.embed_hedge_after_seconds for the measurement behind these numbers. The SDK's own retries are
        # off (`max_retries=0`); the hedging below is the retry, and it runs requests alongside each other instead of one after another.
        s = self._settings
        per_request = getattr(s, "embed_max_inputs_per_request", 0)
        if isinstance(per_request, int) and 0 < per_request < len(texts):
            # A CPU-served model (the local Qwen3 service) takes ~2s a knowledge chunk: a batch of 32 is past any sensible deadline as one
            # request, but well inside it as several small ones, each with its own deadline. Order is kept.
            vectors: list[list[float]] = []
            for i in range(0, len(texts), per_request):
                vectors.extend(await self.embed(texts[i:i + per_request], input_type=input_type))
            return vectors
        transport = self._client
        embed_base_url = s.nvidia_api_base_url
        separate_url = getattr(s, "embed_api_base_url", None)
        if isinstance(separate_url, str) and separate_url:
            # A separate embedding endpoint (the local Qwen3 service, see Settings.embed_api_base_url): same request, its own URL and key.
            embed_base_url = separate_url
            transport = getattr(self, "_embed_client", None)
            if transport is None:
                key = getattr(s, "embed_api_key", None)
                transport = self._embed_client = AsyncOpenAI(base_url=separate_url, api_key=key if isinstance(key, str) and key else "not-needed")
        if isinstance(transport, AsyncOpenAI):
            transport = transport.with_options(timeout=s.embed_timeout_seconds, max_retries=0)

        async def request():
            return await transport.embeddings.create(
                model=s.nvidia_embed_model,
                input=texts,
                # `dimensions` matters for Matryoshka-capable models (e.g. llama-3.2-nv-embedqa-1b-v2,
                # default 2048) — pins output to NVIDIA_EMBED_DIMENSIONS so it matches the
                # pgvector column's fixed width regardless of the model's own default.
                extra_body={"input_type": input_type, "dimensions": s.nvidia_embed_dimensions},
            )

        response = await hedged(
            request, hedge_after=s.embed_hedge_after_seconds, extra=s.embed_max_retries, deadline=s.embed_timeout_seconds,
            base_url=str(embed_base_url),
        )
        embeddings = [item.embedding for item in response.data]
        used = getattr(response, "usage", None)
        # What the provider reported for the request that answered (a hedged duplicate that lost the race is not visible here). Read by the stage record.
        self.embed_tokens_total = getattr(self, "embed_tokens_total", 0) + int(getattr(used, "prompt_tokens", 0) or getattr(used, "total_tokens", 0) or 0)
        self.embed_requests = getattr(self, "embed_requests", 0) + 1
        # The pgvector column is vector(1024) hardcoded in the SQL migration while this
        # dimension is env-configured -- a silent mismatch (model ignoring `dimensions`,
        # or .env changed without a schema migration) would otherwise surface later as a
        # confusing insert/search error. Fail here, at the source, with a clear message.
        for emb in embeddings:
            if len(emb) != self._settings.nvidia_embed_dimensions:
                raise LLMOutputValidationError(
                    f"Embedding model returned {len(emb)} dimensions, configured for "
                    f"{self._settings.nvidia_embed_dimensions} (and the pgvector column is fixed-width) -- "
                    "model/config/schema are out of sync."
                )
        return embeddings


class GroqLLMClient(BaseLLMClient):
    """Groq's OpenAI-compatible API (verified live against
    https://api.groq.com/openai/v1/models with a real key: chat/audio models only,
    no embedding model in the catalog at all). Reasoning/structured-output only --
    `embed()` raises rather than silently doing something wrong, since no RAG call
    site should ever reach it (retrieve_rag.py/ingest.py always use NvidiaLLMClient
    directly for embeddings, regardless of LLM_PROVIDER)."""

    def __init__(self, settings: Settings | None = None):
        settings = settings or get_settings()
        if not settings.groq_api_key or not settings.groq_model:
            raise LLMOutputValidationError(
                "LLM_PROVIDER=groq requires GROQ_API_KEY and GROQ_MODEL to both be set in .env."
            )
        self.provider = "groq"
        self._init_transport(
            base_url=settings.groq_api_base_url,
            api_key=settings.groq_api_key,
            model=settings.groq_model,
            timeout=60.0,
            # Verified live against openai/gpt-oss-120b on all three of this project's
            # real analysis prompts (2,954 / 3,600 / 6,294 tokens): response_format
            # json_schema is accepted and returned first-try-valid output every time,
            # with zero ungrounded citations. That removes whole generate_structured
            # repair attempts, each of which is a full extra round trip AND -- on a
            # token-per-minute quota -- a second full charge for the same prompt.
            #
            # Checked rather than assumed: the SAME call against openai/gpt-oss-20b
            # returned "400 Failed to validate JSON" on one of the three, so this is a
            # property of the configured model, not of Groq. If GROQ_MODEL is changed,
            # re-verify before trusting this flag -- an unsupported response_format is
            # a 400, not a graceful degrade.
            supports_grammar=True,
        )

    async def embed(self, texts: list[str], *, input_type: Literal["query", "passage"]) -> list[list[float]]:
        raise NotImplementedError(
            "Groq has no text-embeddings endpoint (confirmed live against its own /v1/models catalog) -- "
            "RAG embedding/retrieval always uses NvidiaLLMClient directly, independent of LLM_PROVIDER."
        )


class SelfHostedLLMClient(BaseLLMClient):
    """A self-hosted OpenAI-compatible inference server (e.g. llama.cpp's own
    `server` binary) as the PRIMARY reasoning provider -- settings.llm_provider
    (NVIDIA/Groq) becomes the FALLBACK, used only if this one genuinely fails.

    Confirmed live against a real running instance, not assumed:
      - /v1/models and /props both respond (llama.cpp server's actual API surface;
        system_fingerprint in every response is a real llama.cpp build id).
      - /v1/chat/completions is OpenAI-compatible, including JSON mode
        (response_format={"type":"json_object"}).
      - Qwen3's "thinking" toggle is a DIFFERENT mechanism than NVIDIA Nemotron's:
        confirmed by reading the server's own live chat_template (fetched via
        /props) AND by empirical A/B testing -- a top-level `enable_thinking` field
        is silently ignored (identical output either way), but
        `chat_template_kwargs: {"enable_thinking": false}` genuinely suppresses it
        (reasoning_content disappears, finish_reason goes from "length" to "stop").
      - No embeddings capability (`/v1/models` reports `"capabilities":["completion"]`
        only for this model) -- same as Groq, embed() always stays NVIDIA-only.
    """

    def __init__(self, settings: Settings | None = None):
        settings = settings or get_settings()
        if not settings.llm_primary_base_url or not settings.llm_primary_model:
            raise LLMOutputValidationError(
                "A primary LLM client was requested but LLM_PRIMARY_BASE_URL and/or "
                "LLM_PRIMARY_MODEL are not set in .env."
            )
        self.provider = "self_hosted"
        self._init_transport(
            base_url=settings.llm_primary_base_url,
            # The openai SDK requires a non-empty api_key string even when the
            # server enforces no auth at all (confirmed live: this server accepts
            # every request tested with no Authorization header) -- a harmless
            # placeholder, sent as a normal Bearer token, never a fake identity.
            api_key=settings.llm_primary_api_key or "not-required",
            model=settings.llm_primary_model,
            extra_body={"chat_template_kwargs": {"enable_thinking": False}},
            timeout=60.0,
            # The server has been RECONFIGURED since this was last set: it reported
            # n_ctx=30208 across total_slots=4, and live /props today reports
            # n_ctx=4096 across total_slots=8. Anything tuned to the old number is
            # now wrong by 7x.
            #
            # Measured, because the obvious assumption is wrong: this server does NOT
            # reject on prompt + max_tokens. Its refusal names the prompt alone
            # ("request (6622 tokens) exceeds the available context size (4096)") for a
            # prompt independently measured at 6,622 tokens with max_tokens=900. So
            # lowering this does not buy prompt headroom -- what it buys is a generation
            # that stops at a sane length instead of running until the context runs out.
            # The prompt must fit in n_ctx on its own, and the output then takes
            # whatever remains, which is why a 3,978-token prompt came back truncated
            # at 168 tokens while a 3,282-token one completed cleanly in 375.
            #
            # 1800, measured rather than guessed. Live completions on the real schema
            # with thinking disabled: 377 and 396 tokens for 2 findings, i.e. ~190
            # tokens per finding, so 1800 covers roughly 9 findings. The largest
            # completion in this project's history is 1,995, from a run that still had
            # the model's reasoning phase enabled; `enable_thinking: False` below is
            # what makes that no longer representative (the same prompt measured 816
            # output tokens with thinking on and 396 with it off, and only the second
            # produced valid JSON -- the first spent its whole budget thinking and was
            # cut off mid-thought).
            #
            # None of this makes a large site fit. With n_ctx=4096 the prompt alone
            # must clear the bar, so the real ceiling is ~3,700 prompt tokens if the
            # output is to have room to finish. Raising the server's -c is the fix for
            # heavy sites; this value is only the ceiling to raise if findings ever
            # come back truncated on a site that otherwise fits.
            max_output_tokens=1800,
            # Verified live against this server: response_format json_schema is
            # accepted and returns first-try-valid output (A/B tested against plain
            # json_object on the real ConsentAnalysisResponse schema).
            supports_grammar=True,
        )

    async def embed(self, texts: list[str], *, input_type: Literal["query", "passage"]) -> list[list[float]]:
        raise NotImplementedError(
            "The configured self-hosted model has no embeddings capability (confirmed live via its "
            "own /v1/models: capabilities=['completion'] only) -- RAG embedding/retrieval always uses "
            "NvidiaLLMClient directly, independent of the primary/fallback reasoning provider."
        )


class ClaudeLLMClient(BaseLLMClient):
    """Anthropic's Claude Messages API as the PRIMARY reasoning provider, in place of
    SelfHostedLLMClient (the self-hosted llama.cpp "gemma-server" box) -- used when
    settings.anthropic_api_key is set; see generate_structured_with_fallback, which
    still falls back to settings.llm_provider's client (NVIDIA/Groq) if this one
    genuinely fails.

    Only `_chat` is overridden: Anthropic's Messages API is not OpenAI-compatible
    (system is a top-level request field, not a message with role="system"; structured
    output goes through `output_config.format` rather than `response_format`), so this
    talks to the official `anthropic` SDK directly instead of going through
    BaseLLMClient's `_init_transport`/`AsyncOpenAI`. generate_structured's shared
    retry/validation/deadline-budget logic above is unchanged and still applies.

    No sampling params (temperature/top_p/top_k): on the current-generation models this
    is meant to run against (default ANTHROPIC_MODEL=claude-haiku-5-5; also true of
    claude-opus-5-5), thinking runs on by default/can't be fully disabled, and any
    non-default sampling value alongside it is a 400 -- so this relies on
    `output_config.format`'s schema-constrained JSON instead of low temperature for
    deterministic output shape.
    """

    def __init__(self, settings: Settings | None = None):
        settings = settings or get_settings()
        if not settings.anthropic_api_key:
            raise LLMOutputValidationError(
                "A Claude LLM client was requested but ANTHROPIC_API_KEY is not set in .env."
            )
        self.provider = "claude"
        self.model_name = settings.anthropic_model
        self._effort = settings.anthropic_effort
        self._call_timeout = 60.0
        # Matches NvidiaLLMClient/GroqLLMClient's default ceiling (BaseLLMClient's
        # class default) -- Claude's own max output is far higher, but this project's
        # structured-output completions have never needed more (see BaseLLMClient's
        # _max_output_tokens docstring).
        # Claude's hidden reasoning counts against this ceiling, and it cannot be switched off (see above). A real
        # scan measured it: attempt 1 produced 4000 output tokens, 3041 of them thinking, and the JSON was cut
        # off mid-string ("EOF while parsing a string") -- a wasted call and a retry. Headroom for thinking plus
        # the ~2,600-token answer that attempt 2 needed.
        self._max_output_tokens = 8000
        # Only needed for an organization-scoped key (no workspace of its own) -- see
        # Settings.anthropic_workspace_id's docstring in config.py. Omitted entirely
        # rather than sent empty when unset: a workspace-scoped key does not expect
        # this header at all, and an empty string is not the same as "not sent".
        default_headers = (
            {"anthropic-workspace-id": settings.anthropic_workspace_id}
            if settings.anthropic_workspace_id else None
        )
        self._client = AsyncAnthropic(
            api_key=settings.anthropic_api_key, timeout=self._call_timeout,
            default_headers=default_headers,
        )

    async def _chat(
        self, messages: list[dict], *, retry_meta: dict | None = None, deadline_epoch: float | None = None,
        schema: type[BaseModel] | None = None,
    ) -> tuple[str, dict]:
        if deadline_epoch is not None:
            remaining = deadline_epoch - time.time()
            if remaining <= 0:
                raise LLMOutputValidationError(
                    "LLM wall-clock deadline already exceeded before this request could be sent."
                )
            call_timeout = min(self._call_timeout, remaining)
            stop_condition = stop_after_attempt(3) | stop_after_delay(remaining)
        else:
            call_timeout = self._call_timeout
            stop_condition = stop_after_attempt(3)

        # generate_structured always builds `messages` with the system prompt as the
        # first entry (role="system"); Claude takes system as its own top-level field
        # instead of a message in the list, so it is split out here.
        system_content = messages[0]["content"]
        claude_messages = [{"role": m["role"], "content": m["content"]} for m in messages[1:]]

        output_config: dict = {"effort": self._effort}
        if schema is not None:
            output_config["format"] = {
                "type": "json_schema",
                "schema": _strict_json_schema(schema.model_json_schema()),
            }

        retrying = AsyncRetrying(
            reraise=True,
            stop=stop_condition,
            wait=wait_exponential(multiplier=1, min=1, max=10),
            retry=retry_if_not_exception_type(_ANTHROPIC_NON_RETRYABLE_ERRORS),
            before_sleep=functools.partial(_record_chat_retry, self.provider, retry_meta),
        )
        # A long prompt takes Claude longer to read: the policy analysis sends up to eight documents. A flat 60 s per call timed such a prompt out twice and used the
        # whole budget, leaving nothing for the fallback (audit, 2 Dec 2026). Prompts over 40,000 characters get one more second per 2,000, up to 120 s; shorter
        # prompts are unchanged. Each attempt is also held to the time the deadline still leaves, not to what it left before the first attempt.
        size = len(system_content) + sum(len(str(m["content"])) for m in claude_messages)
        sized_timeout = call_timeout if size <= 40_000 else max(call_timeout, min(120.0, self._call_timeout + (size - 40_000) / 2_000))
        async for attempt in retrying:
            with attempt:
                attempt_timeout = sized_timeout if deadline_epoch is None else min(sized_timeout, max(1.0, deadline_epoch - time.time()))
                response = await self._client.messages.create(
                    model=self.model_name,
                    max_tokens=self._max_output_tokens,
                    system=system_content,
                    messages=claude_messages,
                    output_config=output_config,
                    timeout=attempt_timeout,
                )
        usage = response.usage.model_dump() if response.usage else {}
        request_id = getattr(response, "_request_id", None) or getattr(response, "id", None)
        if request_id:
            usage["request_id"] = request_id   # req_... / msg_...: the provider's own id for this request, kept beside its token counts
        # stop_details is only populated when stop_reason == "refusal" -- guarded per
        # the Claude API's own contract, not assumed.
        if response.stop_reason == "refusal":
            category = response.stop_details.category if response.stop_details else None
            refusal = LLMOutputValidationError(f"Claude declined the request (stop_reason=refusal, category={category}).")
            refusal.usage = usage   # a refused call was still billed: hand its usage to generate_structured so it is counted
            raise refusal
        text = next((block.text for block in response.content if block.type == "text"), "")
        return text, usage

    async def embed(self, texts: list[str], *, input_type: Literal["query", "passage"]) -> list[list[float]]:
        raise NotImplementedError(
            "Claude has no text-embeddings endpoint -- RAG embedding/retrieval always uses "
            "NvidiaLLMClient directly, independent of the primary/fallback reasoning provider."
        )


def resolve_reasoning_provider_and_model(settings: Settings | None = None) -> tuple[str, str]:
    """Pure, side-effect-free lookup of (provider, model) for the CURRENTLY configured
    reasoning provider -- used to stamp agent_runs.llm_provider/llm_model up front
    (before the graph runs), without constructing a real network client just to read
    two config values. Reflects whichever provider would be tried FIRST (the primary,
    if configured) -- llm_reasoning.py overwrites this afterwards with whichever
    provider actually answered, in case a fallback was triggered."""
    settings = settings or get_settings()
    if settings.anthropic_api_key:
        return "claude", settings.anthropic_model
    if settings.llm_primary_base_url and settings.llm_primary_model:
        return "self_hosted", settings.llm_primary_model
    if settings.llm_provider == "groq":
        if not settings.groq_model:
            raise LLMOutputValidationError("LLM_PROVIDER=groq requires GROQ_MODEL to be set in .env.")
        return "groq", settings.groq_model
    return "nvidia", settings.nvidia_llm_model


def get_reasoning_llm_client(settings: Settings | None = None) -> BaseLLMClient:
    """The ONE place `settings.llm_provider` is read to pick a concrete FALLBACK
    client (or the sole client, if no primary is configured) for the Consent
    Agent's reasoning/structured-output step. Everything downstream (prompt
    builder, schemas, citation validator, retry/error handling, audit metadata) only
    ever talks to the shared `BaseLLMClient.generate_structured()` contract."""
    settings = settings or get_settings()
    if settings.llm_provider == "groq":
        return GroqLLMClient(settings)
    return NvidiaLLMClient(settings)


def _context_overflow(exc: Exception) -> tuple[int, int] | None:
    """`(prompt_tokens, context_tokens)` when `exc` is a context-size rejection, else None.

    llama.cpp reports this as a structured 400 carrying both numbers, e.g.
    "request (10577 tokens) exceeds the available context size (4096 tokens)" with
    `n_prompt_tokens` and `n_ctx` alongside. Read from the message text rather than the
    JSON body because the body shape differs per server build while this sentence has
    been stable, and because a miss here only costs the more generic log line below --
    it is a diagnostic, never a control-flow decision.
    """
    text = str(exc)
    if "context size" not in text and "n_ctx" not in text:
        return None
    prompt = re.search(r"'?n_prompt_tokens'?[:=]\s*(\d+)", text) or re.search(r"request \((\d+) tokens\)", text)
    ctx = re.search(r"'?n_ctx'?[:=]\s*(\d+)", text) or re.search(r"context size \((\d+) tokens\)", text)
    if not prompt or not ctx:
        return None
    return int(prompt.group(1)), int(ctx.group(1))


async def generate_structured_with_fallback(
    *, system: str, user: str, schema: type[T], settings: Settings | None = None,
    max_attempts: int = 3, usage_sink: dict | None = None, deadline_epoch: float | None = None,
    agent: str = "unknown", scan_id: str | None = None, stage: str | None = None, agent_run_id: str | None = None,
    page_urls: list[str] | None = None,
) -> tuple[T, dict]:
    """Tries the primary provider FIRST, falling back to settings.llm_provider's
    client (NVIDIA by default) ONLY if the primary genuinely fails -- never calls both
    when the primary succeeds. The primary is ClaudeLLMClient if ANTHROPIC_API_KEY is
    set; otherwise the self-hosted "gemma-server" box (SelfHostedLLMClient) if
    LLM_PRIMARY_* is configured; otherwise there is no primary and the fallback client
    runs directly. Both attempts share the SAME deadline_epoch (no timeout
    multiplication: a fallback attempt only gets whatever wall-clock budget the
    primary didn't use).

    Returns (parsed_response, fallback_meta) -- fallback_meta is the exact
    provider/model/status/reason data section 11 asks for, meant to be merged
    straight into the caller's stage metadata dict."""
    settings = settings or get_settings()
    fallback_meta: dict = {
        "primary_attempted": False, "primary_provider": None, "primary_model": None,
        "primary_status": None, "fallback_triggered": False, "fallback_reason": None,
        "fallback_provider": None, "fallback_model": None,
    }

    # Usage tracking (app/llm/usage_tracking.py) needs the per-attempt token counts
    # usage_sink carries, regardless of whether the CALLER wants them -- most callers
    # (ROPA, RegWatch) don't pass usage_sink today, which previously meant their
    # tokens were never even captured, let alone recorded. Tracking internally like
    # this is the smallest fix: every caller's own usage_sink (if any) is still
    # populated exactly as before.
    _usage_sink = usage_sink if usage_sink is not None else {}
    call_group = uuid.uuid4()   # one id for this whole call; each provider's row is derived from it, so a call reported twice is stored once

    async def record(client: BaseLLMClient, sink: dict, role: str, started: float, exc: Exception | None) -> None:
        await usage_tracking.record_llm_event(
            provider=client.provider, model=client.model_name, agent=agent, usage_sink=sink, fallback_meta=fallback_meta, scan_id=scan_id,
            agent_run_id=agent_run_id, stage=stage, status="success" if exc is None else "failed", error_type=None if exc is None else type(exc).__name__,
            duration_ms=int((time.monotonic() - started) * 1000), call_group=call_group, role=role, page_urls=page_urls,
        )

    primary_client: BaseLLMClient | None = None
    if settings.anthropic_api_key:
        primary_client = ClaudeLLMClient(settings)
    elif settings.llm_primary_base_url and settings.llm_primary_model:
        primary_client = SelfHostedLLMClient(settings)

    if primary_client is not None:
        fallback_meta["primary_attempted"] = True
        fallback_meta["primary_provider"] = primary_client.provider
        fallback_meta["primary_model"] = primary_client.model_name
        primary_sink: dict = {}   # this provider's own usage: a failed primary's billed attempts are not overwritten by the fallback's
        started = time.monotonic()
        try:
            result = await primary_client.generate_structured(
                system=system, user=user, schema=schema, max_attempts=max_attempts,
                usage_sink=primary_sink, deadline_epoch=deadline_epoch,
            )
            fallback_meta["primary_status"] = "success"
            _usage_sink.update(primary_sink)
            await record(primary_client, primary_sink, "primary", started, None)
            return result, fallback_meta
        except Exception as exc:  # noqa: BLE001 -- ANY exhausted-retry failure from the primary (connection
            fallback_meta["primary_status"] = "failed"
            fallback_meta["fallback_triggered"] = True
            fallback_meta["fallback_reason"] = f"{type(exc).__name__}: {exc}"
            overflow = _context_overflow(exc)
            fallback_meta["primary_failure_kind"] = "context_exceeded" if overflow else "other"
            if overflow:
                prompt_tokens, ctx_tokens = overflow
                fallback_meta["primary_prompt_tokens"] = prompt_tokens
                fallback_meta["primary_context_tokens"] = ctx_tokens
                logger.error(
                    "Primary LLM (%s/%s) CANNOT serve this prompt: %s tokens against a "
                    "%s-token context. This is a server configuration fault and will "
                    "recur on every request until the context is raised (llama.cpp "
                    "divides -c across --parallel slots). Falling back to %s.",
                    primary_client.provider, primary_client.model_name,
                    prompt_tokens, ctx_tokens, settings.llm_provider,
                )
            else:
                logger.warning(
                    "Primary LLM (%s/%s) failed, falling back to %s: %s",
                    primary_client.provider, primary_client.model_name, settings.llm_provider, exc,
                )
            await record(primary_client, primary_sink, "primary", started, exc)

    fallback_client = get_reasoning_llm_client(settings)
    fallback_meta["fallback_provider"] = fallback_client.provider
    fallback_meta["fallback_model"] = fallback_client.model_name
    fallback_sink: dict = {}
    started = time.monotonic()
    try:
        result = await fallback_client.generate_structured(
            system=system, user=user, schema=schema, max_attempts=max_attempts,
            usage_sink=fallback_sink, deadline_epoch=deadline_epoch,
        )
    except Exception as exc:  # recorded, then raised exactly as before
        _usage_sink.update(fallback_sink)
        await record(fallback_client, fallback_sink, "fallback", started, exc)
        raise
    _usage_sink.update(fallback_sink)
    await record(fallback_client, fallback_sink, "fallback", started, None)
    return result, fallback_meta
