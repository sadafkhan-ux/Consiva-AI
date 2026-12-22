"""The embedding model is switched off at the provider: retrieval must fall back, not fail.

Seen live on 22 Dec 2026: NVIDIA answered every embedding request for nvidia/nemotron-3.5-embed-1b with
400 "Function id '...': DEGRADED function cannot be invoked". retriever.retrieve_many only took its fallback
(stored topic embeddings, then keyword search) for timeouts, connection errors, 429 and 5xx, so this 400 was
raised, the rag_retrieval stage failed, LLM Analysis was skipped and every scan got rule-only findings.

These tests pin down: a "DEGRADED" 400, a 404 (model not served for the account) and a 410 (model end of life)
take the same fallback as a timeout and say so in the stats; any other 400 is still raised, because it may be a
real bug in the request; and the analysis node no longer marks retrieval as failed for this outage.
No database and no network.
"""

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import openai
import pytest

from app.agents.consent_agent.nodes import retrieve_rag
from app.rag import retriever
from app.rag.retriever import retrieve_many

_URL = "https://integrate.api.nvidia.com/v1/embeddings"
# Exactly what the SDK raised live: the message carries only the code; NVIDIA's reason (application/problem+json) is in `body`.
_DEGRADED = "Error code: 400"
_DEGRADED_BODY = {"status": 400, "title": "Bad Request", "detail": "Function id 'df5396b2': DEGRADED function cannot be invoked"}


def _queries() -> list[str]:
    # Unique per test so the module-level embedding cache can never answer for them.
    tag = uuid.uuid4().hex[:8]
    return [
        f"analytics cookies fired before any consent interaction {tag}",
        f"no dedicated cookie policy was found {tag}",
    ]


def _status_error(cls, status: int, message: str, body=None):
    request = httpx.Request("POST", _URL)
    if body is None and message == _DEGRADED:
        body = _DEGRADED_BODY
    return cls(message, response=httpx.Response(status, request=request), body=body)


def test_the_degraded_reason_is_read_from_the_body_not_the_message():
    exc = _status_error(openai.BadRequestError, 400, _DEGRADED)
    assert "degraded" not in str(exc).lower(), "the SDK message alone does not say why"
    assert retriever._model_unavailable(exc) is True
    plain = _status_error(openai.BadRequestError, 400, "Error code: 400", body={"detail": "Invalid value for 'input_type'"})
    assert retriever._model_unavailable(plain) is False


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return []


class _Db:
    """First statement: the knowledge-base check (has chunks). Later ones: vector searches (empty)."""

    def __init__(self):
        self.statements = 0

    async def execute(self, _stmt):
        self.statements += 1
        return _Result([("chunk",)] if self.statements == 1 else [])


class _Refusing:
    def __init__(self, exc):
        self.exc = exc
        self.calls = 0

    async def embed(self, texts, *, input_type):
        self.calls += 1
        raise self.exc


@pytest.fixture
def keyword_search(monkeypatch):
    searched: list[str] = []

    async def fake_text_search(query, *, db, top_k):
        searched.append(query)
        return []

    monkeypatch.setattr(retriever, "_text_search", fake_text_search)
    monkeypatch.setattr(retriever, "stored_vector", lambda q: None)   # no stored topic vector: straight to keyword search
    return searched


@pytest.mark.parametrize(
    "exc",
    [
        _status_error(openai.BadRequestError, 400, _DEGRADED),
        _status_error(openai.NotFoundError, 404, "Error code: 404 - Function not found for account"),
        _status_error(openai.APIStatusError, 410, "Error code: 410 - The model has reached its end of life"),
    ],
    ids=["400-degraded", "404-not-served", "410-end-of-life"],
)
async def test_a_switched_off_embedding_model_falls_back_to_keyword_search(exc, keyword_search):
    queries = _queries()
    stats: dict = {}

    out = await retrieve_many(queries, db=_Db(), llm_client=_Refusing(exc), top_k=3, stats=stats)

    assert out == [[], []]
    assert keyword_search == queries, "every query is still searched, none is dropped"
    assert stats["mode"] == "text_search"
    assert stats["embedding_error"] == type(exc).__name__


async def test_a_degraded_model_uses_the_stored_topic_vector_first(monkeypatch):
    searched_vectors: list[list[float]] = []

    async def fake_search(vector, *, db, top_k, max_distance=None):
        searched_vectors.append(vector)
        return []

    async def no_keyword_search(*a, **k):
        raise AssertionError("keyword search must not run when a stored topic vector exists")

    monkeypatch.setattr(retriever, "_search", fake_search)
    monkeypatch.setattr(retriever, "_text_search", no_keyword_search)
    monkeypatch.setattr(retriever, "stored_vector", lambda q: [0.5] * 1024)
    stats: dict = {}

    await retrieve_many(
        _queries(), db=_Db(), llm_client=_Refusing(_status_error(openai.BadRequestError, 400, _DEGRADED)),
        top_k=3, stats=stats,
    )

    assert len(searched_vectors) == 2
    assert stats["mode"] == "topic_embeddings" and stats["fallback_topic"] == 2


async def test_any_other_bad_request_is_still_raised(keyword_search):
    exc = _status_error(openai.BadRequestError, 400, "Error code: 400 - Invalid value for 'input_type'")

    with pytest.raises(openai.BadRequestError):
        await retrieve_many(_queries(), db=_Db(), llm_client=_Refusing(exc), top_k=3)

    assert keyword_search == [], "a real request bug is not hidden behind the fallback"


async def test_another_client_error_status_is_still_raised(keyword_search):
    exc = _status_error(openai.AuthenticationError, 401, "Error code: 401 - invalid api key")

    with pytest.raises(openai.AuthenticationError):
        await retrieve_many(_queries(), db=_Db(), llm_client=_Refusing(exc), top_k=3)


async def test_the_analysis_node_does_not_mark_retrieval_failed_when_the_model_is_degraded(monkeypatch, keyword_search):
    metas: list[dict] = []

    @asynccontextmanager
    async def tracked(scan_id, stage, **kw):
        meta: dict = {}
        metas.append(meta)
        yield meta

    @asynccontextmanager
    async def session():
        yield _Db()

    refusing = _Refusing(_status_error(openai.BadRequestError, 400, _DEGRADED))
    monkeypatch.setattr(retrieve_rag, "track_stage", tracked)
    monkeypatch.setattr(retrieve_rag, "async_session_factory", session)
    monkeypatch.setattr(retrieve_rag, "NvidiaLLMClient", lambda: refusing)
    state = SimpleNamespace(
        scan_id=str(uuid.uuid4()), agent_run_id=str(uuid.uuid4()),
        rule_findings=[{"summary": q} for q in _queries()],
    )

    out = await retrieve_rag.retrieve_rag(state)

    assert "rag_failed" not in out, "the run goes on to LLM Analysis instead of rule-only findings"
    assert out == {"rag_chunks": []}
    assert metas[0]["retrieval_mode"] == "text_search"
    assert metas[0]["embedding_error"] == "BadRequestError"
