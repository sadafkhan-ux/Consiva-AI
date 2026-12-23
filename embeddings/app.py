"""Local embedding service for the RAG knowledge base: Qwen/Qwen3-Embedding-0.6B on CPU, behind an OpenAI-compatible /v1/embeddings.

WHY THIS EXISTS (23 Dec 2026): the hosted NVIDIA embedding model (nvidia/nemotron-3.5-embed-1b) went "DEGRADED" at the provider and refused
every request with HTTP 400, so RAG retrieval cited nothing. Serving the model here removes that dependency.

WHY sentence-transformers AND NOT Hugging Face TEI: TEI 1.8.3's CPU backend ran Qwen3 on about one core on this host (Xeon Gold 5220, AVX2 only):
32 short queries took 23 s and its warm-up 170 s. sentence-transformers on PyTorch did the same 32 queries in 6.8 s with the same weights.

THE REQUEST IS THE ONE THE BACKEND ALREADY SENDS to NVIDIA, so the application changes only its base URL:
  * input_type "query"   -> the text is prefixed with Qwen3's retrieval instruction ("Instruct: ...\\nQuery:"), as the model card requires;
  * input_type "passage" -> embedded as it is (documents take no instruction);
  * dimensions            -> Matryoshka truncation then re-normalisation; 1024 (the model's own size, and the pgvector column's) is a no-op.
Vectors are L2-normalised, so cosine distance in pgvector behaves as before.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import time
from typing import Literal

import numpy as np
import torch
from fastapi import FastAPI, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sentence_transformers import SentenceTransformer

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("embeddings")

MODEL_ID = os.environ.get("EMBED_MODEL_ID", "Qwen/Qwen3-Embedding-0.6B")
MODEL_REVISION = os.environ.get("EMBED_MODEL_REVISION", "97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3")
THREADS = int(os.environ.get("EMBED_THREADS", "6"))
MAX_SEQ_LENGTH = int(os.environ.get("EMBED_MAX_SEQ_LENGTH", "8192"))   # the model reads 32k; capped to bound memory. Knowledge chunks are far shorter.
BATCH_SIZE = int(os.environ.get("EMBED_BATCH_SIZE", "16"))
MAX_INPUTS = int(os.environ.get("EMBED_MAX_INPUTS", "256"))
# Chosen by measurement on this knowledge base (23 Dec 2026), see docs/EMBEDDINGS_QWEN3.md: of five instructions, this one put a relevant
# provision in the top 3 (what a scan passes on) most often. An instruction naming "the DPDP Act and Rules" pulled every query to the
# Gazette preamble chunks instead. Changing it changes every query vector: regenerate the topic embeddings after (the chunks are unaffected).
QUERY_INSTRUCTION = os.environ.get(
    "EMBED_QUERY_INSTRUCTION",
    "Given a description of a data protection compliance problem, retrieve the statutory provision that directly addresses it",
)

torch.set_num_threads(THREADS)
app = FastAPI(title="Consiva embeddings", version="1.0")
_model: SentenceTransformer | None = None
_lock = asyncio.Lock()   # one encode at a time: parallel encodes only split the same cores and make every request slower


class EmbeddingRequest(BaseModel):
    input: str | list[str]
    model: str | None = None
    input_type: Literal["query", "passage"] = "passage"
    dimensions: int | None = Field(default=None, ge=32)
    # The OpenAI Python SDK asks for "base64" unless told otherwise and decodes it itself: little-endian float32, as OpenAI sends it.
    encoding_format: Literal["float", "base64"] | None = None
    # Accepted and ignored, as NVIDIA's API takes them: the server always truncates to EMBED_MAX_SEQ_LENGTH tokens.
    truncate: str | None = None
    user: str | None = None


def _accepts_model(name: str | None) -> bool:
    return not name or name.lower() in {MODEL_ID.lower(), MODEL_ID.split("/")[-1].lower()}


@app.on_event("startup")
def _load() -> None:
    global _model
    started = time.time()
    _model = SentenceTransformer(MODEL_ID, revision=MODEL_REVISION, device="cpu")
    _model.max_seq_length = MAX_SEQ_LENGTH
    _model.encode(["warm up"], normalize_embeddings=True)
    log.info("Loaded %s@%s (%d dims, %d threads) in %.1fs", MODEL_ID, MODEL_REVISION[:12], _model.get_sentence_embedding_dimension(), THREADS,
             time.time() - started)


def _encode(vector: np.ndarray, encoding_format: str | None) -> list[float] | str:
    if encoding_format == "base64":
        return base64.b64encode(vector.astype("<f4").tobytes()).decode("ascii")
    return vector.tolist()


@app.get("/health")
def health() -> dict:
    if _model is None:
        raise HTTPException(503, "model loading")
    return {"status": "ok", "model": MODEL_ID, "revision": MODEL_REVISION, "dimensions": _model.get_sentence_embedding_dimension()}


@app.get("/v1/models")
def models() -> dict:
    return {"object": "list", "data": [{"id": MODEL_ID, "object": "model", "owned_by": "local"}]}


@app.post("/v1/embeddings")
async def embeddings(req: EmbeddingRequest) -> dict:
    if _model is None:
        raise HTTPException(503, "model loading")
    if not _accepts_model(req.model):
        raise HTTPException(404, f"The model '{req.model}' is not served here; this server serves '{MODEL_ID}'.")
    texts = [req.input] if isinstance(req.input, str) else list(req.input)
    if not texts or len(texts) > MAX_INPUTS:
        raise HTTPException(400, f"input must hold 1 to {MAX_INPUTS} texts")
    if any(not isinstance(t, str) or not t.strip() for t in texts):
        raise HTTPException(400, "every input must be non-empty text")
    full = _model.get_sentence_embedding_dimension()
    dims = req.dimensions or full
    if dims > full:
        raise HTTPException(400, f"dimensions must be at most {full}")
    prompt = f"Instruct: {QUERY_INSTRUCTION}\nQuery:" if req.input_type == "query" else None

    started = time.time()
    async with _lock:
        vectors = await run_in_threadpool(
            _model.encode, texts, prompt=prompt, batch_size=BATCH_SIZE, normalize_embeddings=True, convert_to_tensor=True,
        )
        tokens = sum(len(ids) for ids in _model.tokenizer([(prompt or "") + t for t in texts], truncation=True, max_length=MAX_SEQ_LENGTH)["input_ids"])
    if dims < full:
        vectors = torch.nn.functional.normalize(vectors[:, :dims], p=2, dim=1)
    log.info("embedded %d %s text(s), %d tokens, in %.2fs", len(texts), req.input_type, tokens, time.time() - started)
    return {
        "object": "list",
        "model": MODEL_ID,
        "data": [{"object": "embedding", "index": i, "embedding": _encode(v, req.encoding_format)} for i, v in enumerate(vectors.float().cpu().numpy())],
        "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
    }
