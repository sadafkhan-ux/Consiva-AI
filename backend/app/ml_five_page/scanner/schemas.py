"""Structured scan evidence — the ONLY thing that crosses from the scanner into the
rest of the pipeline. Raw HTML/DOM never leaves this module (docs/architecture §5/§I).

Every record carries a `local_id` (stable within one scan, e.g. "cookie-3") so rules
and LLM output can cite specific evidence before anything has a database UUID.
"""

from typing import Literal

from pydantic import BaseModel, Field

from app.ml_five_page.scanner.url_inventory import UrlInventoryRecord


class PageRecord(BaseModel):
    local_id: str
    url: str
    title: str | None = None
    http_status: int | None = None
    # "seed" | "link" | "sitemap" (how it was discovered, page loaded successfully) --
    # or, when the fetch itself did not succeed (never silently dropped from `pages`,
    # per the scanner-hardening audit's section 4): "robots_disallowed" | "failed" |
    # "timeout". http_status is None in all of the failure cases.
    discovered_via: str | None = None
    # Where the navigation ended after redirects, and the Content-Type the server answered with. None for a page that did not load, and on scans made before they were recorded.
    final_url: str | None = None
    content_type: str | None = None


class FormField(BaseModel):
    name: str
    field_type: str
    required: bool = False
    # Whether a checkbox or radio button is ticked as the page loads (the browser's live state); None for any other control. See page_parser.ParsedFormField.checked.
    checked: bool | None = None
    # The wording beside a checkbox or radio button (see page_parser.field_label); None when the control has none, and on scans made before it was recorded.
    label: str | None = None


class FormRecord(BaseModel):
    local_id: str
    page_local_id: str
    selector: str
    action_url: str | None = None
    method: str | None = None
    fields: list[FormField] = Field(default_factory=list)
    purpose_guess: str | None = None  # set by form_detector heuristics, not the LLM


class CookieObservation(BaseModel):
    """Where and when one consent-state pass first saw a cookie.

    `page_url` is only set when the scan can name the page exactly; it is None rather
    than a guess otherwise. `method` says how the attribution was made:
      "set_cookie_header" -- a Set-Cookie response header loaded by that page set it;
                             `source_request_url` is the response that carried it
      "single_page_load"  -- it first appeared after a step that loaded only that page
      "concurrent_batch"  -- it first appeared after several pages loaded at once and
                             no header names the one that set it (script-set cookies);
                             `candidate_page_urls` lists those pages, `page_url` is None
    `observed_at` is when the scanner saw it: the response time for a header, otherwise
    the time of the cookie-jar read that first contained it."""

    consent_state: str
    page_url: str | None = None
    observed_at: str | None = None
    method: Literal["set_cookie_header", "single_page_load", "concurrent_batch"]
    source_request_url: str | None = None
    candidate_page_urls: list[str] = Field(default_factory=list)


class CookieRecord(BaseModel):
    local_id: str
    name: str
    domain: str | None = None
    path: str | None = None
    expiry: str | None = None  # ISO timestamp or None (session cookie)
    is_first_party: bool | None = None
    # Attributes exactly as the browser reports them (Playwright cookies()); None when
    # the browser gave no value, never defaulted here.
    secure: bool | None = None
    http_only: bool | None = None
    same_site: str | None = None
    # One entry per consent-state pass that saw this cookie -- see CookieObservation.
    observations: list[CookieObservation] = Field(default_factory=list)
    set_by_tracker_local_id: str | None = None
    # category/vendor/source are filled in later by rules/consent_rules.py, not the scanner
    category: str | None = None
    vendor: str | None = None
    source: str | None = None  # "lookup" | "rule" | "llm_interpretation" | "human_confirmed"
    # Which of the three scan passes (pre_consent/post_accept/post_reject) this cookie
    # was observed in — set by the crawler, not classification.
    consent_states: list[str] = Field(default_factory=list)


class TrackerRecord(BaseModel):
    local_id: str
    page_local_id: str | None = None
    script_src: str
    vendor: str | None = None
    category: str | None = None
    source: str | None = None
    consent_states: list[str] = Field(default_factory=list)
    # Playwright's own request classification ("script"/"xhr"/"image"/"font"/...) --
    # scan-time-only signal for classify_tracker()'s static-asset heuristic, not
    # persisted to the DB (Tracker has no such column; nothing downstream needs it
    # once classification has consumed it into vendor/category).
    resource_type: str | None = None


class ThirdPartyServiceRecord(BaseModel):
    local_id: str
    service_name: str
    category: str | None = None
    domains: list[str] = Field(default_factory=list)
    detection_method: str  # "script_src" | "dns" | "cmp_signature" | ...


class PolicyRecord(BaseModel):
    local_id: str
    url: str
    policy_type: Literal["privacy_policy", "cookie_policy", "terms", "other"]
    extracted_text_ref: str | None = None  # pointer into evidence store, not full text


class ConsentSignalRecord(BaseModel):
    mechanism_type: Literal["banner", "cmp", "none", "unknown"]
    cmp_vendor: str | None = None
    has_reject_all: bool | None = None
    has_granular_choices: bool | None = None
    evidence: dict = Field(default_factory=dict)


class ScreenshotRecord(BaseModel):
    """The first screen of the homepage, photographed by the same browser load as the pre-consent crawl. `status` says whether a usable picture
    exists; an image is carried only for "ok". The image travels as base64 text because a scan on Windows reports back through JSON."""
    status: Literal["ok", "blocked", "timeout", "failed"]
    reason: str | None = None
    image_b64: str | None = None
    mime: str = "image/jpeg"
    width: int | None = None
    height: int | None = None
    page_url: str | None = None
    page_title: str | None = None
    http_status: int | None = None


class ScanResult(BaseModel):
    domain: str
    root_url: str
    scanner_version: str
    pages: list[PageRecord] = Field(default_factory=list)
    forms: list[FormRecord] = Field(default_factory=list)
    cookies: list[CookieRecord] = Field(default_factory=list)
    trackers: list[TrackerRecord] = Field(default_factory=list)
    third_party_services: list[ThirdPartyServiceRecord] = Field(default_factory=list)
    policies: list[PolicyRecord] = Field(default_factory=list)
    consent_signals: ConsentSignalRecord
    # Real, observed scan-run diagnostics (retry counts, scroll steps, page failure
    # counts by kind) -- never fabricated, surfaced by scan_service.py into the
    # existing per-stage `agent_run_stages.metadata` via track_stage(). Not evidence
    # about the target site; operational data about how this particular scan ran.
    scan_diagnostics: dict = Field(default_factory=dict)
    # The homepage preview. None only when the scan never reached the point of taking one (an unreachable seed fails the scan first).
    screenshot: ScreenshotRecord | None = None
    # Every URL the scan discovered and what became of it (scanner/url_inventory.py). Empty for a result made before the inventory existed.
    url_inventory: list[UrlInventoryRecord] = Field(default_factory=list)
