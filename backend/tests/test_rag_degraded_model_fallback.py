"""When NVIDIA reports the hosted embedding model as down ("DEGRADED function cannot be invoked", HTTP 400, seen live on
2026-12-23 for nvidia/nemotron-3.5-embed-1b), retrieval is an outage, not a bad request: it falls back to the stored topic
embeddings and keyword search, as it does for a timeout, instead of giving up and citing nothing.

No database and no network: the embedding client and the searches are fakes.
"""

import httpx
import openai
import pytest

from app.ml_five_page.rag import retriever as ml_retriever
from app.rag import retriever as main_retriever

DEGRADED = "Error code: 400 - {'status': 400, 'title': 'Bad Request', 'detail': \"Function id 'x': DEGRADED function cannot be invoked\"}"


def _status_error(cls, status, message, body=None):
    request = httpx.Request("POST", "https://integrate.api.nvidia.com/v1/embeddings")
    return cls(message, response=httpx.Response(status, request=request), body=body)


@pytest.mark.parametrize("module", [main_retriever, ml_retriever], ids=["main", "ml_five_page"])
def test_both_copies_recognise_the_same_outages(module):
    """The reason may be only in the body (as NVIDIA sends it), and 404 / 410 mean the model is not served."""
    reason_in_body = _status_error(openai.BadRequestError, 400, "Error code: 400", {"detail": "DEGRADED function cannot be invoked"})
    assert module._model_unavailable(reason_in_body)
    assert module._model_unavailable(_status_error(openai.NotFoundError, 404, "Error code: 404"))
    assert module._model_unavailable(_status_error(openai.APIStatusError, 410, "Error code: 410"))
    assert not module._model_unavailable(_status_error(openai.BadRequestError, 400, "Error code: 400", {"detail": "Invalid value"}))
    assert not module._model_unavailable(_status_error(openai.AuthenticationError, 401, "Error code: 401"))


def _bad_request(message):
    request = httpx.Request("POST", "https://integrate.api.nvidia.com/v1/embeddings")
    return openai.BadRequestError(message, response=httpx.Response(400, request=request), body=None)


class _Failing:
    def __init__(self, message):
        self._message = message

    async def embed(self, texts, *, input_type):
        raise _bad_request(self._message)


@pytest.fixture(params=[main_retriever, ml_retriever], ids=["main", "ml_five_page"])
def retriever(request, monkeypatch):
    module = request.param
    searched = {"vector": 0, "text": 0}

    async def has_chunks(_db):
        return True

    async def vector_search(_vector, **_kw):
        searched["vector"] += 1
        return ["vector-hit"]

    async def text_search(_query, **_kw):
        searched["text"] += 1
        return ["text-hit"]

    monkeypatch.setattr(module, "_knowledge_base_has_chunks", has_chunks)
    monkeypatch.setattr(module, "_search", vector_search)
    monkeypatch.setattr(module, "_text_search", text_search)
    monkeypatch.setattr(module, "_cache_get", lambda _text: None)
    module.searched = searched
    return module


async def test_a_degraded_model_falls_back_instead_of_failing(retriever):
    stats = {}
    results = await retriever.retrieve_many(
        ["Analytics cookies were set before any consent was given"], db=object(), llm_client=_Failing(DEGRADED), stats=stats
    )
    assert results[0], "the fallback search should still find provisions"
    assert stats["embedding_error"] == "BadRequestError"
    assert stats["mode"] in {"topic_embeddings", "text_search", "topic_embeddings+text_search"}
    assert retriever.searched["vector"] + retriever.searched["text"] == 1


async def test_an_ordinary_bad_request_is_still_an_error(retriever):
    with pytest.raises(openai.BadRequestError):
        await retriever.retrieve_many(
            ["Analytics cookies were set before any consent was given"], db=object(), llm_client=_Failing("Error code: 400 - model not found"),
        )
