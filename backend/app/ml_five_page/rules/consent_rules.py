"""Deterministic consent classification and rule checks — docs/architecture §10 Phase 1
("deterministic lookup, rules, human review... before any ML"). Runs before the LLM is
ever called; the LLM only reasons over what these rules already established.

Two distinct stages, matching docs/architecture §D/§E:
- `classify_scan()` runs at SCAN time (in scan_service, right after crawling): tags
  vendor/category onto raw evidence so it's immediately useful once persisted.
- `evaluate_consent_rules()` runs at ANALYZE time (in the classify_rules agent node):
  produces the actual risk findings, reading the now-persisted (already-tagged)
  evidence back out of the database as plain dicts.
"""

import re
from dataclasses import dataclass
from urllib.parse import urlparse

import tldextract
from pydantic import BaseModel, Field

from app.ml_five_page.lookup.matcher import LookupEntry, match_cookie_lookup
from app.ml_five_page.rules.consent_observation import banner_not_displayed as _banner_not_displayed
from app.ml_five_page.rules.consent_observation import script_failure_note
from app.ml_five_page.rules.tracker_catalog import match_vendor
from app.ml_five_page.scanner.schemas import CookieRecord, ScanResult, ThirdPartyServiceRecord, TrackerRecord

PERSONAL_DATA_FIELD_HINTS = (
    "email", "phone", "mobile", "name", "address", "dob", "birth", "pan", "aadhaar", "passport",
)


class RuleFinding(BaseModel):
    rule_id: str  # "R-001" style, per master prompt §6
    rule_version: str = "1.0"
    category: str  # "analytics" | "marketing" | "functional" | "other"
    risk_level: str  # "low" | "medium" | "high"
    summary: str
    evidence_ids: list[str] = Field(default_factory=list)
    confidence: str  # "high" | "low" — "low" routes to the LLM/RAG for a narrative + always to human review


class RulesClassification(BaseModel):
    cookies: list[CookieRecord]
    trackers: list[TrackerRecord]
    third_party_services: list[ThirdPartyServiceRecord]


def classify_cookie(cookie: CookieRecord, lookup_entries: list[LookupEntry] = ()) -> CookieRecord:
    """DB-backed lookup (Open Cookie Database) first — Build Plan Component 3, Layer 1 —
    falling back to the hardcoded vendor-signature catalog for anything the cookie
    dataset doesn't cover. `lookup_entries` defaults to empty so this stays callable
    (and unit-testable) without a DB session."""
    match = match_cookie_lookup(cookie.name, list(lookup_entries), cookie.domain)
    if match is not None:
        return cookie.model_copy(update={"vendor": match.vendor, "category": match.category, "source": "lookup"})

    sig = match_vendor(domain=cookie.domain, cookie_name=cookie.name)
    if sig is None:
        return cookie
    return cookie.model_copy(update={"vendor": sig.vendor, "category": sig.default_category, "source": "rule"})


_STATIC_ASSET_RESOURCE_TYPES = frozenset({"image", "media", "font"})


def _is_likely_static_asset(tracker: TrackerRecord) -> bool:
    """A real live scan found the large majority of "unclassified trackers" on a real
    site were plain product-image files served from the site's own CDN bucket (no
    query string, no script/XHR behavior) -- flagged identically to an actual tracking
    script/pixel by the raw content-agnostic detector (tracker_detector.py), which
    inflated "could not classify" findings with noise rather than real risk signal.
    A REAL tracking pixel (Meta/Google Ads 1x1 gifs, analytics beacons) is also often
    an "image"-type request, so resource_type alone isn't a safe filter -- those
    consistently carry a query string (tracking ids/session params), which a plain
    static asset URL essentially never does. Requiring BOTH signals together is what
    keeps this from silently reclassifying a real disguised-as-image tracking pixel."""
    return tracker.resource_type in _STATIC_ASSET_RESOURCE_TYPES and "?" not in tracker.script_src and not _looks_like_a_beacon(tracker.script_src)


# Words that name a request as a measurement beacon, in the host's first label or a path segment: "/pixel.gif", "/collect", "analytics.example.net/i.png". An image request that carries one is
# NOT called a static asset even without a query string: that would label a tracking pixel "functional" and let a "no analytics before consent" check pass on it. It stays unclassified, which
# the score reports as "unclassified items fired before consent" for a reviewer (rule R-008), not as a pass.
_BEACON_WORDS = re.compile(r"(?:^|[/._-])(?:pixel|pixels|beacon|beacons|track|tracker|tracking|collect|analytics|impression|impressions|pageview|spacer|telemetry|1x1)(?:$|[/._-])", re.IGNORECASE)


def _looks_like_a_beacon(url: str) -> bool:
    parts = urlparse(url)
    first_label = (parts.hostname or "").split(".")[0]
    return bool(_BEACON_WORDS.search(f"/{first_label}") or _BEACON_WORDS.search(parts.path or ""))


def classify_tracker(tracker: TrackerRecord) -> TrackerRecord:
    """No script-src data exists in the (cookie-only) Open Cookie Database, so trackers
    classify via the vendor-signature catalog first, falling back to a static-asset
    heuristic (see _is_likely_static_asset) for anything the catalog doesn't cover --
    unlike a real vendor match, this doesn't identify WHO the resource belongs to, only
    WHAT KIND of request it is, so it's recorded with a distinct vendor label rather
    than pretending to be a specific vendor classification."""
    sig = match_vendor(script_src=tracker.script_src)
    if sig is not None:
        return tracker.model_copy(update={"vendor": sig.vendor, "category": sig.default_category, "source": "rule"})
    if _is_likely_static_asset(tracker):
        return tracker.model_copy(update={"vendor": "Static CDN Asset", "category": "functional", "source": "rule"})
    return tracker


def _registered_domain(url: str) -> str:
    ext = tldextract.extract(url)
    return f"{ext.domain}.{ext.suffix}" if ext.suffix else ext.domain


# Which DPDP Act 2023 provision each deterministic rule is actually about -- verified
# against the Act's own text in the knowledge base (knowledge_documents "DPDP Act
# 2023"), not guessed:
#   Section 4  grounds for processing (the umbrella that names consent and "certain
#              legitimate uses" as the two lawful bases)
#   Section 5  notice
#   Section 6  consent, INCLUDING sub-section (4)'s right to withdraw consent
#   Section 7  "certain legitimate uses" -- an EXEMPTION from needing consent at all,
#              not an obligation about consent/notice/withdrawal. A live scan cited
#              finding R-001/R-003 (tracking before consent / after Reject) against
#              "section 7 (legitimate uses)" -- the wrong provision for a finding
#              about consent not being honoured; that chunk also turned out to be a
#              chunker false-positive (a mid-sentence cross-reference to "section 7"
#              inside a DIFFERENT section's text, matched as if it were a heading --
#              see rag/chunker.py's own documented limitation on this exact failure
#              mode).
# This is NOT a mapping the LLM is told to trust blindly or that gets written onto a
# finding as a citation directly -- it only steers retrieve_rag.py's query toward the
# right provision. Whatever chunk actually comes back still has to survive
# validate_output.py's grounding check before it can be cited.
RULE_DPDP_TOPIC_HINTS: dict[str, str] = {
    "R-001": "consent under section 6, processing personal data before consent is given",
    "R-002": "notice under section 5 and consent under section 6",
    "R-003": "withdrawal of consent under sub-section (4) of section 6",
    "R-004": "notice under section 5, processing personal data without notice",
    "R-005": "withdrawal of consent under sub-section (4) of section 6, consent as easy to withdraw as to give",
    "R-006": "notice under section 5",
    "R-007": "notice under section 5",
}


# Field/record categories a DPDP consent violation claim is actually about. A request
# classified into neither (fonts, CDN assets, first-party functional scripts) is not
# evidence of tracking without consent, whatever consent state it was observed in.
_CONSENT_RELEVANT_CATEGORIES = ("analytics", "marketing")


def _grouped_state_counts(records, *, vendor_of) -> dict[str, dict[str, int]]:
    """Shared core for tracker_consent_state_counts/cookie_consent_state_counts below:
    per consent-state, per-category DISTINCT-VENDOR counts (a set, not a running
    total), so ten requests to the same analytics endpoint count once, not ten --
    reusing the same vendor-grouping idea derive_third_party_services already applies
    to the third-party-services list, rather than a second implementation of it."""
    buckets: dict[str, dict[str, set[str]]] = {}
    for record in records:
        if record.category not in _CONSENT_RELEVANT_CATEGORIES:
            continue
        vendor = vendor_of(record)
        for state in record.consent_states:
            bucket = buckets.setdefault(state, {c: set() for c in _CONSENT_RELEVANT_CATEGORIES})
            bucket[record.category].add(vendor)
    return {
        state: {
            **{c: len(vendors) for c, vendors in bucket.items()},
            "total": len(set().union(*bucket.values())) if bucket else 0,
        }
        for state, bucket in buckets.items()
    }


def tracker_consent_state_counts(trackers: list[TrackerRecord]) -> dict[str, dict[str, int]]:
    """Per-consent-state tracker counts restricted to analytics/marketing-classified
    trackers -- not fonts, CDN assets or first-party functional scripts, which
    classify_tracker already tells apart (see its own docstring) -- grouped by vendor
    (falling back to the request's registered domain when a category-matched tracker
    somehow has no vendor, which should not happen in practice but is handled rather
    than assumed).

    This replaced counting every collected tracker toward "N trackers fired before
    consent": a real scan (swaransoft.com, scan 2f942a64) reported 44 pre-consent and
    36 post-reject trackers that way, when `trackers_found` for that scan was 56 total
    and the large majority were static assets, not analytics/marketing scripts -- and
    a tracker firing on every one of 25 pages was counted 25 times instead of once.
    """
    return _grouped_state_counts(
        trackers, vendor_of=lambda t: t.vendor or _registered_domain(t.script_src)
    )


def cookie_consent_state_counts(cookies: list[CookieRecord]) -> dict[str, dict[str, int]]:
    """Same restriction and vendor-grouping as tracker_consent_state_counts, for
    cookies."""
    return _grouped_state_counts(
        cookies, vendor_of=lambda c: c.vendor or c.domain or c.name
    )


def derive_third_party_services(trackers: list[TrackerRecord]) -> list[ThirdPartyServiceRecord]:
    """Rolls up individual tracker script observations into one record per vendor (or,
    for unrecognized scripts, per registered domain) — the granularity the required
    scan output's `third_party_services` list is meant to convey."""
    grouped: dict[str, ThirdPartyServiceRecord] = {}
    for i, tracker in enumerate(trackers):
        domain = _registered_domain(tracker.script_src)
        key = tracker.vendor or domain
        if key not in grouped:
            grouped[key] = ThirdPartyServiceRecord(
                local_id=f"service-{i}",
                service_name=key,
                category=tracker.category,
                domains=[],
                detection_method="script_src",
            )
        if domain not in grouped[key].domains:
            grouped[key].domains.append(domain)
    return list(grouped.values())


def classify_scan(scan: ScanResult, lookup_entries: list[LookupEntry] = ()) -> RulesClassification:
    trackers = [classify_tracker(t) for t in scan.trackers]
    return RulesClassification(
        cookies=[classify_cookie(c, lookup_entries) for c in scan.cookies],
        trackers=trackers,
        third_party_services=derive_third_party_services(trackers),
    )


def _has_personal_data_fields(fields: list[dict]) -> bool:
    return any(
        any(hint in (field.get("name") or "").lower() for hint in PERSONAL_DATA_FIELD_HINTS)
        for field in fields
    )


def _hosts_of(items: list[dict], limit: int = 5) -> list[str]:
    """Distinct page hosts the items were observed on (trackers carry `page_url`; cookies carry
    `observations[].page_url`). Items that cannot name a page contribute nothing -- never a guess."""
    hosts: list[str] = []
    for item in items:
        urls = [item.get("page_url")] + [
            o.get("page_url") for o in item.get("observations") or [] if o.get("consent_state") == "pre_consent"
        ]
        for url in urls:
            host = urlparse(url).hostname if url else None
            if host and host not in hosts:
                hosts.append(host)
    return hosts[:limit]


def _observed_on(items: list[dict]) -> str:
    hosts = _hosts_of(items)
    return f" Observed on: {', '.join(hosts)}." if hosts else ""


@dataclass(frozen=True)
class ConsentContext:
    """What the consent rules (and the requirements reading, app/scoring/requirements.py) both need to know about one scan's evidence.
    Derived in ONE place so a finding and a score requirement can never disagree about, say, whether the banner was shown."""
    cookies: list[dict]
    trackers: list[dict]
    forms: list[dict]
    pages: list[dict]
    policy_types: set[str]
    signals: dict | None
    mechanism_type: str
    non_essential: list[dict]
    interaction_evidence: dict
    accept_outcome: str | None
    reject_outcome: str | None
    reject_confirmed: bool
    interaction_page: str | None
    framed_sites: list[str]
    banner_not_displayed: bool
    # True when the scan carries the three-pass consent-state record (accept_interaction present, or any item has states).
    three_pass: bool
    # The result of reading the site's privacy and cookie policy text (app/policy/analysis.py), when there is one. The consent rules never read it; the DPDP
    # score uses it for the checks that are answered by what the policy says (contact, means to exercise rights, grievance system).
    policy_analysis: dict | None = None
    # Addresses of privacy or policy pages the scan found a link to but could not load (a 404, a timeout, a block). Such a page brought no evidence, so it is not a page scanned,
    # but it is not proof that no policy exists either: the requirements reading says the notice could not be verified, not that it is missing.
    unloaded_policy_urls: tuple[str, ...] = ()


# How a page record ends when the attempt brought no page (scanner/schemas.py PageRecord.discovered_via).
_PAGE_NOT_LOADED = frozenset({"failed", "timeout", "robots_disallowed"})


def build_consent_context(evidence: dict) -> ConsentContext:
    cookies = evidence["cookies"]
    trackers = evidence["trackers"]
    policy_types = {p["policy_type"] for p in evidence["policies"]}
    signals = evidence["consent_signals"][0] if evidence["consent_signals"] else None
    mechanism_type = signals["mechanism_type"] if signals else "unknown"
    non_essential = [c for c in cookies if c["category"] in ("analytics", "marketing")] + [
        t for t in trackers if t["category"] in ("analytics", "marketing")
    ]
    interaction_evidence = (signals or {}).get("evidence", {}) or {}
    # A page record also exists for an attempt that did not load ("failed", "timeout", "robots_disallowed"). Those pages brought no
    # evidence, so they are not pages scanned: counting them overstated "pages scanned" and could hide a scan where nothing loaded.
    # A record with no recorded outcome (a scan stored before it was kept) is still counted, as before.
    pages = [p for p in evidence.get("pages", []) if p.get("discovered_via") not in _PAGE_NOT_LOADED]
    unloaded_policy_urls = tuple(sorted({p["url"] for p in evidence.get("pages", []) if p.get("discovered_via") in _PAGE_NOT_LOADED and re.search(r"privacy|policy", p.get("url") or "", re.I)}))
    accept_outcome = interaction_evidence.get("accept_interaction")
    reject_outcome = interaction_evidence.get("reject_interaction")
    reject_confirmed = interaction_evidence.get("reject_click_confirmed") is True
    framed_sites = list(interaction_evidence.get("framed_sites") or [])
    banner_not_displayed = _banner_not_displayed(mechanism_type, interaction_evidence)
    three_pass = "accept_interaction" in interaction_evidence or any(
        e.get("consent_states") for e in (*cookies, *trackers)
    )
    return ConsentContext(
        cookies=cookies, trackers=trackers, forms=evidence["forms"], pages=pages,
        policy_types=policy_types, signals=signals, mechanism_type=mechanism_type, non_essential=non_essential,
        interaction_evidence=interaction_evidence, accept_outcome=accept_outcome, reject_outcome=reject_outcome,
        reject_confirmed=reject_confirmed, interaction_page=interaction_evidence.get("interaction_page_url"),
        framed_sites=framed_sites, banner_not_displayed=banner_not_displayed, three_pass=three_pass,
        policy_analysis=evidence.get("policy_analysis"), unloaded_policy_urls=unloaded_policy_urls,
    )


def count_phrase(ctx: ConsentContext, items: list[dict]) -> str:
    """"6 analytics/marketing request(s) and 3 cookie(s)": requests and cookies are different things and are counted apart.

    One number for both ("9 cookie(s)/script(s)") disagreed with the report's own tables, which count requests and cookies separately (27 Oct 2026, FR-20261027-D200: 9 in
    the finding, 6 requests and 3 cookies in the consent table). Every finding that counts evidence uses this, so the figures are the same wherever they appear."""
    cookie_ids = {c["id"] for c in ctx.cookies}
    cookies = sum(1 for e in items if e["id"] in cookie_ids)
    requests = len(items) - cookies
    parts = []
    if requests:
        parts.append(f"{requests} analytics/marketing request(s)")
    if cookies:
        parts.append(f"{cookies} analytics/marketing cookie(s)")
    return " and ".join(parts) or "0 analytics/marketing items"


def _recheck_note(ctx: ConsentContext) -> str:
    """What the clean re-check of the pages found (scanner/crawler.py `_recheck_pre_consent`), so the finding says the same as the score's check."""
    recheck = ctx.interaction_evidence.get("pre_consent_recheck") or {}
    pages = recheck.get("pages") or []
    if not pages:
        return ""
    if recheck.get("reproduced"):
        return f" It fired again when {sum(1 for p in pages if p.get('fired'))} of {len(pages)} page(s) were loaded alone in a clean browser."
    if recheck.get("complete"):
        return f" It did not fire again when each of the {len(pages)} page(s) was loaded alone in a clean browser."
    return " A clean re-check could not load every page, so it is not known whether this repeats."


def evaluate_consent_rules(evidence: dict) -> list[RuleFinding]:
    """`evidence` is the dict shape produced by
    scan_repository.get_scan_evidence_summary() — real DB ids, already vendor/category
    classified. Called from agents/consent_agent/nodes/classify_rules.py."""
    findings: list[RuleFinding] = []

    ctx = build_consent_context(evidence)
    cookies, trackers, forms = ctx.cookies, ctx.trackers, ctx.forms
    policy_types, signals, mechanism_type = ctx.policy_types, ctx.signals, ctx.mechanism_type
    non_essential = ctx.non_essential
    accept_outcome, reject_outcome, reject_confirmed = ctx.accept_outcome, ctx.reject_outcome, ctx.reject_confirmed
    interaction_page, framed_sites = ctx.interaction_page, ctx.framed_sites
    banner_not_displayed = ctx.banner_not_displayed
    # Another site that the scanned page only frames (a frameset wrapper). What the visitor sees was not scanned, so a
    # claim that something is ABSENT (no banner, no privacy policy) describes the wrapper, not the site. See R-012.
    framed_note = (
        f" This page only displays another site ({framed_sites[0]}) in a frame, so this describes the wrapper page, "
        "not what visitors see -- see R-012."
        if framed_sites else ""
    )

    # R-001 / R-003 depend on the three-pass consent-state scan (crawler.py). Both stay
    # silent (not "no violation found") until an item is actually observed in that state —
    # `consent_states` defaults to [] for scans/fixtures that predate three-pass scanning.
    pre_consent_hits = [e for e in non_essential if "pre_consent" in e.get("consent_states", [])]
    if pre_consent_hits:
        findings.append(RuleFinding(
            rule_id="R-001",
            category="other",
            risk_level="high",
            summary=(
                f"{count_phrase(ctx, pre_consent_hits)} fired BEFORE any "
                "consent interaction." + _observed_on(pre_consent_hits) + _recheck_note(ctx)
            ),
            evidence_ids=[e["id"] for e in pre_consent_hits],
            confidence="high",
        ))

    if non_essential and mechanism_type == "none":
        findings.append(RuleFinding(
            rule_id="R-002",
            category="other",
            risk_level="high",
            summary=(
                f"{count_phrase(ctx, non_essential)} detected but no "
                "consent banner or CMP was found on the scanned pages." + framed_note
            ),
            evidence_ids=[e["id"] for e in non_essential],
            confidence="low" if framed_sites else "high",
        ))

    # R-003 asserts a specific human action -- that somebody clicked Reject and the
    # tracking carried on anyway -- so it may only fire when that click actually
    # happened. The scanner records post_reject evidence for the whole pass whether or
    # not the Reject control was successfully operated, so keying off consent_states
    # alone reported "AFTER the visitor clicked Reject", at high risk and high
    # confidence, on scans where Reject was never clicked. That is a compliance report
    # asserting an event that did not occur, and it contradicted R-009/R-010 sitting in
    # the same output at lower severity saying the control could not be reached.
    #
    # Suppressing the other outcomes leaves no silent gap -- each already has its own
    # honest rule, which is why this is a gate and not a downgrade:
    #   clicked+confirmed   R-003, the only outcome its wording is true of
    #   clicked, unconfirmed R-011, a click was dispatched but never observably took
    #                       effect -- so R-009 ("could not be automated") is not true
    #                       either, and the post_reject evidence was gathered in a
    #                       state that was never established
    #   click_failed        R-009, Reject control could not be automated
    #   cmp_not_automatable R-009, same
    #   page_unreachable    R-010, state untested and evidence incomplete
    #   cmp_not_found       R-002, tracking with no consent mechanism at all
    #   absent              silent, the same treatment R-009/R-010 already give a
    #                       missing evidence dict rather than guessing
    post_reject_hits = [e for e in non_essential if "post_reject" in e.get("consent_states", [])]
    if post_reject_hits and reject_outcome == "clicked" and reject_confirmed:
        findings.append(RuleFinding(
            rule_id="R-003",
            category="other",
            risk_level="high",
            summary=(
                f"{count_phrase(ctx, post_reject_hits)} continued firing "
                "AFTER the visitor clicked Reject."
            ),
            evidence_ids=[e["id"] for e in post_reject_hits],
            confidence="high",
        ))

    for form in forms:
        if _has_personal_data_fields(form["fields"]) and mechanism_type == "none":
            findings.append(RuleFinding(
                rule_id="R-004",
                category="functional",
                risk_level="medium",
                summary=f"Form '{form['id']}' collects fields resembling personal data with no "
                        "detected consent mechanism on the page.",
                evidence_ids=[form["id"]],
                confidence="low",
            ))

    if signals and mechanism_type in ("banner", "cmp") and signals["has_reject_all"] is False and not banner_not_displayed:
        findings.append(RuleFinding(
            rule_id="R-005",
            category="other",
            risk_level="medium",
            summary="A consent mechanism was detected but no equally prominent 'reject all' option was found.",
            confidence="high",
        ))

    if "privacy_policy" not in policy_types:
        findings.append(RuleFinding(
            rule_id="R-006",
            category="other",
            risk_level="high",
            summary="No privacy policy page was discovered during the crawl." + framed_note,
            confidence="low" if framed_sites else "high",
        ))

    if non_essential and "cookie_policy" not in policy_types:
        findings.append(RuleFinding(
            rule_id="R-007",
            category="other",
            risk_level="medium",
            summary="Tracking cookies/scripts were detected but no dedicated cookie policy was found.",
            evidence_ids=[e["id"] for e in non_essential],
            confidence="high",
        ))

    unclassified = [t for t in trackers if t["category"] is None] + [c for c in cookies if c["category"] is None]
    pre_unclassified = [e for e in unclassified if "pre_consent" in e.get("consent_states", [])]
    if unclassified:
        findings.append(RuleFinding(
            rule_id="R-008",
            category="other",
            risk_level="medium",
            summary=f"{len(unclassified)} script(s)/cookie(s) did not match any known vendor signature "
                    "and could not be automatically classified"
                    + (
                        f"; {len(pre_unclassified)} of them fired BEFORE any consent interaction, "
                        "so a reviewer must decide whether they are non-essential."
                        if pre_unclassified else "."
                    )
                    + _observed_on(unclassified),
            evidence_ids=[e["id"] for e in unclassified],
            confidence="low",
        ))

    # R-009 / R-010 depend on the three-pass scanner's interaction outcome (crawler.py
    # scan-hardening audit) -- "not just whether a mechanism exists, but whether it
    # could actually be exercised." `evidence` defaults to {} for scans/fixtures that
    # predate this being surfaced, so both stay silent rather than false-positive.
    if mechanism_type in ("banner", "cmp") and reject_outcome in ("cmp_not_automatable", "click_failed"):
        findings.append(RuleFinding(
            rule_id="R-009",
            category="other",
            risk_level="medium",
            summary=(
                (
                    f"A consent tool ({signals.get('cmp_vendor') or mechanism_type}) is loaded, but no consent banner was "
                    "displayed to the scanner, so Accept and Reject could not be tested. Some sites show the banner only "
                    "to visitors in certain regions; scan from the audience's region, or scan a page where it appears."
                    + script_failure_note(ctx.interaction_evidence)
                    if banner_not_displayed else
                    f"A consent mechanism ({mechanism_type}"
                    + (f", {signals.get('cmp_vendor')}" if signals.get("cmp_vendor") else "")
                    + f") was detected, but its Reject control could not be automated ({reject_outcome}) -- "
                    "either a non-standard/bespoke banner, or Reject is genuinely harder to reach than Accept."
                )
                + (
                    f" Accept and Reject were only tried on {interaction_page}; if the banner appears only on other "
                    "pages of the site, scan one of those pages directly to test it."
                    if interaction_page else ""
                )
            ),
            confidence="low",  # a scanner automation limitation, not confirmed non-compliance -- routes to human review
        ))

    if framed_sites:
        findings.append(RuleFinding(
            rule_id="R-012",
            category="other",
            risk_level="medium",
            summary=(
                f"This address is a wrapper that displays another site ({', '.join(framed_sites[:3])}) in a frame. What "
                "visitors actually see was not scanned, so the consent banner, trackers, cookies and policies reported here "
                f"describe the wrapper page only. Scan {framed_sites[0]} directly to assess the site itself."
            ),
            confidence="high",
        ))

    if reject_outcome == "clicked" and not reject_confirmed:
        findings.append(RuleFinding(
            rule_id="R-011",
            category="other",
            risk_level="medium",
            summary=(
                "Reject state could not be reliably tested: a Reject control was clicked, but "
                "the consent banner did not observably record the choice (it stayed on screen, "
                "or could not be inspected). Post-reject observations from this scan do not "
                "show what happens after a visitor rejects consent."
            ),
            confidence="low",  # an automation limit, not confirmed non-compliance -- routes to human review
        ))

    untested_states = [
        state for state, outcome in (("post_accept", accept_outcome), ("post_reject", reject_outcome))
        if outcome == "page_unreachable"
    ]
    if untested_states:
        findings.append(RuleFinding(
            rule_id="R-010",
            category="other",
            risk_level="medium",
            summary=(
                f"The following consent state(s) could not be tested because the page was unreachable "
                f"during that pass: {', '.join(untested_states)}. This scan's evidence for those states is "
                "incomplete, not a confirmed absence of tracking."
            ),
            confidence="low",
        ))

    return findings
