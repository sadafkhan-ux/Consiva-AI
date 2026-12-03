"""Detects the presence/shape of a consent mechanism (banner or CMP) on the site.

Not one of the five detector modules named in docs/architecture §5, but a direct,
necessary split from policy_detector.py: that module finds policy *documents*, this
one finds the interactive consent *mechanism* — `consent_signals` is explicitly part
of the required scan output shape.
"""

import re

from app.ml_five_page.rules.tracker_catalog import match_cmp
from app.ml_five_page.scanner.page_parser import ParsedScript
from app.ml_five_page.scanner.schemas import ConsentSignalRecord

# Phrases that, on a clickable control, evidence a consent mechanism BY THEMSELVES.
# Each names the consent action explicitly; none is ordinary page furniture.
_ACCEPT_HINTS = ("accept all", "allow all", "accept cookies", "allow cookies", "agree and continue", "cookie-dialog-accept")
_REJECT_HINTS = ("reject all", "decline all", "reject non-essential", "deny all",
                 "reject cookies", "refuse all", "cookie-dialog-reject",
                 # A refusal worded as a narrow accept of cookies ("Accept Necessary Cookies", cowrks.com 2 Dec 2026). Each names cookies or necessity, so none is ordinary page furniture.
                 "accept necessary cookies", "accept only necessary", "allow necessary cookies", "necessary cookies only", "only necessary cookies",
                 "accept essential cookies", "essential cookies only", "only essential cookies", "essential only", "continue without accepting")
_GRANULAR_HINTS = ("manage preferences", "cookie settings", "cookie preferences",
                   "manage cookies", "privacy preferences")

# Words that REFINE a consent mechanism once one is established, but cannot establish
# one alone. "agree", "customize" and "preferences" are ordinary English that appear on
# perfectly normal controls -- an account page's "Preferences" link, a "Customize" button
# on a product configurator. Treating them as sufficient is what produced a fabricated
# consent banner on news.ycombinator.com; they are still read, but only to fill in
# has_granular_choices once a strong phrase has established the banner exists.
_WEAK_GRANULAR_HINTS = ("customize", "preferences")
_WEAK_ACCEPT_HINTS = ("agree", "got it", "ok")

# A whole word that names an accepting action. With a settings link it shows a banner (not a bare footer link) is on the page. Whole words only: "ok" must not match "book" or "cookie".
_CONSENT_ACTION_WORD = re.compile(r"\b(accept|allow|agree|got it|okay|ok|understood|i understand)\b")


# "Accept all" / "Allow all" / "Reject all" ... are consent wording only when the phrase ends there or is followed by something about cookies. "Allow all notifications", "Accept all friend requests" or
# "Reject all invitations" are the same words on pop-ups that have nothing to do with cookies, and used to be reported as a cookie banner (tested 17 Nov 2026).
_NON_COOKIE_OBJECT = ("notifications?", "notices?", "friends?", "requests?", "invit(?:e|es|ations?)", "e-?mails?", "newsletters?", "messages?", "alerts?", "updates?", "changes", "orders?", "payments?", "bookings?",
                      "suggestions?", "permissions?", "downloads?", "items?", "files?", "terms", "offers?", "subscriptions?", "reminders?", "tasks?", "comments?", "reviews?", "photos?", "contacts?")
_OBJECT_AFTER = r"(?!\s+(?:" + "|".join(_NON_COOKIE_OBJECT) + r")\b)"


def _has(text: str, phrase: str) -> bool:
    """The phrase as whole words. A phrase that ends in "all" is refused when it goes on to name something that is not a cookie ("allow all notifications")."""
    pattern = "(?<![a-z0-9])" + re.escape(phrase) + "(?![a-z0-9])" + (_OBJECT_AFTER if phrase.endswith(" all") else "")
    return re.search(pattern, text) is not None


def _any(text: str, phrases) -> bool:
    return any(_has(text, h) for h in phrases)


def detect_consent_signal(
    *,
    scripts: list[ParsedScript],
    visible_text: str,
    detected_global_vars: list[str],
    control_text: str | None = None,
) -> ConsentSignalRecord:
    """`evidence["confidence"]`/`evidence["detection_source"]` reflect how the
    mechanism was identified -- never a fabricated precision score, just an honest,
    documented ranking of the three detection paths in this function, from most to
    least specific:
      script_src (0.95)  -- an actual CMP loader script was observed; the strongest
                            signal since it names the vendor directly.
      global_var (0.85)  -- the CMP's own runtime object exists on the page, but no
                            matching script tag was seen (e.g. loaded some other way).
      text_keywords (0.5) -- generic accept/reject/preferences wording found; a real
                            banner-like UI, but the specific vendor is NOT claimed.
      none (0.0)          -- no consent mechanism detected at all.
    `cmp_vendor` is only ever set when match_cmp() actually identified one -- never
    guessed from the generic keyword path.

    `control_text` is the text of clickable controls and consent-dialog containers
    (page_parser.extract_control_text). The keyword paths read THAT, not the page's
    prose. Reading prose reported a consent banner on news.ycombinator.com -- a site
    with no consent UI at all and zero matches for cookie/consent/gdpr in its HTML --
    because a user comment said "both parties agree on this", and the pipeline turned
    that into a high-priority finding about a Reject control that does not exist.
    A consent banner is a thing you click, so only clickable things are evidence of one.

    Falls back to `visible_text` when `control_text` is not supplied, so existing
    callers keep working; every caller in the scanner passes it."""
    text = (control_text if control_text is not None else visible_text).lower()

    cmp_match = None
    detection_source = None
    for script in scripts:
        cmp_match = match_cmp(script_src=script.src, global_js_vars=tuple(detected_global_vars))
        if cmp_match:
            detection_source = "script_src"
            break
    if cmp_match is None and detected_global_vars:
        cmp_match = match_cmp(global_js_vars=tuple(detected_global_vars))
        if cmp_match:
            detection_source = "global_var"

    has_reject_all = _any(text, _REJECT_HINTS)
    has_accept = _any(text, _ACCEPT_HINTS)
    # Wording that only a displayed banner carries. A footer "Manage cookies" link (granular wording) is on pages
    # whose banner is not showing, so it does not count: cnn.com and bbc.com have one and showed no banner.
    banner_wording_seen = has_reject_all or has_accept
    # A strong granular phrase stands alone; a weak one only counts once something
    # else has already established that a consent mechanism is present.
    has_strong_granular = _any(text, _GRANULAR_HINTS)
    established = has_reject_all or has_accept or has_strong_granular
    has_granular = has_strong_granular or (
        established and any(h in text for h in _WEAK_GRANULAR_HINTS)
    )
    if established:
        has_accept = has_accept or any(h in text for h in _WEAK_ACCEPT_HINTS)

    if cmp_match:
        confidence = 0.95 if detection_source == "script_src" else 0.85
        # A CMP SCRIPT being loaded says nothing about whether its banner was ever shown. Many consent tools
        # display nothing to visitors outside the regions the site targets (cnn.com's OneTrust, lemonde.fr, bbc.com
        # showed no banner to a visitor in India), and a banner can sit behind an age gate. With no consent wording
        # on any clickable control, "there is no reject-all option" is not something the scan observed, so it is
        # left unknown (None) rather than reported as False -- rule R-005 only fires on a False.
        banner_ui_observed = banner_wording_seen
        return ConsentSignalRecord(
            mechanism_type="cmp",
            cmp_vendor=cmp_match.cmp_vendor,
            # Both are facts ABOUT A DISPLAYED BANNER, so they are recorded only when banner wording (an Accept or Reject control) was seen. A footer "manage cookies" link
            # alone used to make the signal "established", which recorded "no reject-all" (False) and "granular choices" (True) for a banner no one had seen.
            has_reject_all=has_reject_all if banner_wording_seen else None,
            has_granular_choices=has_granular if banner_wording_seen else None,
            evidence={
                "matched_cmp": cmp_match.cmp_vendor, "global_vars": detected_global_vars,
                "confidence": confidence, "detection_source": detection_source,
                "banner_ui_observed": banner_ui_observed,
                # What the page's control text said, kept even when it is not recorded as a fact about a banner (see above), so that a later click that proves the banner WAS
                # displayed (crawler._reconcile_banner_presence) can restore it.
                "text_has_reject_all": has_reject_all, "text_has_granular_choices": has_granular,
            },
        )
    # A footer "Cookie settings" / "Manage cookies" link is on pages that show no banner at all (clyzo.com, 16 Nov 2026: reported "Cookie banner detected, no reject-all, per-purpose choices"
    # for a site a visitor sees no banner on). A banner is something you accept or refuse, so a settings link counts only beside an Accept-type control; on its own it is recorded as a
    # link seen, not as a banner.
    banner_established = banner_wording_seen or (has_strong_granular and bool(_CONSENT_ACTION_WORD.search(text)))
    if banner_established:
        return ConsentSignalRecord(
            mechanism_type="banner",
            has_reject_all=has_reject_all,
            has_granular_choices=has_granular,
            evidence={
                "matched_keywords": [
                    h for h in _ACCEPT_HINTS + _REJECT_HINTS + _GRANULAR_HINTS if _has(text, h)
                ],
                "confidence": 0.5, "detection_source": "control_text_keywords",
                # Said plainly in the record, because a 0.5 signal was being read
                # downstream as an established fact about the page.
                "caveat": (
                    "Matched consent wording on clickable controls; no CMP vendor "
                    "signature was found. Treat as a POSSIBLE consent mechanism to be "
                    "confirmed by a person, not as a confirmed banner."
                ),
            },
        )
    return ConsentSignalRecord(
        mechanism_type="none", has_reject_all=None, has_granular_choices=None,
        evidence={"confidence": 0.0, "detection_source": None, "cookie_settings_link_only": has_strong_granular},
    )
