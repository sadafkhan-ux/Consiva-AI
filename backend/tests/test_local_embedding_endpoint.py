"""Embeddings from a separate endpoint (the local Qwen3-Embedding-0.6B service, 23 Dec 2026), and long lists split into small requests.

No network: the OpenAI transport is a fake.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.enterprise.policykb import sync
from app.llm.client import NvidiaLLMClient
from app.ml_five_page.llm.client import NvidiaLLMClient as MlNvidiaLLMClient


def _settings(**overrides):
    values = dict(
        nvidia_embed_model="Qwen/Qwen3-Embedding-0.6B", nvidia_embed_dimensions=2, embed_timeout_seconds=60.0, embed_max_retries=0,
        embed_hedge_after_seconds=30.0, nvidia_api_base_url="https://integrate.api.nvidia.com/v1",
        embed_api_base_url=None, embed_api_key=None, embed_max_inputs_per_request=0,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _client(cls, settings, transport):
    client = cls.__new__(cls)
    client._settings = settings
    client._client = MagicMock(name="nvidia-chat-transport")
    client._embed_client = transport          # what embed() would build for the separate endpoint
    return client


def _transport():
    def create(*, model, input, extra_body):
        return MagicMock(data=[MagicMock(embedding=[float(len(t)), 1.0]) for t in input], usage=None)

    transport = MagicMock()
    transport.embeddings.create = AsyncMock(side_effect=create)
    return transport


@pytest.mark.parametrize("cls", [NvidiaLLMClient, MlNvidiaLLMClient], ids=["main", "ml_five_page"])
async def test_a_separate_endpoint_gets_the_same_request_and_the_chat_transport_is_untouched(cls):
    transport = _transport()
    client = _client(cls, _settings(embed_api_base_url="http://embeddings:8090/v1"), transport)

    assert await client.embed(["abc"], input_type="query") == [[3.0, 1.0]]
    kwargs = transport.embeddings.create.call_args.kwargs
    assert kwargs["model"] == "Qwen/Qwen3-Embedding-0.6B"
    assert kwargs["extra_body"] == {"input_type": "query", "dimensions": 2}
    client._client.embeddings.create.assert_not_called()


@pytest.mark.parametrize("cls", [NvidiaLLMClient, MlNvidiaLLMClient], ids=["main", "ml_five_page"])
async def test_a_long_list_is_split_into_requests_of_the_set_size_in_order(cls):
    transport = _transport()
    client = _client(cls, _settings(embed_api_base_url="http://embeddings:8090/v1", embed_max_inputs_per_request=4), transport)
    texts = ["x" * n for n in range(1, 11)]

    vectors = await client.embed(texts, input_type="passage")

    assert [v[0] for v in vectors] == [float(n) for n in range(1, 11)]
    assert [len(c.kwargs["input"]) for c in transport.embeddings.create.call_args_list] == [4, 4, 2]


async def test_no_limit_sends_one_request_as_before():
    transport = _transport()
    client = _client(NvidiaLLMClient, _settings(embed_api_base_url="http://embeddings:8090/v1"), transport)
    await client.embed(["a"] * 32, input_type="passage")
    assert transport.embeddings.create.call_count == 1


def test_the_policy_sync_gives_a_split_batch_one_deadline_per_request(monkeypatch):
    monkeypatch.setattr("app.config.get_settings", lambda: _settings(embed_max_inputs_per_request=4))
    assert sync._batch_timeout(32) == 8 * 60.0
    assert sync._batch_timeout(3) == sync.EMBED_TIMEOUT_S
    monkeypatch.setattr("app.config.get_settings", lambda: _settings())
    assert sync._batch_timeout(32) == sync.EMBED_TIMEOUT_S
