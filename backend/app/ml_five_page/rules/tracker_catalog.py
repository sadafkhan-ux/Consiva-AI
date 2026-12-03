"""Known vendor signatures for scripts, cookies, and consent-management platforms.

Illustrative starter set, not exhaustive — extend the lists below as new vendors are
observed. Matching is substring-based on purpose, so entries should be specific enough
to avoid false positives (e.g. "google-analytics.com", not "google").

`default_category` is a *starting point* for rules/consent_rules.py's classification —
it is descriptive pattern-matching (which vendor is this?), not the legal judgment
(is this appropriately consented?) that consent_rules.py and the LLM layer produce.
"""

from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

Category = Literal["analytics", "marketing", "functional", "other"]


@dataclass(frozen=True)
class VendorSignature:
    vendor: str
    default_category: Category
    domain_substrings: tuple[str, ...] = ()
    cookie_name_prefixes: tuple[str, ...] = ()
    # Whole cookie names (matched exactly, ignoring case). Used where the real cookie is a fixed name: as a prefix a short name such as `IDE` also
    # captured `IDENTITY` and `IDEA`.
    cookie_names: tuple[str, ...] = ()


TRACKER_CATALOG: tuple[VendorSignature, ...] = (
    VendorSignature(
        vendor="Google Analytics",
        default_category="analytics",
        domain_substrings=("google-analytics.com", "analytics.google.com"),
        cookie_name_prefixes=("_ga", "_gid", "_gat"),
    ),
    VendorSignature(
        vendor="Google Tag Manager",
        default_category="analytics",
        domain_substrings=("googletagmanager.com",),
    ),
    VendorSignature(
        vendor="Google Ads",
        default_category="marketing",
        # /ads/ga-audiences (real live remarketing-audience beacon, e.g.
        # google.co.in/ads/ga-audiences?...) is a distinct real-world signature from the
        # googleadservices.com/googlesyndication.com scripts below -- caught unclassified
        # on a live scan, added on that direct evidence, not guessed.
        domain_substrings=(
            "googleadservices.com", "googlesyndication.com", "doubleclick.net", "/ads/ga-audiences",
            # Seen on 150 stored scans as www.google.com / www.google.co.in requests filed "unclassified": Google Ads conversion measurement, remarketing and user-list beacons.
            "/ccm/collect", "/rmkt/collect", "/pagead/", "/ads/measurement", "/measurement/conversion", "adtrafficquality.google",
        ),
        cookie_name_prefixes=("_gcl",),
        cookie_names=("IDE", "test_cookie"),
    ),
    # ── Product analytics the Google-family entries above do not cover ──────────
    #
    # PostHog and Razorpay were caught UNCLASSIFIED on a live scan of prepmyevent.com
    # (the `ph_phc_*` and `rzp_unified_session_id` cookies, both set pre-consent), which
    # matters more than it looks: R-001 -- "analytics/marketing fired before consent",
    # the flagship rule -- only considers cookies and scripts whose category is
    # analytics or marketing. An uncategorised analytics cookie is therefore INVISIBLE
    # to it, and the scan reports nothing rather than reporting a violation.
    #
    # The Open Cookie Database (data/open-cookie-database.csv, 2,266 entries, Layer 1)
    # has no entry for either vendor, so loading it does not close the gap.
    #
    # The rest of this block are the mainstream analytics/ad products in the same
    # position -- absent from the cookie database, unmistakable domains, and each would
    # slip past R-001 in exactly the same way.
    VendorSignature(
        vendor="PostHog",
        default_category="analytics",
        domain_substrings=("posthog.com",),
        # `ph_phc_<project key>` -- observed directly on a live scan.
        cookie_name_prefixes=("ph_phc_",),
    ),
    VendorSignature(
        vendor="Razorpay",
        # A payment processor, not a tracker: categorised functional so it is described
        # accurately rather than left blank, without R-001 treating checkout as a
        # consent violation.
        default_category="functional",
        domain_substrings=("razorpay.com",),
        cookie_name_prefixes=("rzp_",),
    ),
    VendorSignature(
        vendor="Mixpanel",
        default_category="analytics",
        domain_substrings=("mixpanel.com", "mxpnl.com"),
        cookie_name_prefixes=("mp_",),
    ),
    VendorSignature(
        vendor="Amplitude",
        default_category="analytics",
        domain_substrings=("amplitude.com",),
        cookie_name_prefixes=("amp_",),
    ),
    VendorSignature(
        vendor="Segment",
        default_category="analytics",
        domain_substrings=("segment.com", "segment.io"),
        cookie_name_prefixes=("ajs_",),
    ),
    VendorSignature(
        vendor="Matomo",
        default_category="analytics",
        domain_substrings=("matomo.cloud", "matomo.org"),
        cookie_name_prefixes=("_pk_",),
    ),
    VendorSignature(
        vendor="Plausible Analytics",
        default_category="analytics",
        domain_substrings=("plausible.io",),
    ),
    VendorSignature(
        vendor="Heap Analytics",
        default_category="analytics",
        domain_substrings=("heap.io", "heapanalytics.com"),
        cookie_name_prefixes=("_hp2_",),
    ),
    VendorSignature(
        vendor="FullStory",
        default_category="analytics",
        domain_substrings=("fullstory.com",),
        cookie_names=("fs_uid",),
    ),
    VendorSignature(
        vendor="TikTok Pixel",
        default_category="marketing",
        domain_substrings=("analytics.tiktok.com",),
        cookie_name_prefixes=("_ttp", "_tt_enable_cookie"),
    ),
    VendorSignature(
        vendor="Pinterest Tag",
        default_category="marketing",
        domain_substrings=("ct.pinterest.com", "s.pinimg.com"),
        cookie_name_prefixes=("_pinterest_",),
    ),
    VendorSignature(
        vendor="Snap Pixel",
        default_category="marketing",
        domain_substrings=("tr.snapchat.com", "sc-static.net"),
        cookie_name_prefixes=("_scid",),
    ),
    VendorSignature(
        # Real, live third-party web analytics vendor (getclicky.com / in.getclicky.com
        # / static.getclicky.com) -- found unclassified on a live scan, not a guess.
        vendor="Clicky Analytics",
        default_category="analytics",
        domain_substrings=("getclicky.com",),
    ),
    VendorSignature(
        vendor="Meta Pixel",
        default_category="marketing",
        domain_substrings=("connect.facebook.net", "facebook.com/tr"),
        cookie_name_prefixes=("_fbp", "_fbc"),
    ),
    VendorSignature(
        vendor="LinkedIn Insight Tag",
        default_category="marketing",
        domain_substrings=("snap.licdn.com", "px.ads.linkedin.com"),
        cookie_names=("li_sugr", "li_fat_id", "li_gc", "li_mc", "li_oatml", "lidc", "bcookie", "bscookie"),
    ),
    VendorSignature(
        vendor="Hotjar",
        default_category="analytics",
        domain_substrings=("hotjar.com",),
        cookie_name_prefixes=("_hj",),
    ),
    VendorSignature(
        vendor="Microsoft Clarity",
        default_category="analytics",
        domain_substrings=("clarity.ms",),
        cookie_name_prefixes=("_clck", "_clsk"),
    ),
    VendorSignature(
        vendor="HubSpot",
        default_category="marketing",
        domain_substrings=("js.hs-scripts.com", "js.hsforms.net", "hubspot.com"),
        cookie_name_prefixes=("__hstc", "__hssc"),
        cookie_names=("hubspotutk",),
    ),
    VendorSignature(
        vendor="Intercom",
        default_category="functional",
        domain_substrings=("widget.intercom.io", "intercomcdn.com"),
        cookie_name_prefixes=("intercom-",),
    ),
    VendorSignature(
        vendor="Stripe",
        default_category="functional",
        domain_substrings=("js.stripe.com", "m.stripe.network", "m.stripe.com"),
        cookie_name_prefixes=("__stripe",),
    ),
    VendorSignature(
        vendor="YouTube Embed",
        default_category="functional",
        domain_substrings=("youtube.com/embed", "ytimg.com"),
        cookie_names=("YSC", "VISITOR_INFO1_LIVE"),
    ),
    # Cloudflare Web Analytics: the beacon (static.cloudflareinsights.com/beacon.min.js) measures visits, so it is analytics. It sat inside the functional Cloudflare entry below,
    # so a site whose only pre-consent tracker was this beacon passed check 3 (audit, 2 Dec 2026). Listed first: the catalogue is matched in order.
    VendorSignature(vendor="Cloudflare Web Analytics", default_category="analytics", domain_substrings=("cloudflareinsights.com",)),
    VendorSignature(
        vendor="Cloudflare",
        default_category="functional",
        domain_substrings=("cloudflare.com",),
        cookie_name_prefixes=("__cf",),
        # Cloudflare's rate-limiting cookie has a single underscore, so the `__cf` prefix never reached it.
        cookie_names=("_cfuvid",),
    ),
    # The four below were all caught UNCLASSIFIED on one live scan of a real site, and
    # are added on that direct evidence rather than guessed.
    VendorSignature(
        # Microsoft's advertising conversion/remarketing tag -- NOT the same product as
        # Microsoft Clarity (clarity.ms) above, which is why the catalog already having
        # "Microsoft" in it did not cover this. Seen live as
        # bat.bing.com/p/action/<id>.js, filed "unclassified / low" while firing before
        # any consent interaction; as a marketing tracker it belongs in the
        # pre-consent-marketing count, so missing it under-reported real risk.
        vendor="Bing UET",
        default_category="marketing",
        domain_substrings=("bat.bing.com",),
        cookie_name_prefixes=("_uetsid", "_uetvid"),
    ),
    # ── Advertising networks and exchanges ───────────────────────────────────────────────────
    #
    # A report on the news sites bbc.com, cnn.com and hindustantimes.com left 74-81% of third-party requests
    # "unclassified". The largest unclassified hosts were these ad networks and exchanges, which is not a neutral
    # gap: R-001 only counts analytics and marketing, so an advertising request filed as "unclassified" was invisible
    # to the flagship rule and sat in R-008 as an unexplained, low-confidence line. Each entry below is a company whose
    # business is advertising or audience data, seen in those scans or the standard exchanges beside them. Like every
    # entry here this says WHAT the host is, not whether the request was consented to.
    VendorSignature(vendor="Taboola", default_category="marketing", domain_substrings=("taboola.com", "taboolasyndication.com")),
    VendorSignature(vendor="Dianomi", default_category="marketing", domain_substrings=("dianomi.com",)),
    VendorSignature(vendor="Magnite (Rubicon Project)", default_category="marketing", domain_substrings=("rubiconproject.com", "magnite.com")),
    VendorSignature(vendor="AdRoll (NextRoll)", default_category="marketing", domain_substrings=("adroll.com", "nextroll.com")),
    VendorSignature(vendor="Seedtag", default_category="marketing", domain_substrings=("seedtag.com",)),
    VendorSignature(vendor="Permutive", default_category="marketing", domain_substrings=("permutive.app", "permutive.com")),
    VendorSignature(vendor="Criteo", default_category="marketing", domain_substrings=("criteo.com", "criteo.net")),
    VendorSignature(vendor="Outbrain", default_category="marketing", domain_substrings=("outbrain.com",)),
    VendorSignature(vendor="Klaviyo", default_category="marketing", domain_substrings=("klaviyo.com",)),
    VendorSignature(vendor="Amazon Advertising", default_category="marketing", domain_substrings=("amazon-adsystem.com",)),
    VendorSignature(vendor="OpenX", default_category="marketing", domain_substrings=("openx.net",)),
    VendorSignature(vendor="PubMatic", default_category="marketing", domain_substrings=("pubmatic.com",)),
    VendorSignature(vendor="Index Exchange", default_category="marketing", domain_substrings=("casalemedia.com", "indexww.com")),
    VendorSignature(vendor="The Trade Desk", default_category="marketing", domain_substrings=("adsrvr.org",)),
    VendorSignature(vendor="Xandr (Microsoft Advertising)", default_category="marketing", domain_substrings=("adnxs.com",)),
    VendorSignature(vendor="Teads", default_category="marketing", domain_substrings=("teads.tv",)),
    VendorSignature(vendor="Smart AdServer", default_category="marketing", domain_substrings=("smartadserver.com",)),
    # Common analytics and advertising hosts that came back unclassified, so checks 3 and 4 (which count only analytics and marketing) could not see them (audit, 2 Dec 2026).
    # Each is the vendor's own collection or tag host.
    VendorSignature(vendor="Yandex Metrica", default_category="analytics", domain_substrings=("mc.yandex.ru", "mc.yandex.com")),
    VendorSignature(vendor="X (Twitter) Ads", default_category="marketing", domain_substrings=("ads-twitter.com", "analytics.twitter.com")),
    VendorSignature(vendor="CleverTap", default_category="analytics", domain_substrings=("wzrkt.com", "clevertap-prod.com")),
    VendorSignature(vendor="Adobe Analytics", default_category="analytics", domain_substrings=("omtrdc.net", "2o7.net")),
    VendorSignature(vendor="Quantcast Measure", default_category="marketing", domain_substrings=("quantserve.com", "quantcount.com")),
    VendorSignature(vendor="Reddit Pixel", default_category="marketing", domain_substrings=("alb.reddit.com", "pixel-config.reddit.com", "redditstatic.com/ads")),
    VendorSignature(vendor="WebEngage", default_category="analytics", domain_substrings=("webengage.com", "webengage.co")),
    VendorSignature(vendor="MoEngage", default_category="analytics", domain_substrings=("moengage.com",)),
    VendorSignature(
        # Follows the YouTube Embed precedent above: an embedded third-party video
        # player, categorised functional for WHAT IT IS, leaving whether it is
        # appropriately consented to consent_rules.py and the LLM layer.
        vendor="Vimeo Embed",
        default_category="functional",
        domain_substrings=("player.vimeo.com", "vimeo.com"),
        cookie_names=("vuid",),
    ),
    # Asset CDNs. These matter for STABILITY, not just coverage: without a vendor match
    # they fall through to _is_likely_static_asset(), which requires the URL to carry no
    # query string -- so on one scan ik.imagekit.io images landed in two categories at
    # once ("Static CDN Asset / functional" for the plain URLs, "unclassified" for the
    # ones carrying ImageKit's ?tr= transformation params). Same host, same purpose,
    # different answer. Matching by domain first makes the result depend on the vendor
    # rather than on whether a URL happened to have a query string, and leaves that
    # heuristic intact for genuinely unknown hosts.
    VendorSignature(
        vendor="ImageKit CDN",
        default_category="functional",
        domain_substrings=("imagekit.io",),
    ),
    VendorSignature(
        vendor="Envato CDN",
        default_category="functional",
        domain_substrings=("envato-static.com", "envatousercontent.com"),
    ),
    VendorSignature(
        # A live scan found api.consiva.ai/api/v1/banner/{id}, /api/v1/consent/record,
        # and /sdk.js on the scanned site -- this is a first-party consent-management
        # SDK (banner rendering + consent recording), not a tracker in the adversarial
        # sense: its entire purpose is the consent mechanism itself. "functional" is the
        # right category (it's infrastructure, not analytics/marketing/ad targeting).
        # Flagging it distinctly matters: without this signature it silently fell into
        # the same "unclassified, needs review" bucket as a genuine unknown tracker.
        vendor="Consiva Consent SDK",
        default_category="functional",
        domain_substrings=("consiva.ai",),
    ),
    VendorSignature(
        # "functional" (rendering asset), not "analytics"/"marketing" -- Google Fonts
        # doesn't set cookies or track user behavior for ads/analytics purposes when
        # loaded from Google's CDN in the normal way. Still a real, documented privacy
        # consideration (the request transmits the visitor's IP/UA to Google) which is
        # exactly why it's worth classifying rather than leaving unclassified -- a real
        # live scan found 100% of a test site's detected trackers were Google Fonts CSS/
        # font-file requests with no catalog match, all landing in "unclassified".
        vendor="Google Fonts",
        default_category="functional",
        domain_substrings=("fonts.googleapis.com", "fonts.gstatic.com"),
    ),
    # ── Public asset CDNs, maps and bot checks ───────────────────────────────────────────────
    #
    # Seen UNCLASSIFIED on the live scans of poolscapes.in (one script from cdn.jsdelivr.net) and groupsnp.com (27 requests: Google Maps and
    # reCAPTCHA). That is not a neutral gap: while any request is unclassified, "is a consent banner needed here?" cannot be answered, so the four
    # consent checks (banner shown, accept and reject, accept triggers and reject blocks, withdrawal) are left Not Assessed. Each entry says WHAT the host
    # is (a place to download a library, a map, a spam check), never whether the request was consented to. Analytics and advertising stay in their own
    # entries above, so a site that loads those without a banner is still found.
    VendorSignature(
        vendor="Public script and style CDN",
        default_category="functional",
        domain_substrings=(
            "cdn.jsdelivr.net", "cdnjs.cloudflare.com", "unpkg.com", "code.jquery.com", "ajax.googleapis.com", "cdn.tailwindcss.com",
            "maxcdn.bootstrapcdn.com", "stackpath.bootstrapcdn.com", "cdn.bootcdn.net", "use.fontawesome.com", "kit.fontawesome.com", "use.typekit.net",
        ),
    ),
    VendorSignature(
        vendor="Google Maps",
        default_category="functional",
        domain_substrings=("maps.googleapis.com", "maps.gstatic.com", "google.com/maps", "maps.google.com"),
    ),
    VendorSignature(
        # A bot check on a form. It sets a cookie of its own and sends the visitor's browser details to the provider, which is worth stating in a
        # notice, but it is not analytics or advertising.
        vendor="reCAPTCHA / hCaptcha",
        default_category="functional",
        domain_substrings=("google.com/recaptcha", "gstatic.com/recaptcha", "recaptcha.net", "hcaptcha.com"),
    ),
    # ── Advertising, audience-data and measurement vendors seen unclassified on many stored scans ──────────────────────────────────────────────
    # Each is a company whose business is the thing named; the entry says WHAT the host is, not whether the request was consented to.
    VendorSignature(vendor="Bing Ads", default_category="marketing", domain_substrings=("c.bing.com",)),
    VendorSignature(vendor="Adobe Audience Manager", default_category="marketing", domain_substrings=("demdex.net",)),
    VendorSignature(vendor="Eyeota", default_category="marketing", domain_substrings=("eyeota.net",)),
    VendorSignature(vendor="ID5", default_category="marketing", domain_substrings=("id5-sync.com",)),
    VendorSignature(vendor="Tapad", default_category="marketing", domain_substrings=("tapad.com",)),
    VendorSignature(vendor="Cxense", default_category="marketing", domain_substrings=("cxense.com",)),
    VendorSignature(vendor="DoubleVerify", default_category="marketing", domain_substrings=("doubleverify.com",)),
    VendorSignature(vendor="Ozone Project (header bidding)", default_category="marketing", domain_substrings=("the-ozone-project.com",)),
    VendorSignature(vendor="Adobe Launch", default_category="analytics", domain_substrings=("adobedtm.com",)),
    VendorSignature(vendor="Comscore (Scorecard Research)", default_category="analytics", domain_substrings=("scorecardresearch.com",)),
    VendorSignature(vendor="Chartbeat", default_category="analytics", domain_substrings=("chartbeat.com", "chartbeat.net")),
    VendorSignature(vendor="Optimizely", default_category="analytics", domain_substrings=("optimizely.com",)),
    VendorSignature(vendor="DotMetrics", default_category="analytics", domain_substrings=("dotmetrics.net",)),
    VendorSignature(vendor="Calendly Embed", default_category="functional", domain_substrings=("calendly.com",)),
    VendorSignature(vendor="Sourcepoint (consent management)", default_category="functional", domain_substrings=("privacy-mgmt.com",)),

)


@dataclass(frozen=True)
class CmpSignature:
    cmp_vendor: str
    domain_substrings: tuple[str, ...] = ()
    global_js_vars: tuple[str, ...] = ()
    # CSS selectors for the banner's own Accept/Reject controls — used by
    # scanner/consent_interactor.py for the three-pass consent-state scan. None where
    # not (yet) catalogued; the generic text-match fallback handles those.
    accept_selector: str | None = None
    reject_selector: str | None = None
    # A control the CMP asks a visitor to answer BEFORE it shows the consent choice (an age gate: "Yes,
    # I am 18+"). Without answering it the banner never appears, so Accept/Reject read as "not automatable"
    # when they were simply not shown yet. scan_interactor answers it as an adult visitor would and records
    # that it did, so a reviewer can see the state under which the consent test ran.
    gate_selector: str | None = None
    gate_kind: str = "age_gate"


CMP_CATALOG: tuple[CmpSignature, ...] = (
    CmpSignature(
        cmp_vendor="OneTrust", domain_substrings=("cdn.cookielaw.org", "onetrust.com"),
        global_js_vars=("OneTrust", "OptanonWrapper"),
        accept_selector="#onetrust-accept-btn-handler",
        reject_selector="#onetrust-reject-all-handler",
    ),
    CmpSignature(
        cmp_vendor="Cookiebot", domain_substrings=("consent.cookiebot.com",), global_js_vars=("Cookiebot",),
        accept_selector="#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll, #CybotCookiebotDialogBodyButtonAccept",
        reject_selector="#CybotCookiebotDialogBodyLevelButtonLevelOptinDeclineAll, #CybotCookiebotDialogBodyButtonDecline",
    ),
    CmpSignature(cmp_vendor="Termly", domain_substrings=("app.termly.io",), global_js_vars=("Termly",)),
    CmpSignature(cmp_vendor="Osano", domain_substrings=("cmp.osano.com",), global_js_vars=("Osano",)),
    CmpSignature(cmp_vendor="Usercentrics", domain_substrings=("app.usercentrics.eu",), global_js_vars=("UC_UI",)),
    CmpSignature(
        # Didomi's documented default widget element ids (developers.didomi.io) --
        # stable across sites using the default (non-custom-styled) widget.
        cmp_vendor="Didomi", domain_substrings=("sdk.privacy-center.org", "didomi.io"), global_js_vars=("Didomi",),
        accept_selector="#didomi-notice-agree-button", reject_selector="#didomi-notice-disagree-button",
    ),
    CmpSignature(
        # CookieYes's documented default banner classes -- stable across the free/pro
        # WordPress-plugin default widget.
        cmp_vendor="CookieYes", domain_substrings=("cdn-cookieyes.com", "cookieyes.com"), global_js_vars=("CookieYes",),
        accept_selector=".cky-btn-accept", reject_selector=".cky-btn-reject",
    ),
    CmpSignature(
        # Complianz (WordPress plugin) documented default banner classes.
        cmp_vendor="Complianz", domain_substrings=("complianz.io",), global_js_vars=("complianz", "cmplz_settings"),
        accept_selector=".cmplz-accept", reject_selector=".cmplz-deny",
    ),
    CmpSignature(
        # Iubenda's documented default consent-solution button classes.
        cmp_vendor="Iubenda", domain_substrings=("iubenda.com", "cdn.iubenda.com"), global_js_vars=("_iub",),
        accept_selector=".iubenda-cs-accept-btn", reject_selector=".iubenda-cs-reject-btn",
    ),
    CmpSignature(
        # Cookie-Script.com's documented default banner element ids.
        cmp_vendor="Cookie-Script", domain_substrings=("cookie-script.com",), global_js_vars=("CookieScript",),
        accept_selector="#cookiescript_accept", reject_selector="#cookiescript_reject",
    ),
    CmpSignature(
        # IAB TCF v2 (Transparency & Consent Framework) generic signature -- covers
        # Quantcast Choice and the many other TCF-compliant vendors that share the
        # __tcfapi global and consensu.org iframe hosting, but whose banner markup
        # varies enough by implementation that a specific accept/reject selector isn't
        # safe to assume here -- left to the generic text-match fallback (now
        # iframe-aware, see consent_interactor.py), which still benefits from the
        # cmp_vendor label this signature provides once __tcfapi is detected.
        cmp_vendor="IAB TCF v2 (generic)", domain_substrings=("consensu.org", "quantcast.mgr.consensu.org"),
        global_js_vars=("__tcfapi",),
    ),
    CmpSignature(
        # TrustArc's older/common banner button id -- TrustArc has run several banner
        # versions over the years, so this specific selector may miss newer ones; the
        # domain/global-var match still labels the vendor correctly either way, and
        # the generic text fallback covers what the selector doesn't.
        cmp_vendor="TrustArc", domain_substrings=("consent.trustarc.com", "trustarc.com"), global_js_vars=("truste",),
        accept_selector="#truste-consent-button",
    ),
    CmpSignature(
        # Transcend Consent Management -- added from a real, live scan (scanner-
        # hardening: real cookie consent banner test, klaviyo.com) that surfaced it:
        # its banner renders inside an open shadow root (#transcend-shadow-root), which
        # is why it was previously missed entirely (BeautifulSoup's static-HTML parse
        # of page.content() cannot see into a shadow root; see the shadow-DOM-aware
        # text collection this same fix adds in crawler.py). Script src and global var
        # confirmed live; reject_selector is deliberately None -- klaviyo.com's
        # Transcend config genuinely has no one-click "reject all" (only "Accept All"
        # and a "More Choices" preferences modal), confirmed by enumerating every
        # element id inside the shadow root, not assumed.
        cmp_vendor="Transcend", domain_substrings=("transcend-cdn.com",), global_js_vars=("transcend",),
        accept_selector="#AcceptAllAndClose",
    ),
    CmpSignature(
        # Consiva's own consent-management SDK (see the "Consiva Consent SDK"
        # TRACKER_CATALOG entry above for the live evidence: api.consiva.ai/sdk.js,
        # /api/v1/banner/{id}, /api/v1/consent/record). Without this CMP signature,
        # match_cmp() never sees it -- only match_vendor() does -- so a site running it
        # fell through to the generic control_text_keywords path (mechanism_type=
        # "banner", cmp_vendor unset, 0.5 confidence) even though the specific vendor
        # was identifiable from the script src the whole time. Accept/reject selectors
        # are left None (not yet catalogued); the generic text-match fallback still
        # fills those in once the vendor is identified here.
        cmp_vendor="Consiva Consent SDK", domain_substrings=("consiva.ai",),
        # Read from the live SDK on gignaati.com, not guessed: the banner is a modal dialog inside an
        # open shadow root (#cmp-host), so Playwright's CSS selectors reach it. A site with the age gate
        # enabled shows #cmp-age-yes / #cmp-age-no first; the choice buttons appear after "Yes".
        accept_selector="#cmp-accept-all", reject_selector="#cmp-reject-all",
        gate_selector="#cmp-age-yes",
    ),
)


def _host_is(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def _locations(domain: str | None, script_src: str | None) -> list[tuple[str, str]]:
    """(host, path) of everything the match may look at: the cookie's domain and the request address, lower-cased. The query string and fragment are
    never part of a match: `?ref=vimeo.com` is not a request to Vimeo."""
    found: list[tuple[str, str]] = []
    if domain:
        found.append((domain.strip().lstrip(".").lower(), ""))
    if script_src:
        parts = urlsplit(script_src.strip())
        if parts.hostname:
            found.append((parts.hostname.lower(), parts.path.lower()))
    return found


def _location_matches(signature: str, host: str, path: str) -> bool:
    """`signature` is a host ("hotjar.com": that host or any subdomain), a host and a path ("facebook.com/tr"), or a bare path ("/ads/ga-audiences"). A host is
    matched on its whole labels, so "heap.io" does not match "cheap.io" and "clarity.ms" does not match "clarity.msu.edu"."""
    if signature.startswith("/"):
        return signature in path
    if "/" in signature:
        sig_host, _, rest = signature.partition("/")
        wanted = "/" + rest
        return _host_is(host, sig_host) and (path == wanted or path.startswith(wanted + "/"))
    return _host_is(host, signature)


def match_vendor(*, domain: str | None = None, script_src: str | None = None,
                  cookie_name: str | None = None) -> VendorSignature | None:
    """The first signature, in catalogue order, whose host or path matches the cookie's domain or the request address, or whose cookie name or prefix matches
    the cookie's name (ignoring case)."""
    places = _locations(domain, script_src)
    name = (cookie_name or "").lower()
    for sig in TRACKER_CATALOG:
        if any(_location_matches(sub, host, path) for sub in sig.domain_substrings for host, path in places):
            return sig
        if name and (name in {n.lower() for n in sig.cookie_names} or any(name.startswith(p.lower()) for p in sig.cookie_name_prefixes)):
            return sig
    return None


def match_cmp(*, script_src: str | None = None, global_js_vars: tuple[str, ...] = ()) -> CmpSignature | None:
    src = (script_src or "").lower()
    for sig in CMP_CATALOG:
        if src and any(sub in src for sub in sig.domain_substrings):
            return sig
        if global_js_vars and any(v in global_js_vars for v in sig.global_js_vars):
            return sig
    return None
