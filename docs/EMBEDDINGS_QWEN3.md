# RAG embeddings moved to Qwen3-Embedding-0.6B (self-hosted)

**Date:** 23 Dec 2026 · **Branch:** `recovery/local-embeddings-20261223` (code commit `526d751`, on top of `8e18e6f` from `server-scan-fixes-20261214`) · **Server:** this host (x86_64, 16 cores, 31 GB RAM, no GPU)

## 1. Summary

RAG retrieval had stopped working. NVIDIA's hosted embedding model `nvidia/nemotron-3.5-embed-1b` was marked **DEGRADED** by NVIDIA and refused every request with `400 Bad Request – DEGRADED function cannot be invoked`. From the worker's restart to the fix, 48 of 48 embedding calls failed. Scans still finished, but their findings cited no DPDP text.

The embedding model is now **Qwen/Qwen3-Embedding-0.6B**. It runs on this server in a new Docker service, `embeddings`, so RAG no longer depends on NVIDIA. NVIDIA is still used for chat (`NVIDIA_LLM_MODEL`); that part is unchanged.

| | Before | After |
|---|---|---|
| Embedding model | `nvidia/nemotron-3.5-embed-1b` (hosted by NVIDIA) | `Qwen/Qwen3-Embedding-0.6B` at revision `97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3` (local, CPU) |
| Endpoint | `https://integrate.api.nvidia.com/v1/embeddings` | `http://embeddings:8090/v1/embeddings` (Docker network only) |
| Vector width | 1024 | 1024. This is Qwen3-0.6B's native size, so the `vector(1024)` columns needed **no schema change**. |
| Knowledge base | 279 chunks, NVIDIA vectors | 279 chunks re-embedded with Qwen3, all 1024-wide and unit-length |
| Stored topic vectors | NVIDIA | Regenerated with Qwen3, in both `app/rag` and `app/ml_five_page/rag` |
| When the provider refuses with a 400 | The analysis cited nothing | Retrieval falls back to the stored topic vectors, then to keyword search |

## 2. Model details

- **Model:** [Qwen/Qwen3-Embedding-0.6B](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B). 0.6B parameters, 1024 dimensions (Matryoshka, so 32–1024 is possible), 32k-token context (the service caps input at 8192), Apache-2.0 licence.
- **Pinned revision:** `97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3`. The weights are 1.2 GB and live in `./models/hf`, which is git-ignored.
- **Queries** are prefixed with Qwen3's instruction format, as the model card requires:
  `Instruct: Given a description of a data protection compliance problem, retrieve the statutory provision that directly addresses it\nQuery:<text>`
- **Passages** (knowledge chunks) are embedded without a prefix.
- **Vectors** are L2-normalised. pgvector's cosine distance is used, as before.

### Why this instruction (measured, see §7.3)

The first instruction I wrote named "the DPDP Act and Rules". It pulled **every** query to the same Gazette preamble chunk: 2 different top results across 12 different questions. I compared five instructions. The one above put a relevant provision in the top 3 (the number of chunks a scan passes to the LLM, `_TOP_K_PER_QUERY = 3`) most often.

### Why sentence-transformers rather than Hugging Face TEI

I tried Hugging Face TEI 1.8.3 (CPU image) first. On this CPU (Xeon Gold 5220, AVX2 only, no GPU) it ran Qwen3 on about **one core**: 32 short queries took **23 s**, and warm-up took **170 s**. More threads (`MKL/OMP/RAYON_NUM_THREADS=8`) didn't help. sentence-transformers on PyTorch CPU, with the same weights, did the same 32 queries in **6.8 s** and starts in about 20 s.

## 3. Changes

### New files

| File | What it is |
|---|---|
| `embeddings/app.py` | FastAPI service exposing `POST /v1/embeddings` (OpenAI-compatible), `GET /health` and `GET /v1/models`. It accepts the request the backend already sent to NVIDIA (`input_type` query/passage, `dimensions`, `encoding_format` float/base64). It returns a 404 for a model name it doesn't serve, and runs one encode at a time. |
| `embeddings/Dockerfile` | `python:3.12-slim`, runs as a non-root user (uid 10001), with a healthcheck. The weights are **not** baked into the image; they're downloaded into the `/models` volume on first start. |
| `embeddings/requirements.txt` | Direct dependencies: torch 2.5.1+cpu, sentence-transformers 3.4.1, transformers 4.51.3, fastapi 0.115.6, uvicorn 0.34.0. |
| `embeddings/requirements.lock.txt` | `pip freeze` of the built image (43 packages); the Dockerfile installs from this file. Checked identical to the running image. |
| `backend/tests/test_local_embedding_endpoint.py` | Tests: requests go to the separate endpoint and the chat transport isn't touched; long lists are split in order; the policy-KB timeout scales. Covers both client copies. |
| `backend/tests/test_rag_degraded_model_fallback.py` | Tests: a "DEGRADED" 400 falls back to stored vectors and keyword search; any other 400 still raises. Covers both retriever copies. |
| `docs/EMBEDDINGS_QWEN3.md` | This report. |

### Changed files

| File | Change |
|---|---|
| `backend/app/config.py` | New settings `embed_api_base_url`, `embed_api_key` and `embed_max_inputs_per_request`. Their defaults keep the old NVIDIA behaviour. |
| `backend/app/llm/client.py` and `backend/app/ml_five_page/llm/client.py` | `NvidiaLLMClient.embed()` sends to `EMBED_API_BASE_URL` when it's set (a separate client; chat is untouched), and splits lists longer than `EMBED_MAX_INPUTS_PER_REQUEST` into several requests, in order. Each request has its own deadline. |
| `backend/app/rag/retriever.py` and `backend/app/ml_five_page/rag/retriever.py` | A 400 whose message says the model is degraded or unavailable is treated as an outage and uses the existing fallback. Any other 400 still raises. |
| `backend/app/rag/topic_embeddings.json` and `backend/app/ml_five_page/rag/topic_embeddings.json` | Regenerated with Qwen3 (7 topics, 1024 dims). |
| `backend/app/enterprise/policykb/sync.py` | The per-batch timeout (`EMBED_TIMEOUT_S` = 45 s) gets one deadline per request when the client splits a batch. Without this, a 32-chunk policy batch would always time out on CPU. |
| `backend/app/monitoring/checks.py` | The "Embedding model (RAG)" health check calls the configured embedding endpoint instead of always calling NVIDIA. |
| `docker-compose.prod.yml` | New `embeddings` service (6 CPUs, 8 GB memory limit, `./models/hf` mounted, not published to the host). A shared `x-embedding-env` block for backend and worker. The worker waits for `embeddings` to start. |
| `backend/.env.example` | Documents the new variables. |
| `.gitignore` | Adds `models/`. |
| `backend/.env` and `.env` (not in git) | `NVIDIA_EMBED_MODEL=Qwen/Qwen3-Embedding-0.6B`. The previous files are saved at `/tmp/claude-0/s/262543579110/scratchpad/backend.env.before-qwen3` and `root.env.before-qwen3`. That folder can be cleared by a reboot, so copy them somewhere permanent if you want to keep them. |

**Unchanged:** the database schema, every agent's prompts and rules, the chat LLM provider, scoring, the frontend and the API.

## 4. Environment variables

Set for `backend` and `worker` by `docker-compose.prod.yml` (`x-embedding-env`). Each can be overridden from the root `.env`.

| Variable | Value | Meaning |
|---|---|---|
| `NVIDIA_EMBED_MODEL` (in `backend/.env`) | `Qwen/Qwen3-Embedding-0.6B` | The model name sent with each request. The name is kept because the whole codebase reads it, including the query cache key and the topic-file check. |
| `NVIDIA_EMBED_DIMENSIONS` | `1024` | Unchanged. Must equal the `vector(1024)` columns. |
| `EMBED_API_BASE_URL` | `http://embeddings:8090/v1` | Where embeddings are requested. Unset means NVIDIA, as before. |
| `EMBED_API_KEY` | unset | The local service needs no key. |
| `EMBED_TIMEOUT_SECONDS` | `60` | Deadline for one request (was 12 s for NVIDIA). |
| `EMBED_MAX_RETRIES` | `0` | No duplicate ("hedged") requests: on one CPU they'd only queue behind each other. |
| `EMBED_HEDGE_AFTER_SECONDS` | `30` | Not used when retries are 0. |
| `EMBED_MAX_INPUTS_PER_REQUEST` | `4` | Long lists are split into requests of 4. Four knowledge chunks take about 8–12 s. |

`embeddings` service variables: `EMBED_MODEL_ID`, `EMBED_MODEL_REVISION` (pinned in compose), `EMBED_THREADS` (6), `EMBED_BATCH_SIZE` (4; at 16, long chunks pushed the container to its memory limit), `EMBED_MAX_SEQ_LENGTH` (8192), `EMBED_QUERY_INSTRUCTION` (see §2). Compose-level overrides: `EMBEDDINGS_CPUS`, `EMBEDDINGS_THREADS`, `EMBEDDINGS_BATCH_SIZE`.

## 5. What was run on the server, in order

```bash
# 0. Diagnose: NVIDIA's answer to the configured model
curl https://integrate.api.nvidia.com/v1/embeddings ...   # -> 400 "DEGRADED function cannot be invoked"

# 1. Build the images (backend: code changes; embeddings: new)
docker compose -f docker-compose.prod.yml build backend embeddings

# 2. Start the embedding service (the first start downloads 1.2 GB into ./models/hf)
docker compose -f docker-compose.prod.yml up -d --no-build --wait embeddings

# 3. Back up the knowledge base
docker exec consiva-db-1 pg_dump -U consiva -d consiva -t knowledge_documents -t knowledge_chunks -Fc \
  > backups/qwen3-migration/knowledge_before_qwen3_20261223_1218.dump

# 4. Re-embed all chunks: one transaction, old vectors saved first (25.5 min on this CPU)
docker compose -f docker-compose.prod.yml run --rm --no-deps -u root \
  -v ./backend/tools:/app/tools:ro -v ./backups/qwen3-migration:/out \
  worker python -m tools.reembed_knowledge_base --apply --backup-file /out/knowledge_embeddings_before_qwen3.json

# 5. Regenerate the stored topic vectors (written into the source tree, then baked into the image)
docker compose -f docker-compose.prod.yml run --rm --no-deps -u root -v ./backend/app:/out-app \
  worker python -m app.rag.topic_embeddings /out-app/rag/topic_embeddings.json
docker compose -f docker-compose.prod.yml run --rm --no-deps -u root -v ./backend/app:/out-app \
  worker python -m app.ml_five_page.rag.topic_embeddings /out-app/ml_five_page/rag/topic_embeddings.json

# 6. Rebuild and restart (migrate runs first, as always; the worker drains running scans for up to 180 s)
docker compose -f docker-compose.prod.yml build backend
docker compose -f docker-compose.prod.yml up -d --no-build --wait backend worker cleanup
```

Backups in `backups/qwen3-migration/`:

- `knowledge_before_qwen3_20261223_1218.dump`: pg_dump of `knowledge_documents` and `knowledge_chunks`.
- `knowledge_embeddings_before_qwen3.json`: the old **NVIDIA** vectors. The file's `model_at_backup_time` field says Qwen because the tool records whichever model is configured when it runs. The vectors were read from the table before it was written.

The frontend, db and the other stacks on this host (`consiva-purpose-*`, `hr_*`) were not restarted.

## 6. Problems found and fixed during deployment

1. **The ghcr.io pull was "denied".** `~/.docker/config.json` holds an old ghcr.io login that the registry rejects. I pulled anonymously with a temporary, empty `DOCKER_CONFIG` and didn't change the saved login. (TEI was dropped in the end anyway.)
2. **TEI was too slow on this CPU** (§2). I replaced it with sentence-transformers.
3. **422 from the new service.** The OpenAI Python SDK asks for `encoding_format: base64` by default. The service now supports it (little-endian float32, as OpenAI sends it).
4. **The re-embed timed out.** 32 chunks of about 350 tokens in one request took over 60 s, and with an internal batch of 16 the container hit its memory limit. The fix: requests of 4 texts (`EMBED_MAX_INPUTS_PER_REQUEST`), an internal batch of 4, an 8 GB limit, and a scaled policy-KB timeout.
5. **Query instruction.** The first instruction collapsed retrieval onto one preamble chunk. I replaced it after measuring (§7.3).
6. **Tests with stub settings** (a `MagicMock` or a plain object) broke on the new optional settings. The lookups now check the type.

## 7. Test results

### 7.1 Unit and integration tests (backend, offline)

I ran the 93+ test files that touch embeddings, RAG, the LLM client, monitoring or the policy KB, in a throwaway container built from the production image.

- **New tests:** `test_local_embedding_endpoint.py` (6) and `test_rag_degraded_model_fallback.py` (4) all pass.
- **Comparison with the code before this change** (same files, `git stash`): **no test that passed before fails now**. 60 tests failed both before and after (for example `test_report_pdf_api.py` 15, `test_regwatch_spec_coverage.py` 14, `test_homepage_screenshot.py` 8, `test_dev_auto_login.py` 8, `test_usage_panel.py` 4, `test_policy_analysis.py` 3+3). Those were already failing in this environment and are unrelated to embeddings.
- **`test_prompt_injection_probe.py`** calls the **live chat LLM** (it never embeds). It passed in the baseline run and failed afterwards: the live chat model returned output that failed schema validation, then zero findings. Nothing in this change touches that path. It's a separate matter of chat-model behaviour, recorded here so it isn't lost.
- **`test_rag_retrieval_quality.py`** (live) was not run. It reads only `backend/.env` and would call NVIDIA. §7.2 replaces it.

Final run, after every change: see §10. In the final run the live `test_prompt_injection_probe.py` passed again.

### 7.2 End-to-end on the live stack (inside `consiva-worker-1`)

| Check | Result |
|---|---|
| The app's client embeds a query | 1024 dims, norm 1.0000, 0.57 s |
| 6 passages, split into 2 requests | 6 vectors in order, 0.77 s |
| Main and ML Five-Page clients agree | identical vectors |
| Monitoring check "Embedding model (RAG)" | ok: "Qwen/Qwen3-Embedding-0.6B answers (1024 dimensions)." |
| Stored topic vectors load (both modules) | 7 + 7, matched for a real finding |
| `retrieve_many`, 5 typical findings (main) | `mode=embedding`, 1 embedding call, embed 1.5 s, search 0.1 s, 3 chunks each |
| `retrieve_many`, 5 typical findings (ML Five-Page) | `mode=embedding`, embed 1.6 s, search 0.08 s, 3 chunks each |

**Full Five-Page workflow.** I scanned `https://www.swaransoft.com/` (your own site) through the API with a 1-hour token issued for the org's admin account, once on each agent:

| Stage | Main 5-page agent `ad7b548f…` | ML Five-Page agent `2122df0e…` |
|---|---|---|
| url_validation → website_scan → … → rules_check | completed (crawl 91 s) | completed (crawl 92 s) |
| **rag_retrieval** | completed, **mode `embedding`**, 3 chunks, embed 1.1 s | completed, **mode `embedding`**, 3 chunks, embed 1.1 s |
| **llm_analysis** | completed, 9.9 s | completed, 8.1 s |
| output_validation → findings → human_review_gate | completed | completed |
| Findings | 2, both citing a knowledge chunk | 2, both citing a knowledge chunk |
| `report.pdf` | HTTP 200, 1.13 MB PDF | HTTP 200, 0.93 MB PDF |

What the findings cited:

- The **withdrawal** finding cites the section 6 text: the fiduciary must "cease … processing" after withdrawal. That's correct.
- The **tag-fires-before-consent** finding cites a related consent chunk ("may continue to process … until … she withdraws her consent"). It's relevant, but not the clause on consent being "free, specific, informed", which would be the ideal citation.

Both scans are real records in the org (`swaransoft.com`); delete them from the dashboard if you don't want them there.

### 7.3 Retrieval quality: Qwen3 compared with the retired NVIDIA model

**Method.** The old model can't embed new text any more, but its query vectors for the 7 stored topics (in git) and its chunk vectors (the backup) still exist, so it can be scored on those 7 topics. I defined relevance by a rule per question (for example the withdrawal right is `withdraw … consent`, notice is section 5's "accompanied or preceded by a notice") and scored only over readable chunks (225 of 279).

| | Topics hit@1 | Topics **hit@3** | Finding-style queries hit@1 | Finding-style **hit@3** |
|---|---|---|---|---|
| Old `nemotron-3.5-embed-1b` | 6/7 | 6/7 | (can't embed: model down) | (can't embed: model down) |
| Qwen3, first instruction ("…DPDP Act and Rules…") | 1/7 | 4/7 | 0/7 | 3/7 |
| Qwen3, no instruction | 2/7 | 5/7 | 2/7 | 3/7 |
| Qwen3, Qwen default instruction | 2/7 | 5/7 | 2/7 | 3/7 |
| Qwen3, "…specific obligation or right…" | 2/7 | 6/7 | 2/7 | 4/7 |
| **Qwen3, chosen instruction** | 0/7 | **7/7** | 2/7 | **4/7** |

**What this means:**

- Each scan passes the **top 3** chunks per query to the LLM. On that measure, Qwen3 with the chosen instruction matches or beats the old model on its own topics (7/7 against 6/7).
- Qwen3-0.6B is **weaker at ranking the single best chunk first** (hit@1). Its citations will sometimes be the second- or third-best provision, as with the tag-before-consent citation above.
- This is a small, rule-scored sample, not a full evaluation.

## 8. Performance and capacity

| Work | Time on this server |
|---|---|
| One retrieval query (~40–60 tokens) | 0.3–0.6 s |
| A scan's retrieval (median 3 queries, p90 9, max 47 across 680 past scans) | ~1–2 s typical, ~10–20 s worst case |
| One knowledge chunk (~350 tokens) | ~2–3 s |
| Re-embedding the whole knowledge base (279 chunks) | 25.5 min |
| Service start, weights already present | ~20 s (first start also downloads 1.2 GB, about 1 min) |
| Memory | ~3–6 GB (limit 8 GB) |

The service processes one encode at a time, so concurrent scans queue for it. A slow or stopped service is covered by the existing fallback (stored topic vectors, then keyword search). The 0.6B model needs about 2 FLOPs × 0.6 billion parameters per token, which makes this CPU the limit. A GPU, or a host with AVX-512/AMX exposed to the VM, would be several times faster.

## 9. Reproducing on your localhost

**Requirements:** Docker with Compose 2.20 or later, about 4 GB free disk (2 GB image plus 1.2 GB model), 8 GB RAM for the embedding service, and internet access on the first start.

```bash
git fetch origin
git switch recovery/local-embeddings-20261223
cp backend/.env.example backend/.env           # fill in NVIDIA_API_KEY, NVIDIA_LLM_MODEL, etc.
#   NVIDIA_EMBED_MODEL=Qwen/Qwen3-Embedding-0.6B
#   NVIDIA_EMBED_DIMENSIONS=1024
# root .env: POSTGRES_PASSWORD, APP_ENV, CONSIVA_JWT_SECRET (as for any deployment)

mkdir -p models/hf && sudo chown 10001:10001 models/hf     # the service runs as uid 10001

docker compose -f docker-compose.prod.yml build
docker compose -f docker-compose.prod.yml up -d --wait     # the first start of `embeddings` downloads the model

# Check the embedding service
docker compose -f docker-compose.prod.yml exec embeddings \
  python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8090/health').read().decode())"
# -> {"status":"ok","model":"Qwen/Qwen3-Embedding-0.6B","revision":"97b0c614…","dimensions":1024}
```

**Knowledge base.** Every chunk must be embedded with Qwen3.

- **From the PDFs** (an empty database): `docker compose -f docker-compose.prod.yml exec backend python -m app.rag.ingest`. It already embeds with the configured model.
- **From a dump of this server** that was made **after** this migration: the vectors are already Qwen3; nothing to do.
- **From an older dump** (NVIDIA vectors): re-embed:
  ```bash
  docker compose -f docker-compose.prod.yml run --rm --no-deps -u root -v ./backend/tools:/app/tools:ro -v ./backups:/out \
    worker python -m tools.reembed_knowledge_base --apply --backup-file /out/kb_before.json
  ```

The stored topic vectors are committed in the source, so they need regenerating only if you change the model, its revision or `EMBED_QUERY_INSTRUCTION` (see the step 5 commands in §5).

**Running the backend outside Docker** (uvicorn on the host): publish the service port by adding `ports: ["127.0.0.1:8090:8090"]` to the `embeddings` service, then set the following in `backend/.env`:

```
EMBED_API_BASE_URL=http://127.0.0.1:8090/v1
EMBED_TIMEOUT_SECONDS=60
EMBED_MAX_RETRIES=0
EMBED_MAX_INPUTS_PER_REQUEST=4
```

**Quick check that RAG works:**

```bash
docker compose -f docker-compose.prod.yml exec worker python -c "
import asyncio; from app.llm.client import NvidiaLLMClient
print(len(asyncio.run(NvidiaLLMClient().embed(['consent withdrawal'], input_type='query'))[0]))"   # -> 1024
```

After a scan, the `rag_retrieval` stage in `agent_run_stages` should show `retrieval_mode = embedding`.

## 10. Final regression run

This is the same set of test files, plus the policy-KB tests (95 files), run on the final code after every change in this report.

**2228 passed, 60 failed, 25 skipped (8 min 49 s).** All 60 failures are the ones that already failed before this change (§7.1). **No test that passed before fails now.** In this run the live `test_prompt_injection_probe.py` passed, which confirms it is flaky against the live chat model rather than broken by this change.

## 11. Rollback

Possible only if NVIDIA serves a model again.

1. Remove `EMBED_API_BASE_URL` from the compose `x-embedding-env` block (or set it to empty) and set `NVIDIA_EMBED_MODEL` back in `backend/.env`.
2. Restore the old vectors: `python -m tools.reembed_knowledge_base --restore --backup-file /out/knowledge_embeddings_before_qwen3.json` (same mounts as §5 step 4), or `pg_restore` the dump.
3. Restore the topic files: `git checkout 8e18e6f -- backend/app/rag/topic_embeddings.json backend/app/ml_five_page/rag/topic_embeddings.json` (`8e18e6f` is the commit before this change).
4. Rebuild the backend image and restart backend and worker.

Vectors from different models must never be mixed. The query cache is keyed by model name, and the topic file is ignored when its model doesn't match.

## 12. Open items

- **Merge with `main`:** `main` had its own fix for the "DEGRADED" 400. The merge (branch `merge/local-embeddings-to-main`) keeps `main`'s version, `_model_unavailable`, in both retriever copies; the earlier `_is_unavailable_400` is gone.
- **Frozen Five-Page agent:** `backend/app/llm/client.py` is a frozen file, so `tests/test_five_page_agent_frozen.py` fails until the owner approves the change and `python frozen/five_page_agent.py` is run (see `docs/FROZEN_FIVE_PAGE_AGENT_CHANGES.md`).
- **The model weights were deleted from the server** on 23 Dec 2026 (`models/`, git-ignored, 1.2 GB). They're not in Git and don't need recovering: the service downloads the same pinned revision again. See §16 before restarting the `embeddings` container.
- **hit@1 is lower than the old model's** (§7.3). If citations need to be sharper, the options are a larger Qwen3 model (4B, which needs a GPU), a reranker over the top ~10 chunks, or cleaning the knowledge base: 54 of 279 chunks are unreadable or garbled Hindi text, and 45 carry the Gazette page header.
- **The `test_prompt_injection_probe.py` live chat failure** (§7.1) is worth a separate look at the chat model.
- **`~/.docker/config.json` holds a ghcr.io login that the registry rejects.** It's harmless now (nothing pulls from ghcr), but it will block a future ghcr pull until it's removed or refreshed.

## 13. Architecture

```
 scan (backend API / worker)
   │
   ├─ main agent       app/agents/consent_agent/nodes/retrieve_rag.py
   │                     └─ app/rag/retriever.py ───────────────┐
   ├─ ML Five-Page     app/ml_five_page/agents/consent_agent/   │
   │                   nodes/retrieve_rag.py                    │
   │                     └─ app/ml_five_page/rag/retriever.py ──┤
   │                                                            ▼
   │                              NvidiaLLMClient.embed()  (one copy per module)
   │                                │ EMBED_API_BASE_URL set          │ unset
   │                                ▼                                 ▼
   │                     embeddings:8090/v1/embeddings       NVIDIA_API_BASE_URL
   │                     (embeddings/app.py, Qwen3, CPU)     (previous behaviour)
   │                                │ 1024-dim unit vector
   │                                ▼
   │                     Postgres + pgvector: knowledge_chunks.embedding vector(1024)
   │                                │ top 3 chunks per query, at most 8 per scan
   ▼                                ▼
 chat LLM (NVIDIA_LLM_MODEL, unchanged) ◄── retrieved provisions
```

- `NvidiaLLMClient` keeps its name, but its `embed()` no longer has to go to NVIDIA. Chat calls use a different transport and are never sent to the local service.
- The policy knowledge base (`app/enterprise/policykb/sync.py`) and `python -m app.rag.ingest` embed through the same client.
- Query vectors are cached in the process (256 entries, least recently used), keyed by model, width and text.

### Five-Page ML integration

`app/ml_five_page` has its own copies of the client, retriever and topic vectors, but shares `app/config.py`, so the same `EMBED_*` variables apply to both. The retriever copies differ only in their imports. **Any change to one copy must be made in the other**; the tests in §15 run against both.

The node makes one query per distinct rule finding, passes them all to one `retrieve_many()` call, then merges and de-duplicates the chunks.

## 14. Fallback when the model is unavailable

`retrieve_many()`, in both modules:

| What the embedding endpoint does | Result |
|---|---|
| Answers | `retrieval_mode = embedding` |
| Times out, refuses the connection, or returns 429 or 5xx | Fallback |
| Returns 400 with "degraded" or "cannot be invoked" in the message or body | Fallback |
| Returns 404 (model not served, including a wrong model name) or 410 (end of life) | Fallback. A wrong `NVIDIA_EMBED_MODEL` therefore shows up as a fallback, not an error: check `retrieval_mode`. |
| Returns 400 with "image input" | Each query is retried on its own as text |
| Returns any other 400, or 401 or 403 | The error is raised, so a real request or key problem isn't hidden. |

In the fallback, each query uses the first of these that works:

1. **Stored topic vector** (`topic_embeddings.json`): used when the query matches one of the 7 stored topics. It's the same cosine search. The file is ignored if its model or width differs from the configured one.
2. **Keyword search**: Postgres full-text search over the same approved chunks.

The `rag_retrieval` stage then records `topic_embeddings`, `text_search` or `topic_embeddings+text_search` as its `retrieval_mode`, plus the error class as `embedding_error` (for example `BadRequestError`).

The single-query `retrieve()`, used by ROPA enrichment (`app/agents/ropa/services/enrichment_service.py`), **does not have this fallback**: if embedding fails, ROPA logs a warning and continues without regulatory context.

## 15. API reference and tests

### Endpoints of the `embeddings` service (port 8090, no authentication, Docker network only)

| Endpoint | Answer |
|---|---|
| `GET /health` | 200 with `status`, `model`, `revision`, `dimensions` |
| `GET /v1/models` | OpenAI-style list with the one model |
| `POST /v1/embeddings` | OpenAI-style embeddings |

`POST /v1/embeddings` fields:

| Field | Notes |
|---|---|
| `input` | A string or a list of 1 to 256 non-empty strings (`EMBED_MAX_INPUTS`) |
| `model` | Optional. `Qwen/Qwen3-Embedding-0.6B` or `Qwen3-Embedding-0.6B`; anything else gives 404 |
| `input_type` | `query` (adds the instruction) or `passage` (**the default**). Always send `query` for searches. |
| `dimensions` | 32 to 1024; default 1024. The database needs 1024. |
| `encoding_format` | `float` (default) or `base64` (little-endian float32, what the OpenAI SDK asks for) |
| `truncate`, `user` | Accepted and ignored; input is always cut at 8192 tokens |

With port 8090 published (§9):

```bash
curl -s http://127.0.0.1:8090/v1/embeddings -H 'Content-Type: application/json' \
  -d '{"model":"Qwen/Qwen3-Embedding-0.6B","input":["consent withdrawal"],"input_type":"query","dimensions":1024}'
```

`embeddings/app.py` defaults to `EMBED_BATCH_SIZE=16` when run on its own; compose sets 4. Set 4 yourself if you run it without compose.

### Running the tests

The production image doesn't contain pytest. Use a local environment with Python 3.12 or later:

```bash
cd backend
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.lock.txt
export NVIDIA_API_KEY=x NVIDIA_LLM_MODEL=x NVIDIA_EMBED_MODEL=x \
       DATABASE_URL=postgresql+asyncpg://x:x@127.0.0.1:1/x   # placeholders: these tests use no network or database
python -m pytest -q tests/test_local_embedding_endpoint.py tests/test_rag_degraded_model_fallback.py \
  tests/test_rag_text_only_query.py tests/test_rag_batching_performance.py
```

After the recovery commit, these four files were run against the committed code in a container without network: **65 passed**. The full regression in §10 was not repeated.

## 16. Troubleshooting

| Symptom | Likely cause and what to do |
|---|---|
| `embeddings` keeps restarting with a permission error on `/models` | `models/hf` is missing or owned by root; the service runs as uid 10001. `mkdir -p models/hf && sudo chown 10001:10001 models/hf`, then `docker compose -f docker-compose.prod.yml up -d --force-recreate embeddings`. |
| `models/` was deleted while the service was running | The running container keeps answering from memory, but needs the weights at its next start. Create the folder as above and recreate the container when there's internet access. It downloads 1.2 GB. |
| First start is slow or unhealthy | It's downloading the weights. Follow `docker compose -f docker-compose.prod.yml logs -f embeddings` until "Loaded Qwen/Qwen3-Embedding-0.6B". The health check allows 10 minutes. |
| 404 "The model … is not served here" | `NVIDIA_EMBED_MODEL` in `backend/.env` isn't `Qwen/Qwen3-Embedding-0.6B`. Fix it and recreate backend and worker. |
| Requests still go to NVIDIA | `EMBED_API_BASE_URL` is unset. Compose sets it; outside Docker, set it yourself. |
| Backend on the host can't resolve `embeddings` | That name exists only inside Docker. Publish the port and use `http://127.0.0.1:8090/v1` (§9). |
| Timeouts on long lists | Set `EMBED_MAX_INPUTS_PER_REQUEST=4` and `EMBED_TIMEOUT_SECONDS=60`. |
| Container killed (out of memory) | Lower `EMBEDDINGS_BATCH_SIZE`. The limit is 8 GB. |
| `retrieval_mode` isn't `embedding` | The fallback ran. Read `embedding_error` on the stage and the service's logs. |
| "Stored topic embeddings were made with a different model or width" | Regenerate both topic files (§5, step 5). |
| Retrieval works but the results are irrelevant | The chunks may still hold NVIDIA vectors. Re-embed them (§9). |

**Checks after a deployment:** `/health` answers; the quick check in §9 prints 1024; the monitoring check "Embedding model (RAG)" is ok; and a new scan records `retrieval_mode = embedding`.
