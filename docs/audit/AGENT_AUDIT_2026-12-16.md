# Agent Audit — 2026-12-16

A full, read-only audit of every agent in the Consiva.ai backend (`backend/app`, 493 Python files, ~103,800 lines), done at the owner's request. Three parallel exploration passes covered: (1) a complete agent/subsystem inventory, (2) existing audit documentation, (3) dead-code, duplication, and cleanup candidates. This document is the single findings report; see [`README.md`](README.md) for where the historical audit documents it references now live.

A prior "audit all the agents" exercise on 2026-12-07 was read-only and produced no committed file — that work left no trace in the repo. This is the first time a full-agent audit has been written down.

**Nothing in this document has been acted on except where explicitly marked "Done" below.** Everything else is a finding or an open decision for the owner.

## Scope and rules this audit respected

- `backend/frozen/five_page_agent.py` and everything it fingerprints (`app/scanner`, `app/scoring`, `app/rules`, `app/policy`, `app/llm`, `app/rag`, four named `app/services/*.py` files) — read-only, no changes proposed or made.
- Enterprise (`app/enterprise`) and the ML Five-Page clone (`app/ml_five_page`) — read-only; any change needs its own explicit owner go-ahead.
- No API route, request/response format, or scoring/business-logic change is proposed here.

---

## 1. Agent inventory

The authoritative map of what's live is `backend/app/api/v1/router.py`'s single `api_router`, which every route (including Enterprise and ML Five-Page) mounts onto, so org-scoping/RLS applies uniformly.

| Prefix | Module | Agent |
|---|---|---|
| `/api/v1/consent/scans`, `/api/v1/consent/websites` | `routes/consent_scans.py`, `routes/websites.py` | Agent 1 console API |
| `/api/v1/consent-agent` | `routes/consent_agent.py` | Agent 1 integration API |
| `/api/v1/ropa` | `routes/ropa.py` | Agent 2 |
| `/api/v1/dsr` | `routes/dsr.py` | Agent 3 |
| `/api/v1/incidents` | `routes/incidents.py` | Agent 4 |
| `/api/v1/breach-detection` | `routes/breach_detection.py` | Agent 4b |
| `/api/v1/regwatch` | `routes/regwatch.py` | Agent 5 |
| `/api/v1/enterprise/*` | `enterprise/router.py` | Enterprise scanner |
| `/api/v1/ml-five-page/scans`, `/api/v1/ml-five-page-agent` | `ml_five_page/router.py` | ML Five-Page clone |
| `/api/v1/system`, `/api/v1/auth`, `/api/v1/dev`, monitoring | `routes/system.py`, `routes/auth.py`, `routes/dev.py`, `monitoring/api.py` | Platform |

### Agent 1 — Consent/Privacy-Policy Scan Agent ("5-page agent") — **FROZEN**
Crawls up to 5 pages of a site, detects consent/cookie/tracker behavior, scores DPDP readiness, produces findings and a PDF report. LangGraph orchestration in `app/agents/consent_agent/` (13 files / 1,266 lines). Frozen core: `app/scanner` (30/6,793), `app/scoring` (11/5,030), `app/rules` (6/1,316), `app/policy` (3/898), `app/llm` (7/1,986), `app/rag` (10/860), plus 4 named `app/services/*.py` files — fingerprinted by `backend/frozen/five_page_agent.py` and enforced by `tests/test_five_page_agent_frozen.py`. Reused read-only by Enterprise (crawl/security helpers) and by Agents 2/4/5 (`app.rag`/`app.llm`).

### Agent 2 — ROPA / Data Discovery (`app/agents/ropa`, 27 files / 4,285 lines)
Connects to a customer data source, discovers personal-data flows, builds Records of Processing Activities. Orchestrated via `app/services/ropa_run_service.py`; job types `ropa_discovery`, `ropa_evidence_analysis`.

### Agent 3 — DSR Fulfillment (`app/agents/dsr`, 30 files / 7,074 lines — largest single agent)
Data-subject-request intake, identity verification, planning, execution across connectors, approvals, nominee/representation handling. Shares the `audit_logs` table and a `transition()` state-machine pattern with Agent 4. Orchestrated via `app/services/dsr_run_service.py`; job types `dsr_search`, `dsr_execute`.

### Agent 4 — Breach Response (`app/agents/breach`, excl. `detection/`) + Agent 4b — Breach Detection
Incident intake, classification, DPDP §8/§9/§32/§42 state transitions, evidence redaction, response/communication/investigation/SLA. Combined with Detection, 24 files / 5,730 lines. Breach Detection (newer) ingests activity events, detects/scores/correlates/alerts, and hands an alert to Agent 4 only on an explicit human "Open incident" click — calling Agent 4's own service functions rather than duplicating its logic. Orchestrated via `app/services/incident_run_service.py`.

### Agent 5 — Regulatory Watch (`app/agents/regwatch`, 18 files / 3,758 lines)
Monitors approved regulatory sources only (hard-gated to source rows, never caller URLs), assesses impact against RoPA records and existing findings. Orchestrated via `app/services/regwatch_run_service.py`.

### Enterprise Scanner (`app/enterprise`, 13 subpackages, ~15,500 lines)
Explicitly "a separate product" — the whole router 404s when `ENTERPRISE_ENABLED` is false. Full-site crawl (reusing Agent 1's robots/sitemap readers read-only), its own evidence store, consent testing, TLS probes, LLM-assisted policy/form analysis, a policy knowledge base, and an independent PDF report pipeline. See **Finding 5** below for its two coexisting scoring engines.

### ML Five-Page Scan (`app/ml_five_page`, 122 files / 24,995 lines)
Self-described as "a separate copy of the 5-page Privacy Policy Scan Agent, for ML work," built by an import-rewriting copy of the frozen agent. Shares config, DB tables, auth, and job queue with the original; its jobs carry `mlfive_*` job types and its routes a different prefix, so both systems run concurrently without colliding. See **Finding 7**.

### `app/ml` — Phase 2 ML stub (4 files / 71 lines)
Explicitly marked not yet active (`classifier.py`, `model_registry.py`, `features.py` all state this in their own docstrings). Intentional placeholder, not dead code.

### Shared platform layer
`app/jobs/worker.py` is the de facto integration map — one polling process dispatching every agent's job types by string match. `app/services/*_run_service.py` (one per Agent 2–5) is the deliberate seam between platform plumbing and each agent's own logic. `app/llm`, `app/rag` are the shared LLM/retrieval layer, independently forked inside `app/ml_five_page`.

---

## 2. Findings

Each finding is tagged **Confirmed** (verified safe, needs only owner sign-off to execute), **Decision needed** (a real choice, not a cleanup call), or **Flag only** (worth knowing, no action proposed).

### Finding 1 — Orphaned "Action Module" trio — **Confirmed**
`app/services/action_service.py`, `app/db/repositories/action_repository.py`, `app/services/notification_service.py` (the generic one — not `app/agents/dsr/services/notification_service.py`, which is live and unrelated). Zero callers anywhere in `app/` or `tests/`. The route that exposed this (`backend/app/api/v1/routes/actions.py`) was deleted in commit `1d6534d` ("new changes", 2026-11-17), leaving the service and repository behind as dead weight. Per-agent replacements (`DsrAction`, `IncidentAction`, `RegWatchAction`) already cover this need; the generic `Action` model is now constructed nowhere. A stale docstring in `app/services/monitoring_service.py:126` still describes the removed flow.
**Before removing:** confirm the `actions` DB table/model isn't needed for historical rows, and that no frontend code still calls the old `/actions` endpoints (frontend was out of scope for this pass).

### Finding 2 — Ghost directories with no source — **Confirmed**
`app/childsafety/`, `app/sdf_verification/`, `app/penalty_verification/` contain only stale compiled `.pyc` files — no `.py` source, not tracked by git, zero references anywhere in code or docs. Their names (child safety, self-declaration-form verification, penalty verification) suggest abandoned feature prototypes. Possibly relevant: `app/scanner/page_signals.py` has `child_directed_signal`/`merge_child_surface` helpers that may be the surviving, renamed form of the childsafety idea — worth asking the owner before deleting, in case this was deliberately rebuilt elsewhere under a new name rather than abandoned.

### Finding 3 — Orphaned config flag — **Confirmed**
`app/config.py` → `supabase_service_role_key`. Its own neighboring comment says it "can be deleted outright once every user has a local account." Zero reads anywhere outside its own definition (unlike `supabase_url`/`supabase_jwt_secret`, which are read in `app/core/security.py`'s dual-auth path and must stay).

### Finding 4 — Committed scratch artifacts — **Confirmed**
- `pf_tmp.html` (586 KB, repo root) — a full rendered marketing homepage dump, committed with message "sssss".
- `fails.txt` (11 KB, repo root) — a pasted frontend vitest failure log, committed with message "nn".
- `consiva_full_database.sql` exists in **both** repo root and `backend/`, with different content from the same day, neither referenced by any script or doc. The real schema history is the 70 files in `backend/migrations/` (through `0070_breach_detection.sql`).

### Finding 5 — Enterprise runs two live scoring engines — **Decision needed**
`app/enterprise/scoring` (Method 2, 51 parameters, approved 2026-11-19) and `app/enterprise/method3` (Method 3.0.x, 96 parameters, approved 2026-11-20, one day later) both run inside the same `pipeline.py` — legacy `score()` AND `method3.run_safe(...)`. `findings.py` still reads the Method-2 catalogue even though Method 3 also runs and has its own separate report generator in `report/service.py`. This is an active dual-write state, not simple deprecation — it needs an explicit "which is authoritative" answer from the owner before any code changes.

### Finding 6 — `app/enterprise/retention.py` looks superseded — **Decision needed**
Fine-grained purge (`purge_scan`, `purge_expired`, 24h-grace model) is migration-backed (`0060_enterprise_retention.sql` names this file directly) but is never called from any API route, worker job, or scheduler — only from a manual ops script (`backend/tools/retention_integration.py`). `app/cleanup/core.py` independently does a coarser whole-scan-deletion job, writing the same `ent_scans` columns. Looks like `app/cleanup` superseded this finer-grained model, but confirm before retiring in case the 24h-grace behavior is still wanted.

### Finding 7 — ML Five-Page duplication — **Flag only, no action proposed**
~80% of `app/ml_five_page` (45 of 113 compared file pairs) is byte-identical or differs only by import-path rewrite; the rest (21 pairs) has genuine, intentional divergence — an ML shadow-mode (`ML_FIVE_PAGE_POLICY_MODE` env switch with `shadow.compare(...)`) and deliberately renamed job types/route prefixes so both systems share one job queue without colliding. De-duplicating this mechanically would risk the frozen-agent isolation it exists to preserve, and is out of scope for a cleanup pass. Recommendation: leave as-is; revisit only as part of a deliberate product decision to converge the two pipelines.

### Finding 8 — ROPA as a de-facto shared library — **Decision needed (future ticket, not this pass)**
`app/agents/dsr` and `app/agents/breach` import directly from `app.agents.ropa.rules.personal_data_rules` and `app.agents.ropa.connectors.factory` (Fernet credential handling) — one-directional, no cycle, and clearly documented in the importing modules' own docstrings (not accidental). Still, it means ROPA's internals are a shared dependency for three agents while living inside ROPA's own folder. Recommend a future ticket to promote `personal_data_rules` and the credential factory to a neutral shared location (e.g. `app/services/` or `app/core/`) — not done in this pass since it touches three agents' import paths.

### Finding 9 — `consiva-ropa-adapter-v1.0.0.zip` — **Decision needed**
Tracked binary at repo root. Unclear whether it's a release deliverable (should move to a Releases location) or a stray build output. Needs the owner to say which.

### Finding 10 — Two unwired ml_five_page health-check files — **Decision needed**
`app/ml_five_page/lookup/health.py` and `app/ml_five_page/rag/health.py` duplicate the main app's health-check functions but are never called from `app/main.py`'s lifespan (only the originals are). Could be an intentional future hook for an ml_five_page-specific startup check, or copy-paste leftovers — ask before removing.

### Finding 11 — Previously-fixed shared-constant bug, now a reminder — **Flag only**
`app/agents/regwatch/services/assessment_service.py` (lines 61–72) documents a prior bug: a hardcoded RAG distance cutoff (0.55) silently discarded every retrieval against the live corpus (real distances ran ~0.635+), making a "grounded interpretation" path dead code while looking like an honest no-match. Already fixed by reading the shared `settings.rag_max_distance` — "the SAME value Agents 1 and 4 retrieve with." Flagged because it shows shared constants across agents can drift silently; worth a periodic check that `app.llm`/`app.rag` config values stay consistent across Agents 1/4/5 and Enterprise's read-only reuse of them.

### Other notes (no action)
- No TODO/FIXME/HACK/XXX markers exist anywhere in `app/` — this codebase doesn't use marker-comments for debt tracking. The ~95 "legacy"/"superseded" hits found are almost entirely real domain vocabulary (lifecycle status values like `NOMINATION_SUPERSEDED`), not stale code — two genuine ones (`app/core/security.py`'s dual Supabase auth path, `app/agents/dsr/services/identity_service.py`'s `_legacy_hash()`) are both self-documented, deliberate transition states, not something to clean up now.
- `backend/migrations/` (70 files) has no duplicate or orphaned migrations.
- No circular dependency exists between any two agents — all cross-agent imports found are one-directional (Finding 8).

---

## 3. Decisions needed (summary)

Nothing below has been acted on. Each needs an explicit answer before any code changes:

1. Enterprise: is Method 3 (96-param) now the sole authoritative scoring engine, or does Method 2 still need to run? (Finding 5)
2. Is `app/enterprise/retention.py`'s fine-grained purge still wanted, or fully superseded by `app/cleanup`? (Finding 6)
3. Should ROPA's shared rules/connector code be promoted to a neutral location? (Finding 8 — proposed as a future ticket, not urgent)
4. What is `consiva-ropa-adapter-v1.0.0.zip` — release artifact or stray build output? (Finding 9)
5. Are the two unwired ml_five_page health-check files an intentional future hook? (Finding 10)

## 4. Confirmed-safe cleanup — pending per-item owner sign-off

Findings 1–4 are verified safe to remove, but nothing will be deleted without the owner confirming each group first, per this project's standing rule. See the plan this audit was executed under for the exact file list.
