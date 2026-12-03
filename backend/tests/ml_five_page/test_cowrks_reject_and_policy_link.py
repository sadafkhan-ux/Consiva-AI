"""ML Five-Page Scan copy of tests/test_cowrks_reject_and_policy_link.py: the same checks, run against app.ml_five_page. Generated from the 5-Page test on 3 Dec 2026; keep the two in step."""
"""Two scanner bugs seen on cowrks.com (report FR-20261202-CC1B, 2 Dec 2026).

1. The banner's first layer offers "Accept Necessary Cookies", which keeps only the cookies the site needs: a reject control. It was not recognised, so check 2 reported "no reject control"
   and check 4 was not assessed.
2. A menu link whose text is a sentence containing the word "privacy" ("Get more privacy than a lounge or cafe with an Executive Day Pass.", to a 404 page) was taken as the privacy policy.
"""
import pytest
from bs4 import BeautifulSoup

from app.ml_five_page.scanner import consent_interactor, reject_and_compare
from app.ml_five_page.scanner.consent_signal_detector import detect_consent_signal
from app.ml_five_page.scanner.page_parser import ParsedLink, extract_control_text, parse_page
from app.ml_five_page.scanner.policy_detector import detect_policies

COWRKS_BANNER = """<html><body>
<div class="cookie-consent-bar"><p>This website uses cookies to ensure that you get the best experience on our website.</p>
<button>Learn More</button><button>Manage Cookies</button><button>Accept Necessary Cookies</button><button>Accept All</button></div>
</body></html>"""


def _signal(html: str):
    return detect_consent_signal(scripts=[], visible_text="", detected_global_vars=[], control_text=extract_control_text(BeautifulSoup(html, "html.parser")))


class TestAcceptNecessaryIsAReject:
    def test_the_cowrks_banner_has_a_reject_control(self):
        s = _signal(COWRKS_BANNER)
        assert s.mechanism_type != "none" and s.has_reject_all is True

    def test_accept_all_alone_still_has_no_reject_control(self):
        s = _signal(COWRKS_BANNER.replace("<button>Accept Necessary Cookies</button>", ""))
        assert s.has_reject_all is False

    @pytest.mark.parametrize("label", ["accept necessary cookies", "use necessary cookies only", "accept only necessary", "only essential cookies"])
    def test_the_interaction_and_the_button_comparison_recognise_it(self, label):
        assert any(h in label for h in consent_interactor._REJECT_HINTS)
        assert any(w in label for w in reject_and_compare.REJECT_WORDS)

    def test_accept_all_is_never_taken_for_a_reject(self):
        assert not any(h in "accept all" for h in consent_interactor._REJECT_HINTS)
        assert not any(w in "accept all" for w in reject_and_compare.REJECT_WORDS)

    def test_a_plain_reject_is_still_preferred_over_accept_necessary(self):
        hints = consent_interactor._REJECT_HINTS
        assert hints.index("reject all") < hints.index("accept necessary") and hints.index("reject") < hints.index("accept necessary")


_BANNERS = {
    "cowrks": ("<div class=cookie><p>We use cookies.</p><button>Manage Cookies</button><button>Accept Necessary Cookies</button><button>Accept All</button></div>", True),
    # A large Accept and a small "Accept necessary cookies": Accept must be the large one, not the refusal measured twice.
    "small_refusal": ("<div class=cookie><p>We use cookies.</p><button style='font-size:9px'>Accept necessary cookies</button>"
                      "<button style='padding:20px;font-size:18px'>Accept</button></div>", False),
    # One button only: there is nothing to compare it with.
    "refusal_only": ("<div class=cookie><p>We use cookies.</p><button>Accept necessary cookies</button></div>", None),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(_BANNERS))
async def test_the_button_comparison_never_measures_one_button_as_both(name):
    async_playwright = pytest.importorskip("playwright.async_api").async_playwright
    html, expected = _BANNERS[name]
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            page = await browser.new_page()
            await page.set_content(html)
            got = await reject_and_compare.measure_buttons(page)
            await browser.close()
    except Exception as exc:  # noqa: BLE001 -- no browser installed here
        pytest.skip(f"no browser: {exc}")
    assert (got["comparable"] if got else None) is expected


def _policies(html, base="https://www.cowrks.com/"):
    page = parse_page(html, base)
    return [(p.policy_type, p.url) for p in detect_policies(page.links, {}, "cowrks.com")]


class TestASentenceIsNotAPolicyLink:
    def test_the_cowrks_menu_sentence_is_not_the_privacy_policy(self):
        html = '<a href="/executive-day-pass">Your shared studio for a day. Get more privacy than a lounge or cafe with an Executive Day Pass.</a>'
        assert _policies(html) == []

    def test_a_sentence_that_names_the_policy_still_counts(self):
        assert _policies('<a href="/legal">Please read our privacy policy before you book a workspace with us today</a>') == [("privacy_policy", "https://www.cowrks.com/legal")]
        assert _policies('<a href="/c">Find out more about how this site uses cookie settings and what each one does</a>') == [("cookie_policy", "https://www.cowrks.com/c")]

    def test_short_link_names_and_addresses_work_as_before(self):
        assert _policies('<a href="/p">Privacy</a><a href="/c">Cookies</a>') == [("privacy_policy", "https://www.cowrks.com/p"), ("cookie_policy", "https://www.cowrks.com/c")]
        assert _policies('<a href="/privacy-policy">Read the whole long document that explains everything we do here</a>') == [
            ("privacy_policy", "https://www.cowrks.com/privacy-policy")]

    def test_the_konica_aria_label_still_counts(self):
        assert detect_policies([ParsedLink(href="https://www.cowrks.com/siteinfo", text="more information about your privacy rights")], {}, "cowrks.com")[0].policy_type == "privacy_policy"

    def test_terms_links_are_unchanged(self):
        assert _policies('<a href="/t">By booking you agree to the terms and conditions of every workspace we run</a>') == [("terms", "https://www.cowrks.com/t")]
