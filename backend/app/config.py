from functools import lru_cache
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Load backend/.env into the PROCESS environment, once, before anything reads it.
#
# `env_file` below already feeds the Settings fields declared in this class -- but
# only those. Secrets named by a `credential_ref` are different: their names live in
# the database (DEMO_DB_READ_PASSWORD, and whatever a customer calls theirs), they can
# never be declared here, and the connectors read them with a plain `os.getenv`. Put
# such a secret in .env, as .env.example tells you to, and without this line it simply
# was not there: Agent 3's search failed with "credential_ref ... is not set in this
# environment" against a database that was otherwise correctly configured.
#
# override=False so a real environment variable always beats the file. That is the
# precedence Docker needs -- compose sets DATABASE_URL in the environment while an
# older value may still sit in the baked .env.
load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # NVIDIA NIM
    nvidia_api_key: str
    nvidia_api_base_url: str = "https://integrate.api.nvidia.com/v1"
    nvidia_llm_model: str
    nvidia_embed_model: str
    nvidia_embed_dimensions: int = 1024
    # Where EMBEDDINGS are requested, when not from NVIDIA. Set (23 Dec 2026) to the local `embeddings` service (Qwen/Qwen3-Embedding-0.6B, see
    # /embeddings/app.py) after NVIDIA's hosted embedding model went DEGRADED. That service takes the same request NVIDIA does, so
    # NVIDIA_EMBED_MODEL / NVIDIA_EMBED_DIMENSIONS keep their meaning (the model name sent, and the vector width). Unset = NVIDIA, as before.
    # Chat (NVIDIA_LLM_MODEL) is never affected.
    embed_api_base_url: str | None = None
    embed_api_key: str | None = None
    # Most texts sent in ONE embedding request; a longer list is split into several requests, in order. 0 = no limit (NVIDIA, as before).
    # docker-compose.prod.yml sets 4 for the local CPU service, where four knowledge chunks take ~8-12s.
    embed_max_inputs_per_request: int = Field(default=0, ge=0, le=256)

    # Provider selection for the Consent Agent's reasoning/structured-output step
    # ONLY -- embeddings (RAG) always use NVIDIA regardless of this setting, since
    # Groq has no embeddings endpoint at all (confirmed live against its own
    # /v1/models catalog: chat/audio models only). Defaults to "nvidia" so existing
    # deployments/tests that don't set this var keep their current behavior exactly.
    llm_provider: Literal["nvidia", "groq"] = "nvidia"
    # Optional (not required) so an existing .env with only NVIDIA configured still
    # validates fine -- GroqLLMClient itself raises a clear error if constructed
    # without these, rather than Settings() failing to even start.
    groq_api_key: str | None = None
    groq_api_base_url: str = "https://api.groq.com/openai/v1"
    groq_model: str | None = None

    # Optional self-hosted primary LLM (e.g. a llama.cpp server) -- tried FIRST when
    # both of these are set; settings.llm_provider (nvidia/groq, above) then becomes
    # the FALLBACK used only if the primary genuinely fails. Neither NVIDIA nor Groq
    # configuration changes at all when this is unset -- existing behavior is
    # unaffected. api_key is optional since a self-hosted server may require no auth
    # at all (confirmed live for the one this was built against).
    llm_primary_base_url: str | None = None
    llm_primary_model: str | None = None
    llm_primary_api_key: str | None = None

    # Claude (Anthropic) -- when set, this becomes the PRIMARY reasoning provider for
    # the Consent Agent, replacing the self-hosted "gemma-server" box above
    # (LLM_PRIMARY_*); llm_provider (NVIDIA/Groq) stays the fallback. See
    # app/llm/client.py's ClaudeLLMClient and generate_structured_with_fallback for
    # the selection order. Leave unset to keep using LLM_PRIMARY_*/LLM_PROVIDER
    # exactly as before.
    anthropic_api_key: str | None = None
    anthropic_model: str = "claude-haiku-5-5"
    # How much hidden reasoning Claude spends per call. It counts as OUTPUT tokens and cannot be switched off: on the stored
    # scans 604 of a 1,001-token reply, and up to 3,041 of 4,000, were reasoning. "medium" is the behaviour this project has
    # always run with, so the default changes nothing; "low" is an opt-in way to spend fewer tokens, to be adopted only after
    # comparing finding quality on real scans.
    anthropic_effort: Literal["low", "medium", "high"] = "medium"
    # Required when ANTHROPIC_API_KEY is an organization-scoped key (scope.type ==
    # "organization" -- check via GET /v1/organizations/api_keys with this same key).
    # Such a key has no single workspace to bill/rate-limit against, so every request
    # needs this header or Anthropic returns 400 invalid_request_error ("This API key
    # is not scoped to a workspace..."). A key created while a specific workspace was
    # selected in the Console (scope.type == "workspace") already carries its own
    # workspace and does not need this -- leave it unset for that case.
    anthropic_workspace_id: str | None = None

    # Postgres
    database_url: str

    # First-party auth (app/core/tokens.py). Signs and verifies Consiva-issued
    # access tokens, and seeds the domain-verification HMAC in
    # services/verification_service.py. Optional ONLY so an existing
    # Supabase-only deployment still boots unchanged during the transition --
    # without it, /api/v1/auth/login cannot issue tokens.
    consiva_jwt_secret: str | None = None

    # ROPA (Agent 2) data-source credential encryption -- the smallest extension
    # that lets a customer self-service a new data source's secret through the
    # API, instead of an operator editing this process's environment and
    # restarting it. A urlsafe-base64, 32-byte Fernet key (Fernet.generate_key()).
    # Optional: the existing env-var `credential_ref` path (connectors/factory.py)
    # is untouched and keeps working with no key set at all. Only
    # POST /sources/{id}/credential requires this to be configured; everything
    # else -- reading sources, running discovery against an env-var-backed
    # source -- is unaffected by whether it's set.
    ropa_credential_encryption_key: str | None = None

    # Supabase auth -- now OPTIONAL. Identity used to come from Supabase; local
    # auth replaces it. These stay so a deployment mid-transition keeps
    # accepting existing Supabase tokens (see core/security.py's dual mode), and
    # can be deleted outright once every user has a local account.
    supabase_url: str | None = None
    supabase_service_role_key: str | None = None
    supabase_jwt_secret: str | None = None

    # Connections THIS process may hold. Kept small on purpose: Supabase's session-mode
    # pooler (port 5432) caps the whole project at 15 clients, and SQLAlchemy's own
    # defaults would let a single process claim all 15. See app/db/session.py.
    db_pool_size: int = 3
    db_max_overflow: int = 2

    # Worker
    # How many queued jobs one worker process runs at once. 1 restores the old
    # strictly-serial behaviour.
    #
    # Sized against the connection pool above, not against CPU: the work itself is
    # network-bound (Playwright, LLM endpoints), but every concurrent job still needs
    # a pool connection at each of its stage boundaries. Sessions here are
    # deliberately short-lived per write (observability/stage_tracker.py's docstring
    # explains why a stage must not pin a connection for its whole duration), so
    # demand is bursty rather than sustained -- but N slots can still collide on a
    # 3+2 pool and then block for pool_timeout. Raise DB_POOL_SIZE with this value:
    # the worker service in docker-compose.prod.yml does exactly that.
    worker_concurrency: int = Field(default=0, ge=0, le=256)
    # 0 (the default) = decide from the machine: at most one job per CPU, taken only while the CPU is below the target and memory remains for another job (app/jobs/capacity.py).
    # A number above 0 caps the jobs this process runs at once; the CPU and memory limits below still apply to it. Either way it is also bounded by the database
    # connections this process holds (DB_POOL_SIZE + DB_MAX_OVERFLOW, less three).
    worker_target_cpu_percent: int = Field(default=50, ge=30, le=100)    # 50 since 10 Nov 2026: at 85 the machine reached 93-96% CPU, Accept/Reject clicks failed and six of six scans got no score; at 50 all six were clicked and scored, in about the same total time
    # What one running job is expected to need, used to decide whether memory remains for another. 700 MB was measured for a scan (about 0.55 GB, with margin); raise it for
    # heavier sites. Not a capacity claim: it is divided into the memory actually available at the moment.
    worker_memory_per_job_mb: int = Field(default=700, ge=100)
    worker_min_free_memory_mb: int = Field(default=768, ge=0)

    # Scanner
    scanner_headless: bool = True
    # The certificate and TLS version check of the scanned site (scorecard rows P11, P12): one verified handshake, no request. Off only in tests, which must not open network connections.
    scanner_tls_assessment: bool = True
    # Pages FETCHED in the pre_consent crawl. Robots-disallowed and duplicate-spelling
    # URLs do not spend it (crawler._crawl_full_site).
    # Fallback page limit for code that calls the crawler WITHOUT a scan profile. Console, scheduled
    # and API scans all run under a profile (scan_profiles), where CONSENT_WEB_MAX_PAGES decides.
    # Kept equal to that default so the two can never disagree about "how many pages".
    scanner_max_pages: int = Field(default=5, ge=1)
    # ── Consent scan profiles ───────────────────────────────────────────────────────
    # Two profiles share one scanning engine and differ only in the budget they get. The
    # profile is chosen by the SERVER from which endpoint was called and who called it --
    # never from a number in the request body. See app/scanner/scan_profiles.py.
    #
    # Every bound below is validated when settings load, so a typo, an empty value, a
    # negative number or a non-integer stops the process from starting instead of quietly
    # turning a limit into "no limit". A MISSING variable takes the documented default; it
    # never means "disabled".
    #
    # CONSENT_WEB_MAX_PAGES -- public website scans. At most this many unique pages per
    # scan. Must be 1..5: the upper bound is a hard ceiling in code, so no environment value
    # can turn the public profile into a larger one (scan_profiles.MAX_WEB_PAGES).
    consent_web_max_pages: int = Field(default=5, ge=1)
    # SCORING_ENGINE -- which engine serves GET /scans/{id}/assessment: "scorecard" (the ten-row DPDP Website Readiness Scorecard, scoring/scorecard.py, over the 24 checks of scoring/domain_score.py), "scanner" (the seven-domain Scanner Score alone) or "ten_check" (the engine it
    # replaced, kept for rollback until the Scanner Score is verified in production). Anything else is refused at start-up.
    scoring_engine: Literal["scorecard", "scanner", "ten_check"] = "scorecard"
    # CONSENT_APP_MAX_PAGES -- authorized application scans. 0 means "no fixed page-count
    # cap" (see CONSENT_APP_MAX_SECONDS for the optional time deadline); a positive value is an
    # explicit cap for deployments that want one. Negative values are rejected.
    consent_app_max_pages: int = Field(default=0, ge=0, le=1_000_000)
    # CONSENT_APP_MAX_SECONDS -- optional wall-clock deadline for the page-crawl phase of an
    # application scan. 0 (the default) means NO crawl deadline: the crawl runs until it has
    # visited what it can reach. A value of 60..86400 opts back in: the crawl then stops
    # starting new pages when it is spent and the scan finishes with what it has. Whatever is
    # set here, the scan as a whole still has a fixed ceiling (scan_profiles._APP_HARD_CEILING_SECONDS)
    # so a hung browser cannot hold a worker, and its job lease, forever.
    consent_app_max_seconds: int = Field(default=0, ge=0, le=86_400)
    # Whether a whole-site (application) scan needs the domain to have passed DNS ownership verification. True (the default) keeps the original rule: always. False makes it follow the same
    # deployment-wide policy as the 5-page scan (SCANNER_REQUIRE_DOMAIN_VERIFICATION). The `authorized` attestation, the administrator gate and the SSRF check apply either way.
    consent_app_require_verified_domain: bool = True
    # ── Application-scan crawl controls (scanner/crawl_controls.py) ──────────────────────────────
    # What an authorized caller may ask for on POST /scans/application. Each value is a request clamped to the ceiling here; the public web profile
    # ignores all of them. The defaults apply when a request names nothing. Validated at start-up like the bounds above.
    consent_app_crawl_max_depth_ceiling: int = Field(default=50, ge=1, le=1_000)
    consent_app_default_max_urls: int = Field(default=10_000, ge=1, le=10_000_000)
    consent_app_max_urls_ceiling: int = Field(default=1_000_000, ge=1, le=10_000_000)
    consent_app_concurrency_ceiling: int = Field(default=16, ge=1, le=256)
    consent_app_default_rps: float = Field(default=5.0, gt=0, le=1_000)
    consent_app_rps_ceiling: float = Field(default=20.0, gt=0, le=1_000)
    # Pause launching pages while the scanner's browsers (this process and its children) use more than the budget. 0 = no budget. The ceiling is the
    # most a caller may ask for; the budget itself is chosen per scan.
    consent_app_memory_budget_ceiling_mb: int = Field(default=16_384, ge=0, le=1_048_576)

    @field_validator("scanner_max_pages", "consent_web_max_pages")
    @classmethod
    def _public_scans_are_capped_at_five_pages(cls, value: int) -> int:
        """A public scan never covers more than MAX_WEB_PAGES (5) pages, whatever the environment says. A larger value
        left in an older .env (this used to accept up to 25) is clamped, not rejected: refusing to start
        would turn a tightened limit into an outage, and honouring it would break the limit."""
        from app.scanner.scan_profiles import MAX_WEB_PAGES

        return min(value, MAX_WEB_PAGES)

    @field_validator("consent_app_max_seconds")
    @classmethod
    def _deadline_is_off_or_sensible(cls, value: int) -> int:
        if 0 < value < 60:
            raise ValueError("CONSENT_APP_MAX_SECONDS must be 0 (no deadline) or at least 60")
        return value
    scanner_timeout_seconds: int = 30
    scanner_user_agent: str = "ConsivaConsentAgent/0.1"
    # What to do when the site's robots.txt cannot be READ (a network error or timeout, HTTP 5xx or 429, a redirect to another site), so what the site permits is unknown.
    #   disallow (default, RFC 9309): do not scan on a guess. The scan fails with a retryable error, the queue tries again with growing waits, and if the file stays unreadable the
    #            scan ends as failed with the reason and nothing is assessed.
    #   allow:   scan anyway, with a WARNING in the worker log. Only for a deployment that accepts visiting pages a site might have excluded.
    # A robots.txt that answers 4xx (the site publishes none) or exceeds 5 redirects is "unavailable" under the RFC and never blocks a scan, whichever is set.
    scanner_robots_unreadable_policy: Literal["disallow", "allow"] = "disallow"
    # 0 = no limit (the default). Requests are never refused for volume: they queue, and the worker takes them as the machine has room (app/jobs/capacity.py), fairly
    # between organisations. A number above 0 is an opt-in cost ceiling that answers HTTP 429 once reached.
    scanner_max_scans_per_org_per_day: int = Field(default=0, ge=0)
    # Most scans one organisation may have WAITING (status "queued", not yet taken by a worker) at once. 0 = no ceiling (the default, nothing changes). Above 0, a new scan is
    # refused with HTTP 429 while that many are already waiting, so a flood from one organisation cannot grow the queue without bound; scans that are running or finished do not count.
    scanner_max_queued_scans_per_org: int = Field(default=0, ge=0)
    # How long the scanner waits for a site's robots.txt, per request. A site's bot protection often answers an automated client slowly rather than refusing it (in.louisvuitton.com served
    # robots.txt with HTTP 200 after 8.3 s, so the former fixed 5 s failed the scan). One further try is made after a timeout. An unreadable robots.txt still stops the scan unless
    # SCANNER_ROBOTS_UNREADABLE_POLICY=allow.
    scanner_robots_timeout_seconds: int = Field(default=15, ge=3, le=60)
    # A scheduled (monitoring) scan is not started again for this many hours after the website's last scan failed for a reason that scanning again cannot change (robots.txt disallows the scanner,
    # an expired or invalid certificate, access denied, a login required: scanner/failure_catalog.py). Without it a schedule repeats the same refused request every interval, for as long as the
    # site's owner has not fixed it. The schedule is moved on as usual, so it tries again once the pause is over. A scan someone requests by hand is never held back. 0 = no pause.
    scheduled_scan_permanent_failure_pause_hours: int = Field(default=24, ge=0, le=720)
    # How long a navigation that fails for a reason that can pass (a timeout, a resolver blip, the site answering "try again") is retried, with growing waits
    # between attempts, before it is given up. A TIME window rather than a fixed number of attempts: a short outage no longer ends a scan after three
    # immediate tries, and an error that retrying cannot fix (a bad certificate, an HTTP 403) is not retried at all. The entered address gets the longer window
    # (without it there is no scan); any other page, the shorter one (it is skipped and the crawl goes on).
    scanner_nav_retry_seconds_seed: int = Field(default=120, ge=5, le=900)
    scanner_nav_retry_seconds_page: int = Field(default=45, ge=5, le=600)
    # After this many pages in a row time out (a page that loads in between starts the count again), the crawl stops starting new pages: a site whose pages keep timing out
    # will not answer the next one either, and each try costs a worker slot for about a minute (measured: one such site held a slot for 184 s while the median scan took
    # 5 s). The scan completes with what it has and the report says the site was too slow. 0 = never stop early.
    scanner_stop_after_consecutive_timeouts: int = Field(default=3, ge=0, le=50)
    # How many page navigations may be in flight at once in ONE worker process, across every scan it is running. Each scan crawls several pages and runs two
    # more browsers' worth of passes; with several scans per worker the total could far exceed what the machine can load, and pages then time out on each other.
    # Above this number a navigation waits its turn (its own timeout starts when it does), so more concurrent scans take longer instead of failing.
    # 0 = decide from the machine: twice the CPU count, between 6 and 32.
    scanner_max_concurrent_navigations: int = Field(default=0, ge=0, le=256)
    # How many times a job (a scan, an analysis) may be run before it is left failed. A job that cannot succeed (ScanNotPossible) is never retried, whatever
    # this says. The wait before a retry doubles each time (30 s, 1 min, 2 min, 4 min, 8 min ... at most 15 min), so six attempts ride out an outage of about
    # 15 minutes; raise it to ride out a longer one.
    job_max_attempts: int = Field(default=6, ge=1, le=20)
    # The PDF report (services/report_pdf_service.py): headless Chromium opens the web report page and prints it. `report_frontend_url` is where
    # THIS process reaches the web app: the frontend service on the compose network by default, an address such as http://127.0.0.1:5173 when the API
    # runs outside Docker. It is never taken from a request. A finished PDF is kept for `report_pdf_cache_seconds` so repeated downloads of one scan
    # do not each start a browser; at most `report_pdf_max_concurrent` browsers run at once.
    report_frontend_url: str = "http://frontend:8080"
    report_pdf_timeout_seconds: int = Field(default=90, ge=10, le=600)
    report_pdf_max_concurrent: int = Field(default=2, ge=1, le=8)
    # When set, a source's `credential_ref` (the name of the environment variable holding its secret) must start with this. Empty = only the platform's own
    # variables are refused (app/core/credential_refs.py). Set it, and name each source's variable to match, to allow only variables made for sources.
    credential_ref_required_prefix: str = ""
    report_pdf_cache_seconds: int = Field(default=120, ge=0, le=3600)
    # Pre-generated PDFs (services/report_cache_service.py) are kept this many days, then dropped the next time one is stored.
    report_pdf_retention_days: int = Field(default=30, ge=1, le=365)
    # REPORT_REQUIRE_APPROVAL -- when true, a report PDF is downloadable only after an administrator has approved it for release (services/report_approval_service.py).
    # Administrators can always download a report to review it. Off by default so that existing deployments keep behaving as they do today.
    report_require_approval: bool = False
    # REPORT_QUALITY_OWNER -- the named person accountable for the quality of customer reports (shown in the approval record and the version route). Free text, e.g. "Name <email>".
    report_quality_owner: str = ""
    # Bounded concurrent page fetching for the pre_consent crawl (moved here from a
    # hardcoded crawler.py constant so ops can tune it per deployment without a code
    # change). Default of 4 is the value already measured live against a real 25-page
    # site (see crawler.py's own docstring) -- not changed, just made configurable.
    scanner_max_concurrent_pages: int = 4
    # Start the Accept and Reject passes (each in its own fresh browser context) while the page crawl is still running, instead of after it. They need only the
    # entered address and robots.txt, both known before the crawl, so the scan takes as long as the longer of the two. Off = the previous order.
    scanner_overlap_consent_passes: bool = True
    # Pages after the first do not download large photographs (scanner/image_blocking.py): trackers, beacons and the first page are never affected.
    scanner_skip_secondary_page_images: bool = True
    # India (DPDP) is this product's target compliance audience, so the scanner
    # presents as an Indian-locale browser by default -- this is a request-header/
    # navigator hint only. It does NOT affect network egress IP, and it does NOT make
    # a geo-IP-gated CMP show a banner it wouldn't otherwise show to this server's
    # actual vantage point -- that limitation needs a real India-region proxy/egress,
    # which is a separate infrastructure decision, not something these two settings
    # can substitute for.
    scanner_locale: str = "en-IN"
    scanner_accept_language: str = "en-IN,en;q=0.9"
    # When True, a scan is refused unless the target domain has passed DNS-TXT
    # ownership verification (websites.verified_at set). Default False so the
    # existing self-attestation demo flow keeps working; flip on before any
    # production pilot per the master reference's Critical fix list.
    scanner_require_domain_verification: bool = False

    # RAG
    # Chunks whose pgvector cosine DISTANCE exceeds this are dropped rather than
    # padded into the LLM prompt as fake-relevant context. Real observed distances
    # for genuinely-relevant chunks in live scans sit around 0.77-0.83, so 0.95 is
    # deliberately loose -- it only excludes chunks that are barely related at all.
    # Tune only against test_rag_retrieval_quality.py runs on live infrastructure.
    rag_max_distance: float = 0.95

    # EMBEDDING calls (RAG queries) go to a hosted endpoint that is intermittently unresponsive: measured against it directly, a
    # request either answers in 0.3-3s or never answers at all (5 of 11 test requests hung for the full 30s; three identical requests
    # sent at once gave two answers in ~0.47s and one hang). Waiting out a hang and then retrying (the old 6s x 3 attempts, twice) failed
    # a real scan after 39s. So a call is HEDGED: if it has not answered after `embed_hedge_after_seconds`, an identical request is sent
    # alongside it, up to `embed_max_retries` extra requests in all, and the first answer wins. `embed_timeout_seconds` is the deadline
    # for the whole call, hedges included. A healthy call is unchanged (one request, 0.3s); a hang costs ~1.5s instead of a failure.
    embed_timeout_seconds: float = Field(default=12.0, ge=1.0, le=120.0)
    embed_max_retries: int = Field(default=3, ge=0, le=5)
    embed_hedge_after_seconds: float = Field(default=1.5, ge=0.2, le=30.0)

    # LLM
    # Shared wall-clock budget for one analysis's ENTIRE LLM effort, across all three
    # retry layers (graph validation retry x schema-repair retry x network retry).
    # Without it, the theoretical worst case is 3x3x3 = 27 real NVIDIA calls each with
    # its own 60s timeout. 480s comfortably exceeds the slowest successful run ever
    # observed live (302s during real NVIDIA endpoint degradation) -- a tighter value
    # would have converted that real success into a failure.
    llm_deadline_seconds: int = 480

    # Action Module notifications (master reference §5/§8: "email/alert
    # notifications"). Unset by default -- no notification is ever silently claimed as
    # sent without a real endpoint configured. Point this at a real Slack/Discord/MS
    # Teams "incoming webhook" URL (all three accept a POST-JSON-to-a-URL contract) or
    # any custom endpoint that does the same; transitioning a notification action to
    # "done" performs a real HTTP POST here and only succeeds if that POST succeeds.
    notification_webhook_url: str | None = None
    # Shared secret for signing outbound /consent-agent webhooks (HMAC-SHA256 over
    # "<timestamp>.<body>", sent as X-Consiva-Signature). Optional so development works
    # without one, but a delivery made without it is one the receiver cannot
    # authenticate -- webhook_service logs a warning on every unsigned send rather than
    # letting that pass silently. Set it before any external integration.
    # Browser origins allowed to call this API, comma-separated:
    #   CORS_ALLOWED_ORIGINS=https://consiva.ai,https://app.consiva.ai
    #
    # Production had NO CORS configuration at all -- the only middleware was gated to
    # app_env=="development" -- so a browser on any real origin was blocked outright
    # and the website team could not integrate without editing this file. Empty stays
    # the default: an API with no browser client should not answer preflights, and a
    # wildcard on a credentialed API is not an option.
    cors_allowed_origins: str = ""

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_allowed_origins.split(",") if o.strip()]


    webhook_signing_secret: str | None = None

    # Fixed external-partner notification channel (ROPA run + Consent Agent API
    # scan completion/failure). Distinct from webhook_signing_secret above: that
    # one signs a CALLER-supplied per-scan webhook_url with Consiva's own scheme;
    # this is ONE operator-configured destination per deployment (set
    # differently in UAT vs production, same as cors_allowed_origins already
    # is), signed with the partner's own scheme
    # (X-Agent-Timestamp/X-Agent-Signature), not ours. Unset means these events
    # are simply not sent -- no error, no retry.
    agent_webhook_url: str | None = None
    agent_webhook_secret: str | None = None

    # Scans per organisation per hour through the integration API, on top of the
    # existing per-day ceiling. A browser crawl costs real CPU and a real LLM call, so
    # an integrator looping on POST /scans is a cost-and-capacity problem well before
    # the daily limit notices.
    # 0 = no limit (the default); see scanner_max_scans_per_org_per_day.
    consent_api_scans_per_hour: int = Field(default=0, ge=0)

    notification_webhook_timeout_seconds: int = 10

    # App
    # No default: a misconfigured deployment that forgets to set this must fail to
    # start, not silently default to "development" and leave app/api/v1/routes/dev.py's
    # unauthenticated demo-token-minting endpoint open in production.
    app_env: str
    log_level: str = "INFO"

    # OPEN ACCESS: no login screen, in any environment.
    # When true, POST /api/v1/dev/auto-login signs every visitor in as the oldest user
    # in the database, with no password. Anyone who can reach the URL gets that user's
    # full access. Chosen deliberately for consiva-agent.gignati.com; leave it false on
    # any deployment holding data that must not be public. The frontend reads the same
    # switch at build time (VITE_OPEN_ACCESS, passed by docker-compose.prod.yml).
    open_access: bool = False

    @property
    def auto_login_enabled(self) -> bool:
        return self.app_env == "development" or self.open_access

    @property
    def scan_budget_seconds(self) -> float:
        """Overall wall-clock ceiling for one scan: how long scanner/crawler.py lets a
        single crawl run before aborting it.

        Derived from the per-page navigation timeout times the page cap, plus headroom
        for browser startup and the two consent-interaction passes. It lives here, on
        the settings both sides already read, because two unrelated modules need the
        same number: crawler.py enforces it, and jobs/queue.py has to set its
        stale-job threshold ABOVE it. Those two had drifted -- a hardcoded 10-minute
        threshold against an 870-second budget -- and a duplicated formula is how they
        would drift again.
        """
        return self.scanner_max_pages * self.scanner_timeout_seconds + 120

    @property
    def psycopg_database_url(self) -> str:
        """`database_url` uses SQLAlchemy's `postgresql+asyncpg://` driver syntax —
        psycopg (used directly by the LangGraph checkpointer, not through SQLAlchemy)
        doesn't understand the `+asyncpg` qualifier and errors on it. Strip it here
        rather than maintain two separate connection strings in .env."""
        return self.database_url.replace("postgresql+asyncpg://", "postgresql://", 1)


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
