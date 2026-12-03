"""Privacy/cookie/terms policy page detection via link text + URL keyword heuristics,
run against links aggregated across the whole crawl (a policy is commonly only linked
from the footer, not necessarily itself crawled)."""

import re

from app.ml_five_page.scanner._domain import registered_domain
from app.ml_five_page.scanner.page_parser import ParsedLink
from app.ml_five_page.scanner.schemas import PolicyRecord
from app.ml_five_page.scanner.url_normalize import normalize_url

#: The most policy text kept per document. A policy is read in full for the content analysis (app/policy), so the old 2,000-character
#: excerpt was far too short; this still bounds what one page can add to the database.
POLICY_TEXT_LIMIT = 60_000
#: Added to the end of a policy text that was cut at POLICY_TEXT_LIMIT, so every later stage can tell a complete text from a partial one (the analysis reads it and reports the text as partially extracted).
TRUNCATION_MARK = "\n[Policy text truncated at 60,000 characters.]"
#: Under this many characters a page's text is not a policy: it is an empty shell, a loading screen or an error page.
MIN_POLICY_TEXT = 200


def policy_text_state(text: str | None) -> str:
    """How much of a policy page's text the scan holds: "empty" (nothing, or too little to be a policy), "partial" (cut at the storage limit) or "extracted". A discovered address is not a read page:
    the three are different findings and the report words them differently."""
    t = (text or "").strip()
    if len(t) < MIN_POLICY_TEXT:
        return "empty"
    return "partial" if t.endswith(TRUNCATION_MARK.strip()) else "extracted"

_KEYWORDS = {
    "privacy_policy": ("privacy",),
    "cookie_policy": ("cookie",),
    "terms": ("terms of service", "terms & conditions", "terms and conditions", "/terms"),
}


# A class or id that names the link as a policy ("privacy-notice-link", "cookie_policy"): read only in this narrow form, so that "cookie-banner" or "privacy-icon" styling does not make a link a policy.
_ATTR_POLICY = re.compile(r"(privacy|cookie)[-_ ]?(policy|notice|statement)")


# Link text longer than this is a sentence, not a link's name. In a sentence "privacy" or "cookie" is an ordinary word: cowrks.com's menu link "Your shared studio for a day. Get more privacy than a lounge
# or cafe with an Executive Day Pass." (to /executive-day-pass, a 404 page) was taken as the privacy policy (2 Dec 2026). A sentence still names a policy when it says so: "privacy policy", "privacy rights".
_LINK_NAME_MAX_WORDS = 8
_POLICY_PHRASE = re.compile(r"\b(privacy|cookies?)\b[\s-]*(policy|policies|notice|statement|rights|settings|preferences|choices|center|centre|charter)\b")


def _text_names_a_policy(text: str) -> bool:
    return len(text.split()) <= _LINK_NAME_MAX_WORDS or _POLICY_PHRASE.search(text) is not None


def _classify_link(link: ParsedLink) -> str | None:
    # Every policy word the class/id names (a link merged from two occurrences can carry "ot-cookie-policy-link privacy-notice-link"): the first match alone made it a cookie policy.
    named_by_attrs = " ".join(m.group(1) for m in _ATTR_POLICY.finditer(link.attrs))
    text = link.text.lower()
    # Only the privacy and cookie words need the guard: the terms keywords are already whole phrases.
    policy_text = text if _text_names_a_policy(text) else ""
    for policy_type, keywords in _KEYWORDS.items():
        haystack = f"{link.href.lower()} {text if policy_type == 'terms' else policy_text} {named_by_attrs}"
        if any(kw in haystack for kw in keywords):
            return policy_type
    return None


def detect_policies(
    all_links: list[ParsedLink], crawled_page_text: dict[str, str], site_domain: str
) -> list[PolicyRecord]:
    """`site_domain` restricts acceptance to links whose registrable domain matches the
    scanned site's own -- a live scan of swaransoft.com accepted https://copilots.in/
    as its privacy policy and https://consiva.ai/ as its cookie policy, purely because
    those pages' URL/link text happened to contain "privacy"/"cookie"; neither domain
    has anything to do with the scanned site. Rejected outright rather than kept and
    flagged: a policy link pointing at an unrelated domain is not evidence of anything
    about THIS site's compliance, so keeping it under a different status still risks
    it being read as real. `registered_domain` is the same eTLD+1 helper crawler.py
    already uses for its own first-party/third-party tracker split, reused here rather
    than a second domain-comparison written from scratch."""
    site_registered = registered_domain(site_domain)
    seen_urls: set[str] = set()
    records: list[PolicyRecord] = []
    counter = 0
    # Looked up by the page's canonical spelling, so a policy linked as https://www.x/privacy finds the text of the page the crawl
    # recorded as https://x/privacy (the same page), and is listed once, not once per spelling.
    text_by_key = {normalize_url(u): t for u, t in crawled_page_text.items()}
    for link in all_links:
        key = normalize_url(link.href)
        if key in seen_urls:
            continue
        policy_type = _classify_link(link)
        if policy_type is None:
            continue
        if registered_domain(link.href) != site_registered:
            continue
        seen_urls.add(key)
        text = crawled_page_text.get(link.href) or text_by_key.get(key)
        records.append(PolicyRecord(
            local_id=f"policy-{counter}",
            url=link.href,
            policy_type=policy_type,  # type: ignore[arg-type]
            extracted_text_ref=((text[:POLICY_TEXT_LIMIT] + TRUNCATION_MARK) if len(text) > POLICY_TEXT_LIMIT else text) if text else None,
        ))
        counter += 1
    return records
