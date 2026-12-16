# Enterprise Agent — Technical Documentation

**Purpose of this document**: a complete, as-read (not assumed) technical reference for the Enterprise Agent as it exists in this repository, written to be compared line-by-line against the copy maintained in Japesh's repository (`consiva-enterprise-agent`). Everything below was produced by reading the actual source files on 2026-12-16 — nothing is inferred from naming alone unless explicitly marked "not confirmed" or "inferred."

**Scope boundary**: the Enterprise Agent is `backend/app/enterprise/` (86 `.py` files) plus its two cross-cutting touch points: the shared job worker (`app/jobs/worker.py`, dispatch only) and its one direct SQL read of the Five-Page Agent's tables (`app/enterprise/api/dashboard.py`). The **Five-Page Agent** (`backend/frozen/five_page_agent.py` and everything it fingerprints: `app/scanner`, `app/rules`, `app/policy`, `app/llm`, `app/rag`, `app/scoring`, and four named `app/services/*.py` files) is a **separate, frozen implementation** — its internals are out of scope here and are only referenced where the Enterprise Agent imports from it (see §11, Cross-Agent Dependencies). No Five-Page Agent code was read, modified, or documented beyond the exact names Enterprise imports.

**Strict constraints honored while producing this document**: no application code was modified, created, or deleted; no refactor or optimization was performed; nothing was invented — every function/class/table/parameter listed below was read directly from source; this is the only deliverable produced (no side-effect files).

---

## Table of Contents

1. [Architecture Overview](#1-architecture-overview)
2. [Complete File Inventory](#2-complete-file-inventory)
3. [API Mounting](#3-api-mounting)
4. [End-to-End Execution Flow](#4-end-to-end-execution-flow)
5. [Crawling, URL Discovery and Page Inspection](#5-crawling-url-discovery-and-page-inspection)
6. [Consent, Cookie and Evidence Mechanisms](#6-consent-cookie-and-evidence-mechanisms)
7. [Document Processing (PDF/DOCX/OCR)](#7-document-processing-pdfdocxocr)
8. [AI/LLM Text-Analysis Pipeline](#8-aillm-text-analysis-pipeline)
9. [Scoring — Method 2 (51 parameters)](#9-scoring--method-2-51-parameters)
10. [Scoring — Method 3 (96 parameters)](#10-scoring--method-3-96-parameters)
11. [Policy Knowledge Base](#11-policy-knowledge-base)
12. [Report Generation](#12-report-generation)
13. [Database Schema](#13-database-schema)
14. [API Reference](#14-api-reference)
15. [Configuration / Environment Variables](#15-configuration--environment-variables)
16. [Background Jobs, Scheduling and Error Handling](#16-background-jobs-scheduling-and-error-handling)
17. [Retention](#17-retention)
18. [Tests and Coverage](#18-tests-and-coverage)
19. [Cross-Agent and Cross-Module Dependencies](#19-cross-agent-and-cross-module-dependencies)
20. [Future Separation Plan — What Needs Careful Handling](#20-future-separation-plan--what-needs-careful-handling)
21. [Known Limitations / Gaps (observed, not speculated)](#21-known-limitations--gaps-observed-not-speculated)

---

## 1. Architecture Overview

The Enterprise Agent is a **full-site** DPDP compliance scanner — a separate product from the "Five-Page Agent" (which inspects a fixed small set of pages). It crawls an entire website (bounded by configurable limits), inspects every reachable page and linked document, runs two **parallel, independent scoring engines** against the evidence, and renders a PDF report.

```mermaid
flowchart TD
    A["POST /scans\n(create_scan)"] --> B["enqueue job_type=enterprise_scan"]
    B --> C["app/jobs/worker.py\ndispatches to\napp.enterprise.jobs.run_enterprise_scan"]
    C --> D["crawl/runner.py :: run()\n(crawl the site)"]
    D --> E["pipeline.py :: run_analysis_phase()\n(assess + score)"]
    E --> F["report/service.py :: generate_report()"]
    F --> G["ent_reports row\n(PDF + status)"]
```

High-level responsibilities, by top-level module:

| Module | Role |
|---|---|
| `router.py` | Single mount point, aggregates 4 API sub-routers |
| `scans.py` | `EntScan` lifecycle state machine (queued→running→completed/failed/cancelled, resume) |
| `pipeline.py` | Post-crawl orchestration: rule assessors → optional LLM text analysis → policy-KB sync → Method-2 scoring/findings → Method-3 scoring → final status |
| `jobs.py` | The one async entry point the worker calls: crawl → analyze → report |
| `models.py` | SQLAlchemy ORM for all `ent_*` tables |
| `store.py` | Persistence for assessments/scores/findings/audit (Method 2) |
| `cache.py` | Generic in-process TTL cache utility |
| `config.py` | `EnterpriseSettings` (env-prefixed `ENTERPRISE_*`) |
| `errors.py` | 6 HTTP-mapped exception classes |
| `changes.py` | Diffs two scans of the same domain |
| `coverage.py` | Computes "how complete is this scan" declaration |
| `crawl/` | URL discovery, crawling, page inspection (13 files) |
| `consent/` | Browser-driven consent-banner test suite (1 file) |
| `assess/` | Deterministic rule-based assessors: consent + technical/security (5 files) |
| `evidence/` | Evidence (DB-row) storage with dedup (1 file) |
| `security/` | TLS/certificate probing (1 file) |
| `documents/` | PDF/DOCX fetch, extraction, OCR (4 files) |
| `analysis/` | LLM-assisted text-analysis pipeline (11 files) |
| `scoring/` | Method 2: 51-parameter catalogue + engine (2 files) |
| `method3/` | Method 3: 96-parameter catalogue + engine (6 files) |
| `findings.py` | Builds human-readable findings — **Method 2 only** |
| `registry/` | Legal-provision commencement-date registry (2 files) |
| `policykb/` | Enterprise's own policy-text RAG implementation (5 files) |
| `report/` | Report data assembly + HTML/PDF rendering, both methods (5 files) |
| `retention.py` | A fine-grained purge policy — **not wired into production** (see §17) |
| `api/` | FastAPI routers: dashboard, scans, results, policy_kb, schemas (6 files) |

---

## 2. Complete File Inventory

All 86 `.py` files under `app/enterprise/`, grouped by subpackage:

```
app/enterprise/
├── __init__.py
├── analysis/            (LLM text-analysis pipeline — §8)
│   ├── __init__.py  (docstring only)
│   ├── chunking.py       — verbatim-lossless text chunker
│   ├── consolidate.py    — Level 2-4 judgments, cross-page consolidation, ~36 parameter rules
│   ├── constants.py      — tunables only (chunk size, concurrency, retries, timeouts)
│   ├── embedded.py       — detects a policy nested as a section inside another page
│   ├── extract.py        — Level-1 LLM fact extraction + verbatim-quote verification
│   ├── llm.py            — thin wrapper over the shared app.llm.client
│   ├── pages.py          — deterministic page-category classifier (+ 1 LLM fallback question)
│   ├── pipeline.py       — run_text_analysis() orchestrator
│   ├── repo.py           — DB read/write repository (SqlRepo)
│   ├── sources.py        — groups raw evidence rows into Loaded/Page structures
│   └── textrules.py      — deterministic rule helpers (language, duration, readability, vendor-naming)
├── api/                 (FastAPI routers — §14)
│   ├── __init__.py  (empty)
│   ├── dashboard.py
│   ├── policy_kb.py
│   ├── results.py
│   ├── scans.py
│   └── schemas.py
├── assess/              (deterministic rule assessors — §6)
│   ├── __init__.py  (docstring only)
│   ├── classify.py       — cookie classifier adapter (wraps app.rules.consent_rules)
│   ├── consent.py        — C4,C5,C6,C7,C8,C10,C11 assessment logic
│   ├── loader.py         — loads stored evidence, feeds the two assessors
│   └── technical.py      — TS1-TS6 assessment logic
├── cache.py             — generic TTLCache
├── changes.py           — scan-to-scan diff
├── config.py            — EnterpriseSettings — §15
├── consent/
│   ├── __init__.py  (docstring only)
│   └── run.py            — the only file that drives the real browser for consent tests
├── coverage.py          — coverage_declaration()
├── crawl/               (crawling — §5)
│   ├── __init__.py  (empty)
│   ├── discovery.py      — seeding the frontier (homepage, sitemap)
│   ├── frontier.py       — DB-backed URL queue
│   ├── guard.py          — browser-level host guard (route interception)
│   ├── host.py           — pure host-scope rules
│   ├── inspect.py        — deep per-page inspection (reuses Five-Page sequence)
│   ├── limits.py         — memory/runtime guard
│   ├── page_inspect.py   — cookie/network/form/DOM evidence extraction
│   ├── redirects.py      — pre-navigation redirect resolution
│   ├── renderer.py       — standalone Chromium render+inspect helper
│   ├── runner.py         — the crawl orchestrator (950 lines)
│   ├── scope.py          — pure URL classification/priority
│   └── slug_triage.py    — LLM-based URL-path triage
├── documents/           (§7)
│   ├── __init__.py  (empty)
│   ├── extract.py        — read+OCR orchestration
│   ├── fetch.py           — document download (Playwright)
│   ├── ocr.py             — Tesseract OCR driver
│   └── readers.py         — PDF (pypdf) / DOCX (zip+lxml) readers
├── errors.py            — 6 exception classes
├── evidence/
│   ├── __init__.py  (empty)
│   └── store.py           — evidence persistence + dedup (§6)
├── findings.py          — Method-2-only findings builder
├── jobs.py              — run_enterprise_scan() worker entry point
├── method3/             (§10)
│   ├── __init__.py  (docstring only)
│   ├── assess.py          — 1568 lines, all 96 parameters' rule logic
│   ├── catalogue.py       — the 96-parameter catalogue, v3.0.1
│   ├── context.py         — M3Context assembly (reuses Method-2 evidence/facts)
│   ├── engine.py          — pure weight-based scoring engine
│   ├── service.py         — calculate/save/latest/run_safe orchestration
│   └── site_category.py   — deterministic site-category detector
├── models.py            — all ent_* ORM classes — §13
├── pipeline.py          — run_analysis_phase() — §4
├── policykb/             (§11)
│   ├── __init__.py  (empty)
│   ├── history.py          — version diff, consistency checks, affected-parameters map
│   ├── metrics.py          — dashboard metrics (read-only)
│   ├── retrieve.py         — hybrid keyword+vector search (RRF fusion)
│   ├── sections.py         — HTML→structured-section cleaning + chunking
│   └── sync.py             — keeps the KB in step with each finished scan
├── registry/
│   ├── __init__.py  (empty)
│   ├── applicability.py    — commencement-date effectiveness logic only
│   └── loader.py           — loads a static JSON seed into the DB, draft→approved workflow
├── report/               (§12)
│   ├── __init__.py  (docstring only)
│   ├── data.py             — Method-2 data assembly (gather/assemble)
│   ├── html.py             — Method-2 HTML renderer (705 lines)
│   ├── method3.py          — Method-3's own independent gather+render (703 lines)
│   ├── pdf.py              — headless-Chromium HTML→PDF printing
│   └── service.py          — generate_report() entry point, method selection
├── retention.py          — fine-grained purge policy — §17 (confirmed NOT wired into production)
├── router.py            — APIRouter aggregator
├── scans.py             — EntScan state machine
├── scoring/              (§9)
│   ├── __init__.py  (docstring only)
│   ├── catalogue.py        — the 51-parameter catalogue, v2.0.0
│   └── engine.py           — pure points-based scoring engine
├── security/
│   ├── __init__.py  (docstring only)
│   └── tls.py              — certificate/TLS-version probing
└── store.py              — Method-2 persistence (assessments/scores/findings/audit)
```

Confirmed-empty or docstring-only files (no logic): `api/__init__.py`, `crawl/__init__.py`, `documents/__init__.py`, `evidence/__init__.py`, `registry/__init__.py`, `policykb/__init__.py` (all 0 bytes); `assess/__init__.py`, `consent/__init__.py`, `security/__init__.py`, `scoring/__init__.py`, `method3/__init__.py`, `report/__init__.py`, `analysis/__init__.py` (one-line module docstring only, no code/symbols).

---

## 3. API Mounting

- `app/enterprise/router.py`: `router = APIRouter(prefix="/api/v1/enterprise")`, includes (in order) `dashboard.router`, `scans.router`, `results.router`, `policy_kb.router`.
- Registered in `app/api/v1/router.py:17,47` (`from app.enterprise.router import router as enterprise_router` / `api_router.include_router(enterprise_router)`), alongside auth/consent_scans/ropa/dsr/incidents/regwatch/monitoring/ml_five_page/breach_detection routers.
- `api_router` is mounted in `app/main.py:13,40`.
- **Important overlap**: `app/enterprise/api/results.py` and `app/enterprise/api/scans.py` both declare `APIRouter(prefix="/scans")` — they are two separate routers sharing the identical mount point `/api/v1/enterprise/scans`, merged by FastAPI. Route ownership splits across the two files under one path prefix.
- Every route is gated by `_require_enabled()` (each API file's own copy), raising 404 `EnterpriseDisabled` when `get_enterprise_settings().enabled` is `False` — the entire product is invisible on a disabled deployment.
- All data access is org-scoped to `uuid.UUID(user.org_id)`; cross-org ids resolve to 404.

---

## 4. End-to-End Execution Flow

```mermaid
sequenceDiagram
    participant Client
    participant API as api/scans.py
    participant Queue as app.jobs.queue
    participant Worker as app/jobs/worker.py
    participant Runner as crawl/runner.py
    participant Pipeline as pipeline.py
    participant M3 as method3/service.py
    participant Report as report/service.py

    Client->>API: POST /scans {website_url, authorized}
    API->>Queue: enqueue(job_type="enterprise_scan")
    Worker->>Worker: dequeue_batch (FOR UPDATE SKIP LOCKED)
    Worker->>Runner: run_enterprise_scan() -> runner.run(scan_id, org_id)
    Runner->>Runner: Phase 1: discover whole URL inventory
    Runner->>Runner: Phase 2: homepage deep-inspect + consent-test suite
    Runner->>Runner: Phase 2b: privacy-policy pages text-analysis
    Runner->>Runner: Phase 3: main crawl loop (one URL at a time)
    Runner->>Pipeline: run_analysis_phase(scan_id, org_id)
    Pipeline->>Pipeline: rule assessors (consent + technical)
    Pipeline->>Pipeline: optional LLM text analysis (if module present)
    Pipeline->>Pipeline: policy-KB sync
    Pipeline->>Pipeline: recalculate() -> Method-2 score + findings
    Pipeline->>M3: method3.service.run_safe() -> Method-3 score (fail-soft)
    Pipeline->>Pipeline: set final analysis_status
    Worker->>Report: generate_report(scan_id)
    Report->>Report: Method 3 (default) or Method 2 (legacy) render -> PDF
    Report-->>Client: GET /scans/{id}/report.pdf
```

### 4.1 Scan lifecycle (`scans.py`)

States: `queued → running → completed|failed|cancelled` (`TRANSITIONS` dict, `scans.py:19-25`). Two special resume paths:
- `reopen_blocked()` — a scan stopped by bot-blocking goes back to `queued`.
- `reopen_limit_stopped()` — a scan stopped by `time_limit`/`memory_limit` goes back to `queued` (a `url_limit` stop is deliberately **not** resumable — it would immediately re-stop).

### 4.2 `jobs.py::run_enterprise_scan(payload)` — the worker entry point

1. `runner.run(scan_id, org_id)` — crawl.
2. If not completed, and not (blocked with at least some pages done) → stop here (no analysis/report).
3. `pipeline.run_analysis_phase(scan_id, org_id)`.
4. If analysis ended `completed` or `partial` → `report.service.generate_report(scan_id)`; report failure is logged and swallowed — it never undoes the scan's own status.

### 4.3 `pipeline.py::run_analysis_phase()` — the analysis orchestrator

Each sub-phase is **individually try/excepted**; a failure in one does not abort the rest. The scan ends `partial` rather than `failed` unless every phase failed:

1. Set `analysis_status=running` + audit row.
2. `run_rule_assessors()` — deterministic consent + technical assessments (own session/commit).
3. Optional `_text_analysis()` — LLM-assisted analysis (`analysis.pipeline.run_text_analysis`); gracefully absent on `ImportError`. Wrapped by `_HoldFinalStatus` so the scan isn't marked finished until Method 3 also runs.
4. `_sync_policy_kb()` — policy-KB sync if `policy_kb_enabled`; failure is logged + audited, never fatal.
5. `apply_crawl_completeness_guard()` — if N1 ("no privacy notice found") is NOT_MET but the crawl was incomplete, downgrades it to NOT_ASSESSED (never reports "no notice" on an incomplete crawl).
6. `recalculate()` — Method-2 scoring (`scoring.engine.score`) + findings rebuild + audit.
7. `app.enterprise.method3.service.run_safe()` — Method-3 scoring; any failure here is logged/recorded/audited but **never** touches the scan's status or the Method-2 result (Method 3 is an overlay that can fail-soft).
8. Compute final status (`completed`/`partial`/`failed`) from the accumulated `problems` list.
9. `set_analysis_status()` + audit.
10. `app.cleanup.core.after_scan()` — the actual post-scan data-retention hook (see §17 — **not** `app/enterprise/retention.py`).

---

## 5. Crawling, URL Discovery and Page Inspection

### 5.1 Overview

Crawling is **strictly sequential within one worker** ("one URL at a time" — explicit code comment and design decision). The `concurrency` scan option exists but is never used to parallelize page inspection. Multiple *workers* (separate processes) can safely share one scan's frontier via `SELECT ... FOR UPDATE SKIP LOCKED`.

### 5.2 Four-phase crawl (`crawl/runner.py::run()`)

```mermaid
flowchart TD
    Start([run scan]) --> Launch[Launch Chromium\n+ host_guard route]
    Launch --> Robots[Read robots.txt]
    Robots --> Seed{Frontier empty?}
    Seed -->|yes| SeedIt[seed(): homepage depth0\n+ sitemap URLs depth1]
    Seed -->|no, resuming| Reclaim[reclaim_stale rows]
    SeedIt --> P1
    Reclaim --> P1
    P1[Phase 1: _discover_inventory\nBFS link discovery, shallow visits only] --> Triage[slug_triage: LLM re-prioritizes\nmissed policy-looking URLs]
    Triage --> P2[Phase 2: claim depth-0 homepage\ndeep_inspect + consent test suite]
    P2 --> P2b[Phase 2b: privacy-policy pages\ntext-analysis run early]
    P2b --> P3{Frontier has\npending rows?}
    P3 -->|yes| Claim[claim_next: ORDER BY priority,depth,discovered_at\nFOR UPDATE SKIP LOCKED, limit 1]
    Claim --> Process[_process: deep_inspect or\ndocument fetch+extract]
    Process --> Store[persist evidence,\nmark_done / mark_failed / mark_excluded]
    Store --> P3
    P3 -->|no, or blocked/limit| Recheck[_keep_preconsent_recheck:\nclean re-load of pre-consent trackers]
    Recheck --> Finish[_finish: completed/failed/cancelled\n+ stop_reason]
```

1. **Phase 1 — `_discover_inventory()`**: BFS over the whole site, shallow "link-only" visits (not full inspection), applying robots.txt, rate-limiting, pre-navigation redirect checks, and the blocking-detection rule, before any deep inspection happens. Marked complete via an `url_discovery_completed` audit event (so a resumed scan skips it).
2. **LLM slug triage** (`slug_triage.py`): after Phase 1, asks an LLM to flag URL *paths* (never content) that are probably policy/terms/grievance pages, raising their crawl priority. Priority-adjustment only — it never adds new URLs or trusts a classification until the page is actually read.
3. **Phase 2 — homepage + consent**: the homepage (depth 0) is claimed ahead of all priority rules (`frontier.claim_seed`), deep-inspected, then the full 6-test consent-banner suite runs on it (and a few of its first linked pages) in its own dedicated step, one session at a time, before any other page opens.
4. **Phase 2b — privacy-policy review**: once every priority-0 (privacy-policy-looking) row reaches `done`, the LLM text-analysis pipeline runs specifically on those pages early, before the rest of the crawl continues.
5. **Phase 3 — main loop**: repeatedly claims exactly one pending row (`claim_next`, priority → depth → discovery order), processes it (`_process`), persists evidence, until the frontier is exhausted or a limit/block stop fires.
6. **Post-loop — pre-consent recheck**: pages that fired analytics/ads trackers *before* any consent choice get one clean re-load (in a fresh, never-consented context) to distinguish "fires once" from "fires every load" — feeds Method-3 evidence specifically.
7. **Finish**: `completed`/`failed`/`cancelled`, with an explicit `stop_reason` (`memory_limit`, `time_limit`, `url_limit`, a block kind, or none); any still-pending URLs are marked "not inspected: `<reason>`".

### 5.3 URL discovery sources (merged into one `ent_frontier` queue)

| Source | Mechanism | Depth assigned |
|---|---|---|
| Seed | the submitted homepage itself | 0 |
| Sitemap | `app.scanner.sitemap.discover_sitemap_urls` (shared, unchanged) | 1 |
| Link | every page's extracted `<a>` links (`renderer.py::_links`) | parent depth + 1 |
| Redirect | a same-host redirect target not already known | — |
| Slug/LLM triage | re-prioritizes, never adds new URLs | n/a |

A URL's full `discovery_sources` array accumulates every source that pointed to it (no duplicate rows).

### 5.4 Prioritization (`scope.py::legal_priority`, enforced by `ORDER BY priority, depth, discovered_at`)

- **0** — privacy-policy-looking path (regex match: privacy/data-protection/dpdp/personal-data)
- **1** — other legal-looking path (cookie/terms/policy/policies/grievance/dpo/legal/contact/redress/consent)
- **2** — everything else, **including** anything that also matches an article/blog/news/press/insights pattern (an article mentioning the law is never treated as the policy itself)
- The homepage is special-cased above all rules.

### 5.5 Scope / host-boundary enforcement — three independent layers

The Enterprise scanner's host rule is **narrower than the Five-Page Agent's**: it is **exact-host only** (owner's explicit 19 Nov 2026 requirement) — `www.example.com` and `example.com` are two *different* hosts, one scanned, one excluded. The Five-Page Agent instead scans the whole registered domain. This difference is intentional and documented in `scope.py`'s own docstring.

1. **Browser route level** (`guard.py::host_guard`) — aborts any top-level navigation off-host before it leaves the browser; installed on every context (crawl, per-page, and consent-test sessions).
2. **Pre-navigation redirect check** (`redirects.py::check`) — HEAD-only, no-follow, through the SSRF guard at every hop, before the browser ever opens the URL (catches server-redirect hops a route handler can't see).
3. **Post-load re-check** (`runner.py::_process`) — after a page loads, its final URL is re-checked against scope; a drifted/unseen redirect is excluded, never stored.

robots.txt is read once per scan (RFC 9309, via the Five-Page Agent's shared reader) and checked in both Phase 1 and Phase 3; an unreadable robots.txt **fails the whole scan** rather than being silently ignored. Non-page URLs are filtered by `scope.py::classify` into SKIP (binary/media/script extensions), QUERY_VARIANT (non-pagination query strings — recorded, never crawled), DOCUMENT (PDF/DOC/DOCX/etc. — fetched+extracted, not rendered), or PAGE.

### 5.6 Browser automation

**Playwright**, driving **Chromium**. One `Browser` per scan `run()`; one shared `BrowserContext` for Phase-1 discovery + crawl bookkeeping, but **every individually-inspected page gets its own fresh `BrowserContext`** (so every page is a genuinely un-consented first visit — cookies/requests/consent-state never leak between pages). DNS-rebinding/host-pinning launch args and virtually the entire navigation/retry/block-detection/screenshot/scroll JS scaffolding (`_navigate_with_retry`, `_wait_for_load_event`, `_page_is_a_block_page`, `_page_says_it_was_not_found`, `_progressive_scroll`, `_capture_homepage_screenshot`, CMP-detection constants, etc.) are imported **directly, unmodified, from the Five-Page Agent's `app.scanner.crawler`** — many of them underscore-prefixed (nominally private) names imported wholesale. This is the single heaviest cross-agent coupling point in the whole codebase (see §19).

### 5.7 Signals captured per page (`crawl/inspect.py` + `crawl/page_inspect.py`)

Navigation identity (URL/final URL/status/content-type/title), full raw HTML + visible text (incl. shadow-DOM and same-site-iframe text, footer re-extraction, invisible-filler-text stripping on policy pages), cookies (name/domain/path/expiry/secure/httpOnly/sameSite/first-party, value **never** stored — only a SHA-256[:16] fingerprint), network requests (per-host counts, first/third-party split, insecure-request detection, example URLs), trackers (non-essential requests classified by vendor/host), response headers (incl. the 5 "security headers": HSTS/CSP/X-Content-Type-Options/Referrer-Policy/Permissions-Policy, plus X-Frame-Options), redirect chain, DOM structure (canonical/hreflang/robots-meta/lang, every form's fields with labels/autocomplete/required/pre-ticked state, shadow-DOM text to depth 6, iframe list + same-site iframe text), normalized forms (what each form "collects" by regex on field metadata, which checkboxes are consent-worded, which fields are pre-ticked), CMP/consent-tool signals (which CMP global vars exist, failed CMP script loads, Set-Cookie events from first byte, storage key names), scroll/expand state, a homepage-only screenshot, and a human-readable list of anything that limited the read (SPA-reached-via-homepage, scroll cut short, sections not expanded, shadow/iframe text truncated at 400,000 chars, foreign iframes not read). One TLS probe per scan (not per page). Everything is stored as JSON evidence rows tagged by `kind` and `detection_method`.

---

## 6. Consent, Cookie and Evidence Mechanisms

### 6.1 Consent testing (`consent/run.py` — the only file here that drives a real browser)

Six named tests, each in its **own fresh, isolated `BrowserContext`** (crawl runner caps this at `max_parallel=1`, i.e. strictly sequential, though the code supports up to 3):

| Test | What it does | Feeds parameter |
|---|---|---|
| `accept` | navigate → settle 3s → pass any age/parental gate → read banner text → snapshot cookie jar → click Accept (`app.scanner.consent_interactor.click_accept`) → wait 5s for delayed fires | — baseline "after Accept" state |
| `reject` | same flow, click Reject | — baseline "after Reject" state |
| `reject_persistence` | delegates to `app.scanner.reject_and_compare.run_reject_persistence` — watches entry + 2 further pages after Reject | C5 |
| `withdrawal` | delegates to `app.scanner.withdrawal.run_withdrawal_test` — Accept → reopen choice → withdraw → watch trackers stop | C7, C8 |
| `purposes` | delegates to `app.scanner.purposes.run_purpose_test` — checks per-purpose consent UI | C11 |
| `button_comparison` | delegates to `app.scanner.reject_and_compare.run_button_comparison` — compares Accept vs Reject size/prominence | C6 |

Before/after comparison: cookies are diffed at the click mark (only cookies **set/changed strictly after** the click count toward that state); network requests are split at the same mark. The module's own docstring frames this explicitly: it reuses the Five-Page Agent's working interaction mechanics "as-is, unchanged" but **judges results independently** — not a scoring dependency on the Five-Page Agent.

Judgment of what was observed happens entirely in `assess/consent.py` (pure functions over pre-captured evidence, no browser/DB access): `_c4` (no trackers before a choice), `_c5` (Reject blocks them), `_c6` (button comparison), `_c7` (withdrawal reopen/withdraw controls), `_c8` (processing stops after withdrawal), `_c10` (consent mechanism wherever tracking runs), `_c11` (per-purpose consent), plus `_no_banner_needed` (a Method-v2, 19 Nov 2026 rule: when no banner exists and nothing needed consent, converts would-be NOT_ASSESSED results to NOT_APPLICABLE, or NOT_MET if trackers ran anyway).

### 6.2 Cookie classification (`assess/classify.py`)

A thin adapter: wraps a cookie as a `CookieRecord` (from the Five-Page Agent's `app.scanner.schemas`) and calls `app.rules.consent_rules.classify_cookie` (also Five-Page Agent) against the Open Cookie Database (loaded via `app.lookup.repository`). Categories consumed by Enterprise: `"analytics"`/`"marketing"` are the two treated as "non-essential" for C4.

### 6.3 Technical/security assessment (`assess/technical.py`, TS1-TS6)

Pure functions over pre-captured evidence: TS1 HTTPS+no-mixed-content, TS2 certificate validity+>30 days remaining, TS3 TLS 1.2/1.3 negotiated, TS4 five protective headers present on every page, TS5 cookie Secure+SameSite attributes, TS6 redirect chains never downgrade https→http. TS2/TS3 consume the `security/tls.py::probe_tls()` evidence record directly (no network I/O inside `technical.py` itself).

### 6.4 TLS probing (`security/tls.py`)

One probe per scan. Resolves the host through the same SSRF guard as the crawl, opens a raw asyncio SSL socket with SNI: verified handshake → `verified=True` + cert fields; `SSLCertVerificationError` → `verified=False` + reason, then retries unverified just to learn the negotiated protocol. A **separate** TLS-1.3-only handshake determines `tls13_supported` independently of what was actually negotiated by default. Only the certificate's raw `not_after` is stored (not a pre-computed "days remaining") — days-left is computed later, at assessment time, against the assessment's `as_of` date, so the same probe's evidence is reusable across repeated assessments. TLS 1.0/1.1 are deliberately never probed.

### 6.5 Evidence storage (`evidence/store.py`)

**Relational-database-only** — no filesystem, no S3/blob store. Every evidence item is a row in the `ent_evidence` table (content stored directly as a text column). Dedup via a Postgres unique constraint on `(scan_id, kind, source_url, page_number, content_hash)` with `ON CONFLICT DO NOTHING`; identical content captured twice from the same place is a no-op. Size governance: `EvidenceTooLarge` is **raised, never silently truncated**, above `ENTERPRISE_MAX_EVIDENCE_BYTES`; `split_for_storage()` lets callers pre-chunk oversized text at natural boundaries before storing (lossless rejoin guaranteed). NUL bytes are stripped before hashing/storing (fixed a real incident: two swaransoft.com PDFs broke on this on 19 Nov 2026).

`assess/loader.py::load_observations()` is the read-side glue: one SQL query per scan, reshaped by `kind`/`detection_method` into the `pages`/`cookies`/`networks`/`tls`/`consent` structure the assessors expect — explicitly filtering out `header` rows whose `detection_method == "five_page_inspection"` (a sign the `ent_evidence` table structure anticipates the Five-Page Agent writing into related infrastructure, disambiguated here rather than shared).

**No screenshot/raw-HTML evidence exists in the consent/assess/evidence/security layer** — that evidence is exclusively structured JSON text. (A homepage screenshot IS captured, but via `crawl/inspect.py`, stored as evidence kind `"screenshot"` — a separate code path from the assess/evidence files above.)

---

## 7. Document Processing (PDF/DOCX/OCR)

```mermaid
flowchart LR
    A[Linked document URL] --> B["fetch.py::fetch()\nPlaywright download,\nsame-site + SSRF checked,\nsize-capped"]
    B --> C["readers.py::read_document()\ncontent-sniffed dispatch"]
    C -->|PDF| D["read_pdf()\npypdf, cap 500 pages"]
    C -->|DOCX| E["read_docx()\nzip+lxml"]
    D --> F{pages with\nno text layer?}
    F -->|yes| G["ocr.py::ocr_pdf_pages()\nPyMuPDF render -> Tesseract subprocess"]
    F -->|no| H[extract.py::extract]
    G --> H
    E --> H
    H --> I["set_extraction()\nwrites extraction_status\nonto ent_frontier"]
```

- **Supported formats**: PDF and DOCX only. DOC/XLS/PPT/ODT/ODS/ODP/RTF/XLSX/PPTX are explicitly detected and raise `DocumentUnsupported` — never silently treated as empty. Format choice is content-sniffed first (`%PDF-` header, zip + `word/document.xml` presence), URL/content-type only as a fallback.
- **OCR**: only for PDF pages `pypdf` found no text layer on, and only if the `tesseract` binary + PyMuPDF are available on the deployment. Engine = Tesseract, invoked as a raw subprocess (`tesseract stdin stdout -l eng[+hin] --psm 3`) fed a PNG rendered by PyMuPDF at 250 DPI (scaled down if oversized). Capped at 50 pages/document, 60s/page. DOCX images are never OCR'd.
- **Size/safety guards**: byte-size cap on fetch, `MAX_REDIRECTS=5` (same-site + SSRF-checked per hop), DOCX zip-bomb protection (`MAX_DOCX_XML_BYTES`/`MAX_DOCX_TOTAL_BYTES`), safe XML parsing (`resolve_entities=False, no_network=True`).
- `extract.py::set_extraction()` is the only DB write in this subpackage — updates `ent_frontier.extraction_status`/`extraction_method` (one of `extracted`/`ocr_extracted`/`partly_extracted`/`unreadable`/`encrypted`/`unsupported`/`too_large`).

---

## 8. AI/LLM Text-Analysis Pipeline

### 8.1 Not RAG

Despite the "embedded"/"retrieval"-sounding names, this pipeline is **exhaustive-chunk LLM extraction with verbatim-quote grounding**, not retrieval-augmented generation: no vector index, no similarity search, no top-k retrieval — every chunk of every relevant page/document is read exactly once (with hash-based reuse of byte-identical text across scans), never "retrieved by relevance." (`policykb/`, §11, is the module that actually does vector retrieval — a separate, Enterprise-only implementation.)

### 8.2 Flow

```mermaid
flowchart TD
    A[run_text_analysis scan_id] --> B["sources.py::build()\nclassify every page\n(deterministic rules)"]
    B --> C{ambiguous\npage?}
    C -->|yes| D["pages.py: 1 LLM question\nsettles the category"]
    C -->|no| E
    D --> E["chunking.py::chunk_text()\nplan every chunk, persist as 'pending'"]
    E --> F["extract.py::extract_chunk()\nLevel-1 LLM fact extraction\n+ verbatim-quote verification"]
    F --> G["consolidate.py::interpret()\nLevel-2: meaning judgments\n(N2,N3,N4,C1,C9)"]
    G --> H["consolidate.py::observations()\nLevel-3: deterministic\nobserved-vs-declared checks"]
    H --> I["consolidate.py::assess_all()\nLevel-4: ~36 parameter rules\n-> final Assessment per parameter"]
    I --> J["repo.py::save_assessments()\n(DB write)"]
```

1. **Classification** (`pages.py::classify_page`) — deterministic cascade (path segments, slug patterns, title/heading matches, article cues); `embedded.py::detect()` separately finds a policy nested as a *section* inside another page (e.g. a cookie section inside a combined "Legal" page), via HTML-structure parsing, not vector embeddings despite the module name.
2. **Ambiguous settlement** — only pages the deterministic rules can't resolve get one LLM question (`pages.py::AMBIGUOUS_SYSTEM`).
3. **Chunking** (`chunking.py`) — 12,000 chars/chunk, 400-char overlap, cut preference paragraph→sentence→word boundary, lossless/exact tiling guaranteed (tested). Every planned chunk is persisted as `pending` **before** any model call (resumability).
4. **Level-1 extraction** (`extract.py::extract_chunk`) — 38 fact topics (data_category, purpose, sharing_recipient, retention, rights, grievance, dpo_contact, children_*, security, breach, cookie_declared, legal_ground, exemption_claim, etc.), structured-output schema (`PageExtraction{facts: list[Fact]}`), explicit prompt-injection guard (untrusted page text fenced between markers). **Every extracted fact's quote is verified verbatim against the source chunk** (`verify()`) — any fact whose quote can't be found is discarded, never surfaced.
5. **Level-2 meaning judgments** (`consolidate.py::interpret`) — a handful of parameters (N2, N3, N4, C1, C9) that need judgment-over-many-facts-at-once rather than per-chunk extraction, each given only the already-verified facts ("judge only from them, no outside knowledge").
6. **Level-3 deterministic cross-checks** (`consolidate.py::observations`, backed by `textrules.py`) — compares *observed* browser evidence (cookies set, third-party hosts contacted, form fields collected) against *declared* policy text, surfacing undisclosed trackers/cookies/data categories.
7. **Level-3 contradiction check** (`consolidate.py::find_conflicts`) — LLM-based, cross-page, **informational only**, never changes a parameter's verdict.
8. **Level-4 mapping** (`consolidate.py::assess_all`) — ~36 rule functions, each combining facts from potentially many pages into one `Assessment`. Governing rule (enforced by `_settle()`): *"A reading that finds something stands even if other passages failed to be analysed... a reading that finds nothing, or only part, can be overturned by a passage that was not read"* — a positive finding from one page is never invalidated by a failure elsewhere, but an absence conclusion requires every relevant page/category to have been fully read, else it downgrades to NOT_ASSESSED.

### 8.3 LLM provider

Enterprise does **not** select a model itself — `analysis/llm.py` delegates entirely to the shared platform module `app.llm.client` (`generate_structured_with_fallback`, `resolve_reasoning_provider_and_model`). Per that module's own docstring: *"It asks Claude first with strict JSON output and falls back to the NVIDIA model."* No literal model name appears anywhere in Enterprise's own files. Enterprise's wrapper adds only: call-shape adaptation, pydantic re-validation, bounded retries (2 wrapper attempts × 2 client-internal attempts), a 150s timeout, and uniform `LLMFailure` on any failure mode.

Cross-scan reuse: `analysis/repo.py::find_reusable_extraction()` — if an identical passage (same url/kind/text hash + same extractor-prompt/model hash) was already read in a different scan of the same org, its facts are reused rather than re-sent to the model (`ent_fact_cache` table).

### 8.4 Deterministic (non-LLM) support — `textrules.py`

Language/script detection (Eighth Schedule scripts vs English), duration parsing ("30 days"/"a fortnight" → days, never guessing from vague words), Flesch readability, vendor/cookie name matching against a hardcoded alias table (Google/Meta/HubSpot/TikTok/etc.), form-field-kind-to-policy-wording synonym matching.

---

## 9. Scoring — Method 2 (51 parameters)

`scoring/catalogue.py`, **CATALOGUE_VERSION = "2.0.0"**, approved 19 Nov 2026. 51 parameters (50 scored + 1 informational), points sum to exactly 100 (asserted at module load).

Kinds: `STATUTORY, SUPPORTING, STATEMENT_ONLY, NEEDS_RECORDS, HUMAN_DECISION, POLICY`. Groups: `NOTICE, CONSENT, CONTACT_RIGHTS, POLICY_DUTIES, CONDITIONAL, CROSS_CHECK, TECHNICAL`.

| Group | Count | Points | Parameters |
|---|---|---|---|
| Notice | 8 | 23 | N1 notice reachable(3); N2 itemised data(4,partial); N3 specified purposes(4,partial); N4 plain language(2,review); N5 withdrawal/rights link(4,partial); N6 complain to Board(2); N7 English/8th-Schedule language(2); N8 notice precedes consent(2) |
| Consent | 13 | 28 | C1 plain language(2,partial); C2 DPO contact(2); C3 affirmative action(2,partial); C4 no pre-choice tracking(4,partial); C5 Reject blocks(4,partial); C6 Reject as easy(1); C7 withdraw as easy(3,partial); C8 processing stops(2,partial); C9 forms minimal(2,partial); C10 consent wherever tracked(2); C11 per-purpose(2,partial); C12 no waiver term(1); C13 records kept(1,partial) |
| Contact/rights | 6 | 14 | G1 DPO published(3); G2 grievance ≤90d(3,partial); G3 access/correction/erasure(3,partial); G4 nominate right(2); G6 processors disclosed(2); G10 verification method(1,partial) |
| Policy duties | 8 | 16 | G5 retention periods(2,partial); G7 security safeguards(3,partial,ceiling ₹250cr); G8 breach intimation(3,partial,ceiling ₹200cr); G9 logs ≥1yr(1,partial,ceiling ₹250cr); L1 lawful ground(2,partial); P1 processor contract(2,partial); P2 data accuracy(1); T1 cross-border disclosure(2,partial) |
| Conditional | 7 | 7 | K1 children consent(2,partial,ceiling ₹200cr); K2 disability consent(1,ceiling ₹200cr); S1 SDF duties(1,partial,ceiling ₹150cr); M1 Consent Manager compliant(1, in force 2026-11-13); M2 CM's own disclosures(1,partial, in force 2026-11-13); R1 Third-Schedule erasure(1,partial); E1 exemption claimed(0, informational) |
| Cross-checks | 3 | 6 | X1 cookies match policy(2,partial); X2 third parties match policy(2,partial); X3 form fields match notice(2,partial) |
| Technical | 6 | 6 | TS1 HTTPS(1); TS2 cert validity(1); TS3 TLS version(1); TS4 security headers(1,partial); TS5 cookie flags(1,partial); TS6 redirect safety(1) |

`IN_FORCE_MAIN = 2027-05-13`, `IN_FORCE_CONSENT_MANAGER = 2026-11-13`.

**Engine** (`scoring/engine.py`, pure, no DB/browser access): states `MET, PARTLY, NOT_MET, NOT_ASSESSED, NOT_APPLICABLE, NEEDS_RECORDS, HUMAN_REVIEW`; only the first three earn credit (1/0.5/0); the other four resolve via a fixed table into a final reported status (Pass/Partially Pass/Fail) — e.g. NOT_APPLICABLE → Pass ("does not apply"), NOT_ASSESSED → Fail ("could not be verified"). `score()` validates every assessment (partial only where allowed; in-play states need evidence or a reviewer), computes `earned`/`in_play`/`coverage %`/final score, and a `basis` of "readiness" vs "assessment" depending on whether any in-play parameter's `in_force` date is still in the future. `catalogue_fingerprint()` ties a stored score to the exact catalogue version used. `legal_exposure()` returns Schedule-item penalty ceilings for failing parameters — "never a prediction."

`findings.py` builds human-readable findings **from this catalogue only** — confirmed by its imports (`from app.enterprise.scoring.catalogue import BY_ID...`); there is no import of `app.enterprise.method3` anywhere in `findings.py`. A hand-written `RECOMMENDATIONS` dict is asserted (`assert set(RECOMMENDATIONS) == set(BY_ID)`) to exactly match the 51-parameter catalogue. **Method 3 has no equivalent findings-builder** — its explanation/recommendation text lives inline in its own `score()` output.

---

## 10. Scoring — Method 3 (96 parameters)

`method3/catalogue.py`, **CATALOGUE_VERSION = "3.0.1"** (approved as 3.0.0 on 20 Nov 2026; bumped for a later amendment). Weight-based: 96 parameters (95 scored + E01 informational), weights sum to exactly 400, `max_marks = weight/4` so marks sum to exactly 100 (asserted at module load). Status is Pass (100%)/Partial (50%, only where a written Partial criterion exists)/Fail (0%)/Not applicable (conditional duty removed from the maximum).

Kinds: `SITE` (observed on the website), `URL` (observed per-URL), `POLICY` (read from policy), `RECORDS` (policy-only, internal records not inspected), `CONDITIONAL` (applies only to some organisations), `SUPPORT` (technical signal, not a legal duty), `INFO` (no marks).

| Category | Count | Notes |
|---|---|---|
| N — Privacy notice | 14 | |
| C — Consent | 18 | C12 "no non-essential tracking before a choice" is the single heaviest-weighted parameter (weight 14) |
| L — Lawful ground | 2 | |
| F — Fiduciary duties/security | 11 | F10/F11 breach-intimation duties, RECORDS kind |
| RT — Retention/erasure | 5 | RT4 is Third-Schedule-conditional, handled by its own rule function |
| G — Contact/grievance | 4 | |
| R — Data Principal rights | 8 | |
| T — Transfers outside India | 2 | |
| X — Cross-checks | 3 | |
| K — Children/disability (conditional) | 5 | K01-K05, weights 6/2/4/4/4 |
| S — Significant Data Fiduciary (conditional) | 6 | S01-S06, weight 2 each |
| M — Consent Managers (conditional) | 2 | |
| E — Exemptions (info only) | 1 | E01, weight 0, the sole unscored parameter |
| TS — Technical security (supporting) | 15 | weight 1-2 each |

Each catalogue entry carries, unlike Method 2, the **full requirement/act/rule/evidence/method/pass-partial-fail criterion text inline** (not just id/name/points).

3.0.1 amendment additions: `APPLICABLE/NOT_APPLICABLE/HUMAN_REVIEW` applicability states, `DUTY_CATEGORY` mapping, a `SEVERITY`/`severity_of()` function that downgrades severity one level for Partial vs Fail.

**Context assembly** (`method3/context.py::M3Context`) — crucially, Method 3 **reuses the same evidence rows and the same `ent_analysis_chunks` facts** the Method-2/text-analysis pipeline already produced; it does not re-run page analysis, only its own 96-parameter scoring logic on top of shared extraction.

**Assessment** (`method3/assess.py`, 1568 lines, the largest file in the whole subsystem) — deterministic given the pre-computed facts/judgments (no model call at assessment time). 11 rule-function groups (`notice, consent, lawful, fiduciary, retention, rt4, contact, rights, transfers, cross_checks, conditional, technical`), each populating results via a central `put()` method that auto-computes a "differs from v2" note via a `V2_SAME` mapping (34 explicit method-3-id → method-2-id correspondences). Any exception in one rule group is caught and every parameter it owns is filled with a Fail/Not-applicable fallback marked for review — one broken rule group never silently drops a parameter or blocks the others.

**Site categorization** (`method3/site_category.py`) — deterministic, no model call. Categories: `GENERAL, ECOMMERCE, GAMING, SOCIAL, EDTECH, CHILDREN`. Third-Schedule registered-user thresholds (Rule 8(1)): e-commerce/social = 2 crore, gaming = 50 lakh. A category is confirmed only with **two different kinds of signal** or the site's own explicit self-statement — a single signal is downgraded to "possible" and never applies a duty by itself.

**Engine** (`method3/engine.py`) — mirrors Method 2's shape but weight/marks-based; validates every result against the catalogue (unknown id, duplicate, bad status, Partial-only-where-allowed, NA needs a reason); computes per-category breakdowns, pending (not-yet-in-force) list, `basis` readiness/assessment.

**Orchestration** (`method3/service.py`) — `calculate()` (pure, writes nothing) → `save()` (persists to `EntMethod3Result`) → `run_safe()` (wraps both + audit; **any failure here never touches the scan's status or the Method-2 result** — confirming Method 2 remains the baseline/always-computed path and Method 3 is a fail-soft overlay at the *scoring* layer, even though it is the *report's* default, see §12).

---

## 11. Policy Knowledge Base

`policykb/` is a **separate, Enterprise-specific RAG-style implementation**, parallel to (and not built on top of) the platform's shared `app.rag` module — confirmed by the absence of any `app.rag` import anywhere in `policykb/`. It reuses only the shared **embedding client** (`app.llm.client.NvidiaLLMClient`), not the shared chunking/storage/retrieval logic. Own tables: `ent_policy_docs`, `ent_policy_versions`, `ent_policy_chunks` (pgvector), `ent_policy_sync_log`, `ent_policy_retrievals` — none shared with `app.rag`'s tables.

- **`sync.py::sync_scan()`** — keeps one domain's policy KB in step with each finished scan. Seven documented outcome cases: unchanged (re-verify only), changed content (new version, unchanged chunks reuse embeddings), brand-new doc (version 1), moved URL (identity kept, address added to history), 404/410 (marked removed, history kept), fetch failure (last-verified version kept, marked stale), whole-site failure (everything marked stale, nothing overwritten). Per-document failures are isolated (one bad doc never blocks the rest).
- **`retrieve.py`** — hybrid search: Postgres full-text keyword search + pgvector cosine-distance semantic search, fused by **reciprocal-rank fusion**. Always scoped to `(org_id, domain)` and only `is_active` chunks of a document's *current* version. Falls back to keyword-only if embedding fails — never silently empty.
- **`sections.py`** — real HTML-parser-based cleaning (BeautifulSoup), drops nav/boilerplate/cookie-banner UI, picks the main-content root heuristically, chunks at section boundaries (~1800 chars target).
- **`metrics.py`** — read-only dashboard query: document/version/chunk counts, retrieval-degradation counts, and an LLM-call-savings estimate from cross-scan fact reuse.
- **`history.py`** — maps each doc type to the **Method-2** parameter ids it affects (`PARAMETERS_BY_DOC_TYPE`), line-level version diffing, and five consistency-check queries (chunk-count mismatches, missing embeddings, orphaned pointers).

---

## 12. Report Generation

```mermaid
flowchart TD
    A["generate_report(scan_id)"] --> B{"config.report_method\n== '3'?"}
    B -->|yes| C["_generate_method3()"]
    C --> D{"method3 result\nexists / computable?"}
    D -->|yes| E["report/method3.py::gather + render_html\n-> pdf.py::render_pdf"]
    D -->|no| F["store FAILED row:\n'96-parameter score could not be\ncalculated... re-run analysis'"]
    E --> G[store READY row]
    B -->|no| H["report/data.py::gather\n-> render_within_limit (html.py)\n-> pdf.py::render_pdf"]
    H --> G
    F -.->|"never falls back to Method 2"| X[" "]
```

**`report/service.py::generate_report()`** is confirmed, by reading the current code, to **never fall back from Method 3 to Method 2** — if `report_method == "3"` (the default) and no Method-3 result exists or can be computed, it stores a `failed` `ent_reports` row with an explanatory message and stops; it does not silently render the older 51-parameter report instead. Every outcome — success or failure, either method — ends in one `_store()` call writing a versioned `ent_reports` row, so the caller always gets a row back.

### 12.1 Method 2 report (`report/data.py` + `report/html.py` + `report/pdf.py`)

- `data.py::gather()` — pure DB-reading layer: tagged SQL queries → `assemble()` (pure transform) → a `ReportData` dataclass (cookies/hosts/forms deduped, consent-states reconstructed, score/parameter/finding/evidence cross-referenced, exposure/penalty-ceiling computed). Zero rendering logic.
- `html.py::render_html(d, level)` — hand-built HTML string generation (f-strings, no templating engine), 2 summary pages + 13 detailed sections (parameters, findings+exposure, scope/coverage, consent behaviour, cookies/third-parties, forms, scripts/iframes, technical security, policies/documents, URL inventory, legal framework, evidence index, limitations). **Capped at 40 pages** via 5 list-length cap levels — `render_within_limit()` in `service.py` raises the cap level up to 5 times until the PDF fits, or keeps the tightest with a logged warning.
- `pdf.py::render_pdf()` — headless Chromium (Playwright) printing (`page.set_content` + `page.pdf()`), **not** a PDF-generation library; network fully blocked during printing (`only_local` route, JS disabled); page count read back from the actual produced PDF bytes, never assumed.

### 12.2 Method 3 report (`report/method3.py`)

Entirely independent renderer — does **not** call `data.py`'s gather/assemble at all; its own SQL reads plus the stored Method-3 result. Own CSS (purple theme, vs. Method 2's blue), own embedded base64 font (renders identically on any server), own header/footer/margins. **Never capped/shortened** — all 96 parameters always shown in full, plus a URL-by-URL DPDP-check matrix section that has no Method-2 equivalent, plus an Appendix B that explicitly lists where Method 3's reading differs from Method 2's reading of the same evidence.

---

## 13. Database Schema

All migrations are additive (no destructive ALTERs found): `0050_enterprise_foundation.sql`, `0052_enterprise_registry.sql`, `0054_enterprise_consent_evidence.sql`, `0055_enterprise_assessment.sql`, `0056_enterprise_frontier_priority.sql`, `0057_enterprise_page_tracking.sql`, `0058_enterprise_policy_kb.sql`, `0059_enterprise_slug_triage.sql`, `0060_enterprise_retention.sql`, `0062_enterprise_method3.sql`, `0063_enterprise_report_method3_link.sql`.

| Table | Key columns | Notes |
|---|---|---|
| `ent_scans` | `id, org_id, website_url, domain, status, options(jsonb), analysis_status, previous_scan_id→self, text_cleared_at, purge_summary(jsonb)` | RLS: `org_id = current_org_id()` |
| `ent_frontier` | `id, scan_id→ent_scans, normalized_url, depth, status, priority, extraction_status, page_category, chunks_created/analysed` | UNIQUE(scan_id, normalized_url). RLS via EXISTS join |
| `ent_evidence` | `id, scan_id, frontier_id, kind, source_url, page_number, content_hash, content, detection_method` | UNIQUE(scan_id,kind,source_url,page_number,content_hash). `kind` CHECK includes page_html/page_text/network/cookie/form/document_text/screenshot/header/consent |
| `ent_registry_versions` / `ent_registry_provisions` | version/status(draft,approved), instrument(Act,Rules), commences date | NOT tenant-scoped (shared reference data); freeze trigger once approved |
| `ent_assessments` | `scan_id, parameter_id, state, evidence_refs(jsonb), assessor, catalogue_version, status(current,superseded)` | UNIQUE partial index WHERE status='current' (one-current-row-per-parameter rule) |
| `ent_score_results` | `scan_id, version, catalogue_fingerprint, score, coverage, basis, result(jsonb)` | The 51-parameter (Method 2) score |
| `ent_method3_results` | `scan_id, version, catalogue_fingerprint, score numeric(4,1), marks_earned, applicable_max, basis, result(jsonb)` | The 96-parameter (Method 3) score — additive, parallel table, does not replace `ent_score_results` |
| `ent_findings` | `scan_id, finding_key, parameter_id, severity, state, legal_refs(jsonb), penalty_ceiling_cr` | UNIQUE(scan_id, finding_key) |
| `ent_analysis_chunks` | `scan_id, evidence_id, level(page,category,cross_page,mapping,final), status, text_hash, extractor_key` | partial reuse index on (text_hash,extractor_key) WHERE done+level=page |
| `ent_reports` | `scan_id, version, score_result_id→ent_score_results, method3_result_id→ent_method3_results, status(ready,failed), pdf(bytea), sha256` | UNIQUE(scan_id,version); `score_result_id` kept unchanged for API compatibility even when a report used Method 3 |
| `ent_audit_events` | `scan_id, actor, event, detail(jsonb)` | |
| `ent_policy_docs` / `ent_policy_versions` / `ent_policy_chunks` (vector(1024)) / `ent_policy_sync_log` / `ent_policy_retrievals` | own `org_id` + RLS | Not in `models.py` — used only by `policykb/*` |
| `ent_fact_cache` | keyed by text_hash+extractor_key | own `org_id` + RLS; cross-scan LLM-extraction reuse |

RLS pattern: tables carrying `org_id` directly use `org_id = current_org_id()`; tables reached only via `scan_id` use `EXISTS (... ent_scans s WHERE s.id=this.scan_id AND s.org_id=current_org_id())`. Registry tables are explicitly NOT tenant-scoped (shared regulatory reference data).

---

## 14. API Reference

All routes are mounted under `/api/v1/enterprise`. Full request/response field lists are in the source; summarized here by route.

### `api/scans.py` (prefix `/scans`)

| Method | Path | Auth | Notes |
|---|---|---|---|
| POST | `/scans` | `get_application_scan_caller` (+ org-admin or scoped key check) | Creates a scan; 400 if `authorized=false`; 403 if domain-verification required and missing; enqueues `enterprise_scan` job |
| GET | `/scans/{id}/status` | `get_caller` | Progress %, URL counts, `data_cleared` flag |
| GET | `/scans/{id}/coverage` | `get_caller` | Paginated frontier rows by status; 410 if results cleared |
| POST | `/scans/{id}/cancel` | `get_caller` | 409 if not queued/running |
| POST | `/scans/{id}/resume` | `get_application_scan_caller` | Branches on blocked-stop vs limit-stop; re-enqueues job |

### `api/results.py` (also prefix `/scans`, same mount)

| Method | Path | Notes |
|---|---|---|
| GET | `/scans` | List with pagination; each item includes both `score` (legacy) and the Method-3 `official_score` |
| GET | `/scans/{id}/summary` | `official_score` (Method 3, explicitly labeled) + `score` (Method 2, commented "kept for compatibility") |
| GET | `/scans/{id}/declaration` | Coverage declaration passthrough |
| GET | `/scans/{id}/parameters` | Method-2 (51-param) catalogue view with current state |
| GET | `/scans/{id}/parameters/{pid}/history` | Per-parameter assessment history |
| POST | `/scans/{id}/parameters/{pid}/review` | Human review override; also re-runs Method 3 (`run_safe`) to keep it in sync; failure there is swallowed |
| GET | `/scans/{id}/findings` | Method-2 findings, filterable by severity |
| GET | `/scans/{id}/evidence`, `/evidence/{id}` | Evidence index / single item (content truncated at 200,000 chars) |
| GET | `/scans/{id}/urls` | Per-URL crawl/analysis status |
| GET | `/scans/{id}/documents` | Document extraction status |
| GET | `/scans/{id}/method3`, `/method3/history` | Method-3 result / history |
| GET | `/scans/{id}/score/history` | Method-2 score history |
| GET | `/scans/{id}/changes?against={uuid}` | Diff two scans |
| POST | `/scans/{id}/analyze` | Re-run analysis; 409 if not completed or already analyzing |
| POST | `/scans/{id}/report` | Generate report (lazy-imports `report.service`) |
| GET | `/scans/{id}/reports` | Report version list |
| GET | `/scans/{id}/report.pdf` | Raw PDF response |

### `api/dashboard.py` (prefix `/dashboard`)

| Method | Path | Notes |
|---|---|---|
| GET | `/dashboard/summary` | **Direct SQL UNION of `consent_scans` (Five-Page Agent table) and `ent_scans`** — the one place Enterprise reads another agent's data directly by table name, no Python import. 15s TTL-cached. |
| GET | `/dashboard/retention` | Reads `CLEANUP_GRACE_MINUTES`/`CLEANUP_KEEP_ENTERPRISE` env vars directly (describes `app/cleanup` behavior, not `app/enterprise/retention.py`) |

### `api/policy_kb.py` (prefix `/policy-kb`)

`GET /metrics`, `GET /documents`, `GET /documents/{id}/versions`, `GET /documents/{id}/diff`, `GET /documents/{id}/text`, `POST /search`, `GET /consistency`, `POST /repair-embeddings`, `GET /sync-log`. Every handler wrapped by a `guarded()` decorator that converts any unexpected exception into a `503` with an `X-Error-ID` header and records it via `app.monitoring.events`.

---

## 15. Configuration / Environment Variables

`app/enterprise/config.py::EnterpriseSettings`, env prefix `ENTERPRISE_*`. No secrets/credentials are defined here — DB/JWT/LLM keys intentionally stay in the one shared `app.config.Settings`.

| Setting | Default | Range |
|---|---|---|
| `enabled` | `False` | master kill switch |
| `policy_kb_enabled` | `True` | |
| `reuse_analysis` | `True` | |
| `retention_enabled` | `True` | |
| `temp_retention_hours` | `24` | 0–8760 |
| `fact_cache_days` | `90` | 1–3650 |
| `slug_triage` | `True` | |
| `slug_triage_max_urls` | `1200` | 0–20000 |
| `max_urls` | `100000` | 0 (no cap)–10,000,000 |
| `max_depth` | `50` | 0–1000 |
| `concurrency` | `8` | 1–256 (stored, not actually used — crawl is sequential) |
| `per_domain_rps` | `2.0` | >0–1000 |
| `memory_budget_mb` | `8192` | 0 (no budget)–1,048,576 |
| `max_runtime_seconds` | `43200` | 0 (no deadline)–2,592,000 |
| `claim_lease_seconds` | `300` | 30–86400 |
| `max_attempts` | `3` | 1–10 |
| `max_document_mb` | `25` | 1–500 |
| `max_evidence_bytes` | `5,000,000` | 1000–100,000,000 |
| `report_method` | `"3"` | pattern `^(2|3)$` — selects which engine's report is served |
| `preconsent_recheck_pages` | `10` | 0–200 |

`get_enterprise_settings()` is `@lru_cache`'d — fixed for the process lifetime once first read.

---

## 16. Background Jobs, Scheduling and Error Handling

Enterprise does **not** have its own queue — it rides the application's single shared DB-backed job queue (`app/jobs/queue.py` + `app/jobs/worker.py`, outside `app/enterprise/`):

- Queue table claimed via `SELECT ... FOR UPDATE SKIP LOCKED`, fair round-robin across organisations.
- Worker: `python -m app.jobs.worker` — a job pump (polls every 0.5s) and a maintenance loop (every 30s: stale-job reaping, SLA sweeps, monitoring).
- Dispatch: `worker.py::_process_one` matches `job_type == "enterprise_scan"`, lazily imports and runs `app.enterprise.jobs.run_enterprise_scan`, wrapped by a **lease-heartbeat task** (renews every 60s) — added specifically because Enterprise scans can run far longer than the reaper's default stale threshold (one 150-page site took 28 minutes); without it, the reaper previously re-ran a still-live scan a second time, causing a DB deadlock on `ent_frontier` (incident, 27 Nov 2026, swaransoft.com).
- Retry: any exception is logged, recorded as an error event, and the job marked failed/requeued with exponential backoff (30s→15min, capped by `job_max_attempts`); an exception explicitly marked non-retryable fails immediately.
- Inside `pipeline.py::run_analysis_phase`, error handling is fine-grained per sub-phase (§4.3) — a failure in one phase never aborts the rest; the scan ends `partial` rather than `failed` unless every phase failed.
- `errors.py`'s 6 exception classes each carry one fixed, deliberate HTTP status — infrastructure failure is never allowed to masquerade as a website finding.

---

## 17. Retention

**`app/enterprise/retention.py` is NOT wired into production.** Confirmed by an exhaustive grep of `app/enterprise/` and `app/jobs/worker.py`:

- The actual post-analysis hook (`pipeline.py` line ~198) calls `app.cleanup.core.after_scan()` — a **different module**, outside `app/enterprise/` — not `retention.py`'s own `after_scan()`.
- The dashboard's `/retention` endpoint reads `app/cleanup/core.py`'s env-var conventions directly; it does not call `retention.held_now()`.
- The **only** caller of any `retention.py` function anywhere in the repo is `tools/retention_integration.py`, a standalone manual script — not wired into any job, scheduler, or API route.
- No dedicated test file exists for `retention.py`'s own functions.

**What `retention.py` would do, if wired**: purge extracted page text/HTML not cited by any assessment (except privacy/cookie/terms/contact/grievance/about pages, always kept), compact bulky per-passage analysis results to counts/flags after harvesting reusable facts into the fact cache — while **always keeping** the scan row, URL inventory, assessments, findings, scores, reports, audit trail, browser observations, and policy-page text. Trigger: once per scan, after it's finished+analysed, after a 24h grace period (configurable). Idempotent (checks `text_cleared_at`).

**What `app/cleanup/core.py` actually does**: a different, more aggressive retention policy — `Settings.keep_enterprise` defaults to `True` (owner decision, 25 Nov 2026), meaning by default it does **not** clear Enterprise scans at all unless explicitly run with `--agent enterprise` or `CLEANUP_KEEP_ENTERPRISE=false`; when it does clear, it does a full wipe (per `app/cleanup/registry.py`), stamping `purge_summary={"cleared_by": "local scan-data cleanup", ...}` — which `scans.py::results_cleared()` checks for (driving the API's 409/410 responses).

**Flag for comparison with Japesh's repo**: these two modules encode genuinely different retention policies (keep-almost-everything vs. full-wipe-but-skip-Enterprise-by-default), and only one is actually invoked in this repository's current wiring.

---

## 18. Tests and Coverage

Directory: `backend/tests/enterprise/` — 33 `.py` files (3 stale `.pyc`-only references to deleted test files, consistent with the recent "Audit cleanup" commits, are not live coverage).

| File | Tests | Covers |
|---|---|---|
| `test_enterprise_analysis_core.py` | 37 | core text-analysis pipeline logic |
| `test_enterprise_analysis_pipeline.py` | 18 | analysis pipeline orchestration |
| `test_enterprise_analysis_rules.py` | 67 | rule-based analysis/consolidation |
| `test_enterprise_analysis_support.py` | 0 | fixtures only |
| `test_enterprise_api_registration.py` | 4 | API route registration |
| `test_enterprise_assess_consent.py` | 21 | consent assessor logic |
| `test_enterprise_assess_technical.py` | 11 | technical assessor logic |
| `test_enterprise_assessment_migration.py` | 5 | assessment-table migration |
| `test_enterprise_audit_fixes.py` | 12 | prior audit-pass fixes |
| `test_enterprise_config.py` | 4 | config settings |
| `test_enterprise_documents.py` | 7 | document fetch/extraction |
| `test_enterprise_domain_and_discovery.py` | 28 | crawl discovery/domain scoping |
| `test_enterprise_foundation_logic.py` | 8 | foundational/shared logic |
| `test_enterprise_isolation.py` | 3 | org/tenant isolation |
| `test_enterprise_limits_and_tenancy.py` | 9 | limits and multi-tenancy |
| `test_enterprise_method3.py` | 33 | Method-3 scoring/assessment core |
| `test_enterprise_method3_302.py` | 9 | Method 3.0.2-specific fixes |
| `test_enterprise_method3_conditional.py` | 27 | Method-3 conditional-obligation logic |
| `test_enterprise_migration.py` | 4 | schema migrations 0055-0060 |
| `test_enterprise_ocr.py` | 22 | OCR of scanned pages |
| `test_enterprise_official_score.py` | 2 | "official" score selection |
| `test_enterprise_page_inspect.py` | 11 | page inspection |
| `test_enterprise_policy_kb.py` | 25 | policy knowledge base |
| `test_enterprise_registry.py` | 10 | crawl registry/scope |
| `test_enterprise_report.py` | 30 | the main report test file (see below) |
| `test_enterprise_results_logic.py` | 17 | results/API response logic |
| `test_enterprise_schema.py` | 4 | DB schema checks |
| `test_enterprise_scope.py` | 3 | crawl scope rules |
| `test_enterprise_scoring.py` | 30 | Method-2 scoring engine |
| `test_enterprise_sequential_scan.py` | 14 | sequential one-URL-at-a-time behaviour |
| `test_enterprise_spa_navigation.py` | 1 | SPA navigation handling |
| `test_results_cleared.py` | 5 | 410/"cleared" marker logic |

`test_enterprise_report.py` (30 tests) covers, by name: `gather()` reading only Enterprise tables; missing-scan error; no-score handling; summary-then-detail page order; a `data-k` number-reconciliation check (every HTML number traces to the data object); NA-vs-fail status semantics; XSS-safety escaping; cookie dedup/identity normalization; consent-test cookie state tagging; the before/Accept/Reject comparison table; the 13-section order; disclaimer/limitations text; capped-list "showing N of M" notes; penalty-ceiling-not-prediction phrasing; `render_within_limit`'s 40-page tightening; one real end-to-end PDF generation+inspection test (the only test exercising `pdf.py`'s actual Chromium print path).

**Observed gaps** (from file/test names, not confirmed by opening every body):
- No dedicated test file for `report/method3.py` (the Method-3 *report renderer* itself) — the Method-3 test files found appear, by name, to test the *scoring/assessment* side, not report rendering.
- No test name referencing "method3 report failed/stored" or "report_method config" in `test_enterprise_report.py` — the `_generate_method3` branch of `report/service.py` may be untested by name-based inspection.
- No test file at all for `app/enterprise/retention.py`'s functions — consistent with it being unreached in production wiring (§17).

---

## 19. Cross-Agent and Cross-Module Dependencies

**No import anywhere in `app/enterprise/` (86 files, confirmed by exhaustive grep) reaches into**: `app.ropa`, `app.policy`, `app.rag`, `app.services`, `app.ml_five_page`, `app.agents.*`, or `backend.frozen`.

**True cross-agent dependencies** — all into the Five-Page Agent's `app.scanner`/`app.rules` packages, every one accompanied in the source by a comment asserting it is "existing, unchanged" / "read-only" / "used by import only":

| Enterprise file | Imports | Purpose |
|---|---|---|
| `assess/classify.py` | `app.rules.consent_rules.classify_cookie`, `app.scanner.schemas.CookieRecord` | cookie classification |
| `consent/run.py` | `app.scanner.consent_interactor` (click_accept/click_reject/confirm/pass_consent_gate), `app.scanner.crawler` (`_consent_tool_on_page`, `_jar_snapshot`), `app.scanner.purposes`, `app.scanner.reject_and_compare`, `app.scanner.withdrawal` | consent-test browser mechanics |
| `security/tls.py` | `app.scanner.url_safety.assert_safe_host` | SSRF-guarded host resolution |
| `crawl/discovery.py` | `app.scanner.crawler._fetch_robots`, `app.scanner.robots.RobotsRules`, `app.scanner.sitemap.*`, `app.scanner.url_safety.assert_safe_url` | robots/sitemap reading |
| `crawl/frontier.py` | `app.scanner.url_normalize.normalize_url` | URL normalization |
| `crawl/guard.py` | `app.scanner.crawler._guard_navigation` | SSRF re-check on navigation |
| `crawl/host.py`, `page_inspect.py` | `app.scanner._domain.registered_domain` | domain-boundary logic |
| `crawl/inspect.py` | 15 names from `app.scanner.crawler` (mostly underscore-prefixed/private) + `app.scanner.page_signals`, `app.scanner.url_safety`, `app.rules.tracker_catalog.match_cmp` | the heaviest single coupling point — reuses the Five-Page Agent's navigation/retry/block-detection/screenshot JS scaffolding wholesale |
| `crawl/redirects.py`, `renderer.py` | `app.scanner.url_safety.assert_safe_url`, `app.scanner.page_parser.parse_page`, `app.scanner.url_normalize.is_policy_page` | redirect/link/invisible-text handling |
| `crawl/runner.py` | `app.scanner.crawl_controls.DomainRateLimiter`, 8 names from `app.scanner.crawler`, `app.scanner.failures.RobotsUnreadable`, `app.scanner.url_safety`, `app.scanner.withdrawal.non_essential_requests` | crawl orchestration mechanics |
| `documents/fetch.py` | `app.scanner.url_safety.assert_safe_url` | SSRF on document download |
| `analysis/textrules.py`, `api/scans.py` | `app.scanner._domain.registered_domain`, `app.scanner._domain.site_host` | domain parsing |
| `method3/assess.py` (×3), `report/method3.py` | `app.rules.cookie_purposes.describe_cookie`, `app.rules.tracker_catalog.match_cmp` | the Five-Page Agent's cookie/CMP classification catalogues, "used by import only, never changed" |
| `policykb/sync.py` | `app.scanner.url_normalize.normalize_url` | URL normalization |

**One inbound coupling** (the shared worker reaching INTO Enterprise, the mirror direction): `app/jobs/worker.py` imports `app.enterprise.jobs.run_enterprise_scan` locally inside its dispatch branch.

**One direct-SQL cross-agent coupling** (no Python import at all): `api/dashboard.py`'s `/summary` endpoint runs a raw SQL `UNION ALL` directly against `consent_scans` and `website_pages` — the Five-Page Agent's own tables — by hardcoded table name.

**Shared-platform-infrastructure imports** (not another agent, but worth noting as coupling points): `app.llm.client` (the LLM call path itself — `analysis/llm.py`, `analysis/pipeline.py`, `policykb/sync.py`), `app.db.session` (session/org-scoping, used throughout), `app.monitoring.events`/`blocks` (shared error-monitoring and block-detection, used throughout), `app.config.get_settings`, `app.core.integration_auth`/`app.core.security` (shared auth), `app.cleanup.registry`/`app.cleanup.core` (shared retention infra, §17), `app.db.models.Website` (one shared ORM model reference, in `api/scans.py`, for domain-verification lookups).

**One shared evidence-table convention, not an import**: `assess/loader.py` explicitly filters out `ent_evidence` rows with `detection_method == "five_page_inspection"`, implying the `ent_evidence` table or its writing convention is shared/overlapping infrastructure between the two agents at the data level, disambiguated in code rather than via separate tables.

---

## 20. Future Separation Plan — What Needs Careful Handling

If Japesh's repository is kept as the sole Enterprise implementation and this local copy is disabled/retired, these are the exact touch points that need deliberate handling (not performed now, per instruction):

1. **Router registration** — `app/api/v1/router.py:17,47` (the two lines that import and mount `enterprise_router`). Removing/commenting this detaches the entire `/api/v1/enterprise/*` surface in one place.
2. **Worker dispatch** — `app/jobs/worker.py`'s `_process_one` branch matching `job_type == "enterprise_scan"` (lazy import of `app.enterprise.jobs.run_enterprise_scan`). Any job already queued/in-flight with this `job_type` needs a plan (drain, reject, or redirect) before the branch is removed.
3. **The one direct-SQL coupling** — `api/dashboard.py`'s `/summary` endpoint reads `consent_scans`/`website_pages` directly. If Enterprise is disabled, this endpoint (part of Enterprise's own API, so it goes with it) stops running — no separate action needed there, but note it is the one place Enterprise code touches Five-Page Agent data by table name rather than by import.
4. **Thirteen+ `app.scanner`/`app.rules` imports** (full list in §19) — these are **inbound-only** from Enterprise's perspective (Enterprise depends on the Five-Page Agent, never the reverse, confirmed by the grep in item 19). Disabling Enterprise requires no changes to `app.scanner`/`app.rules` themselves; but if those shared modules' private (underscore-prefixed) names ever change in the Five-Page Agent (especially the ~15 names in `crawl/inspect.py` and ~8 in `crawl/runner.py`), Enterprise would break silently until next run — worth a compatibility check before any Five-Page Agent refactor, for as long as both implementations coexist.
5. **Shared `ent_evidence` detection_method convention** — `assess/loader.py`'s filter on `detection_method == "five_page_inspection"` suggests evidence-table-level overlap between the two agents worth confirming/documenting explicitly before any schema changes.
6. **Config** — `ENTERPRISE_ENABLED=false` (the existing `config.py::enabled` flag) already provides a clean, tested kill switch (every route 404s; the worker dispatch branch is unaffected either way since it only fires on a job type no longer enqueued). This is the lowest-risk first step if/when separation begins.
7. **Database tables** — all 19 `ent_*`/`ent_policy_*`/`ent_fact_cache` tables are additive and self-contained (no Five-Page Agent table has a foreign key into them, or vice versa, confirmed by the migration review in §13); they can be left in place or dropped independently of any Five-Page Agent schema change.
8. **`app/cleanup` retention policy** — currently defaults to `keep_enterprise=True`; if Enterprise is disabled, confirm whether this default should flip (data otherwise accumulates indefinitely) — this is a product decision, not inferred here.

No code changes implementing any of the above were made — this section is a map for a future decision, as instructed.

---

## 21. Known Limitations / Gaps (observed, not speculated)

- Method 3's report-rendering code (`report/method3.py`) appears to have no dedicated test file, based on test file names (not confirmed by reading every test body).
- `app/enterprise/retention.py` is fully implemented but entirely unreached in production (§17) — a real behavioral gap between what the code describes and what actually runs, worth resolving one way or the other.
- The Enterprise crawler's heaviest dependency (`crawl/inspect.py`'s ~15 imported names from `app.scanner.crawler`) reaches into underscore-prefixed (nominally private) functions of the Five-Page Agent — a fragile coupling by Python convention, even though it is deliberate and commented.
- `policykb/` duplicates "RAG-shaped" machinery (chunk → embed → store → retrieve) in parallel to the platform's `app.rag` module, rather than reusing it — flagged for awareness, not changed.
- Method 2's `findings.py` and Method 3's own result dict are **not unified** — a consumer wanting one consistent "findings" shape across both methods currently has to handle them differently.
- `ent_reports.score_result_id` is explicitly kept pointing at the Method-2 score for API-compatibility reasons even when a report was actually generated from Method 3 (tracked separately via the newer `method3_result_id` column) — a schema quirk worth knowing before writing any code that joins reports to scores by `score_result_id` alone.

---

*Document produced 2026-12-16 by reading the source directly (86 files under `app/enterprise/`, the relevant migration SQL, the two router-mounting files, and the worker dispatch file). No application code was modified to produce this document.*
