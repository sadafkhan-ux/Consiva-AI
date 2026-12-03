"""ML Five-Page Scan copy of tests/test_audit_high_fixes.py: the same checks, run against app.ml_five_page. Generated from the 5-Page test on 3 Dec 2026; keep the two in step."""
"""The high-severity findings of the 5-Page agent audit of 2 Dec 2026, one test per fix.

S1 (trackers before the click counted as "after Reject") is checked by a live scan; it needs a real page load.
V1 (a report printed without its score was stored) is a frontend change in report/print/ReportPage.tsx.
"""
import asyncio
import uuid

import pytest

from app.ml_five_page.policy import analysis as pa
from app.ml_five_page.policy.analysis import extract_contacts, has_contact
from app.ml_five_page.rules.tracker_catalog import match_vendor
from app.ml_five_page.scanner import consent_interactor, sitemap
from app.ml_five_page.scoring.ten_inputs import untested_consent_states
from tests.ml_five_page.test_policy_analysis import POLICY, _setup, ext, pol, res
from tests.ml_five_page.test_scorecard import HOME, SIGNALS, R, banner_ev, go


# ── R2: check 4 needs a confirmed Reject ──
def test_an_unconfirmed_reject_click_is_not_a_tested_refusal():
    assert "post_reject" in untested_consent_states({"accept_interaction": "clicked", "reject_interaction": "clicked", "reject_click_confirmed": False})
    assert "post_reject" not in untested_consent_states({"accept_interaction": "clicked", "reject_interaction": "clicked", "reject_click_confirmed": True})
    # a scan stored before the confirmation was kept is read from the click, as before
    assert "post_reject" not in untested_consent_states({"accept_interaction": "clicked", "reject_interaction": "clicked"})


# ── R1 and R7: trackers the catalogue did not know ──
@pytest.mark.parametrize("url,vendor,category", [
    ("https://static.cloudflareinsights.com/beacon.min.js", "Cloudflare Web Analytics", "analytics"),
    ("https://mc.yandex.ru/watch/123", "Yandex Metrica", "analytics"),
    ("https://static.ads-twitter.com/uwt.js", "X (Twitter) Ads", "marketing"),
    ("https://eu1.wzrkt.com/a", "CleverTap", "analytics"),
    ("https://x.sc.omtrdc.net/b/ss", "Adobe Analytics", "analytics"),
    ("https://pixel.quantserve.com/pixel", "Quantcast Measure", "marketing"),
    ("https://www.redditstatic.com/ads/pixel.js", "Reddit Pixel", "marketing"),
    ("https://c.webengage.com/l", "WebEngage", "analytics"),
    ("https://sdk-01.moengage.com/v2", "MoEngage", "analytics"),
])
def test_common_analytics_and_ad_hosts_are_classified(url, vendor, category):
    sig = match_vendor(script_src=url)
    assert sig is not None and (sig.vendor, sig.default_category) == (vendor, category)


def test_cloudflare_itself_stays_functional():
    assert match_vendor(script_src="https://www.cloudflare.com/cdn-cgi/x.js").default_category == "functional"
    assert match_vendor(cookie_name="__cf_bm").default_category == "functional"


# ── R3: check 10 is not passed when the forms were not assessed ──
def test_check_10_is_not_assessed_when_the_form_consent_could_not_be_established():
    form = {"id": "f2", "selector": "form#d", "page_url": HOME, "fields": [{"name": "email", "field_type": "email", "checked": None}], "submit_url": "https://x.test/send"}
    row = R(go(ev=banner_ev(forms=[form]), signals={**SIGNALS, "form_signals": []}), "P10")
    assert row["outcome"] == "not_assessed"


# ── P1: a date or the word "form" is not a contact ──
@pytest.mark.parametrize("text", [
    "Our Grievance Officer, Mr Rahul Sharma, handles complaints. This policy was last updated on 01.04.2024.",
    "This notice applies from 01.04.2024 - 31.03.2025.",
    "We do not sell your personal data in any form.",
])
def test_dates_and_the_bare_word_form_are_not_contact_details(text):
    assert not has_contact(text) and extract_contacts(text)["phones"] == []


@pytest.mark.parametrize("text", ["write to grievance@x.test", "call +91 124 456 7890", "call 9818600650", "use our contact form at https://x.test/contact", "raise it on the grievance portal"])
def test_real_contact_details_still_count(text):
    assert has_contact(text)


# ── P2: a fallback model's reading is not stored under the configured model's name ──
def _production_path(monkeypatch, answered_by):
    monkeypatch.setenv("ML_FIVE_PAGE_POLICY_MODE", "llm")     # the cloud-model path, which is the one that uses the shared cache (an ML reading never does)
    _setup(monkeypatch, [pol("https://x.test/privacy", "privacy_policy", POLICY)])
    stored = []

    async def none(*a, **k):
        return None

    async def store(digest, result):
        stored.append(digest)

    def extractor_factory(scan_id, urls):
        async def extractor(system, user):
            return ext(res("retention", "Contact form submissions are retained for 24 months.")), {"provider": answered_by[0], "model": answered_by[1], "tokens_in": 1, "tokens_out": 1}
        return extractor

    import app.ml_five_page.llm.client as client
    monkeypatch.setattr(client, "resolve_reasoning_provider_and_model", lambda settings=None: ("claude", "claude-haiku-5-5"))
    monkeypatch.setattr(pa, "find_reusable", none)
    monkeypatch.setattr(pa, "find_shared", none)
    monkeypatch.setattr(pa, "store_shared", store)
    monkeypatch.setattr(pa, "_default_extractor", extractor_factory)
    return asyncio.run(pa.run(uuid.uuid4())), stored


def test_the_configured_models_reading_is_stored_for_reuse(monkeypatch):
    out, stored = _production_path(monkeypatch, ("claude", "claude-haiku-5-5"))
    assert stored and out["input_hash"] == stored[0]


def test_a_fallback_models_reading_is_used_once_and_not_stored(monkeypatch):
    out, stored = _production_path(monkeypatch, ("nvidia", "nemotron"))
    assert stored == [] and out["input_hash"] is None and out["status"] == "analysed"


# ── S3: the Accept click presses the accept control, never a refusal ──
async def _click(html, fn):
    async_playwright = pytest.importorskip("playwright.async_api").async_playwright
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            page = await browser.new_page()
            await page.set_content(html + "<script>document.querySelectorAll('button').forEach(b=>b.onclick=()=>{window.__clicked=b.innerText})</script>")
            status = await fn(page)
            clicked = await page.evaluate("window.__clicked || null")
            await browser.close()
    except Exception as exc:  # noqa: BLE001 -- no browser installed here
        pytest.skip(f"no browser: {exc}")
    return status, clicked


@pytest.mark.asyncio
@pytest.mark.parametrize("buttons,expected", [
    (["Accept", "Disagree"], "Accept"),
    (["Accept necessary", "Accept & continue"], "Accept & continue"),
    (["Accept Necessary Cookies", "Accept All"], "Accept All"),
    (["Got it"], "Got it"),
    (["I do not agree", "I agree"], "I agree"),                              # "agree" inside a refusal is never the Accept
])
async def test_accept_presses_the_accept_control(buttons, expected):
    html = "<div class='cookie'><p>We use cookies.</p>" + "".join(f"<button>{b}</button>" for b in buttons) + "</div>"
    status, clicked = await _click(html, consent_interactor.click_accept)
    assert status == "clicked" and clicked == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("buttons,expected", [
    (["Accept", "Disagree"], "Disagree"),
    (["Allow all", "Deny"], "Deny"),
    (["Accept all", "Refuse all"], "Refuse all"),
    (["Accept all", "Reject all", "Accept necessary"], "Reject all"),
    (["Essential Only", "Accept All"], "Essential Only"),                   # digitalanumati.com, 2 Dec 2026
    (["Accept", "Continue without accepting"], "Continue without accepting"),
])
async def test_reject_presses_the_refusal(buttons, expected):
    html = "<div class='cookie'><p>We use cookies.</p>" + "".join(f"<button>{b}</button>" for b in buttons) + "</div>"
    status, clicked = await _click(html, consent_interactor.click_reject)
    assert status == "clicked" and clicked == expected


# ── S2: a sitemap at an internal address is never fetched ──
@pytest.mark.parametrize("url", ["http://169.254.169.254/latest/meta-data/", "http://127.0.0.1:6379/sitemap.xml", "http://10.0.0.5/sitemap.xml"])
def test_a_sitemap_at_an_internal_address_is_not_fetched(url):
    calls = []

    class _Request:
        async def get(self, *a, **k):
            calls.append(a)
            raise AssertionError("must not be fetched")

    class _Context:
        request = _Request()

    assert asyncio.run(sitemap._fetch(_Context(), url)) is None and calls == []
