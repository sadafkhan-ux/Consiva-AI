"""Deterministic classification of a DSR request into a controlled type (prompt §14).

The rule the prompt sets is "prefer deterministic logic where possible; use the LLM
only where ambiguity requires reasoning". This module is the deterministic half. It
returns a verdict for the clear cases and explicitly declines the rest, so the
caller knows when a model is actually needed rather than calling one every time.

Two things it deliberately does NOT do:

  * It never returns a type outside CLASSIFIABLE_TYPES. The vocabulary is closed, so
    neither a rule nor a model can invent "partial_deletion" as a request type.

  * It never resolves a genuine conflict by picking the higher score. "Send me my
    data and then delete it" is two requests, and quietly honouring the deletion half
    while dropping the access half is exactly the silent loss §47 forbids. Conflicts
    return `ambiguous` so a human (or the model, then a human) decides.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.agents.dsr.schemas import case

# Confidence bands. A phrase match is strong evidence of intent; a bare keyword is
# weaker because the same word appears in unrelated sentences ("I deleted my
# account myself, but what do you still hold?" is an ACCESS request).
CONF_PHRASE = 0.95
CONF_KEYWORD = 0.75
CONF_AMBIGUOUS = 0.0

METHOD_DETERMINISTIC = "deterministic"
METHOD_LLM = "llm"
METHOD_MANUAL = "manual"


@dataclass(frozen=True)
class ClassificationResult:
    """A verdict, or an explicit refusal to guess.

    `request_type` is None only when `ambiguous` is True -- the caller must then
    either ask the model or route to human review. It is never None-because-nothing-
    matched: an unmatched request classifies as OTHER, which is a real, reviewable
    outcome rather than a gap.
    """

    request_type: str | None
    confidence: float
    method: str
    evidence: tuple[str, ...]
    ambiguous: bool = False
    candidates: tuple[str, ...] = ()

    @property
    def needs_reasoning(self) -> bool:
        """True when a model or a human should look at this before it proceeds."""
        return self.ambiguous or self.request_type == case.OTHER


_ACCESS_WHAT_YOU_HOLD = (
    r"what (personal )?(data|information|details)? ?(do |does )?(you|your company|the company|this company) "
    r"(have|hold|holds|store|stores|keep|keeps|collect|collects|process|processes)"
)
_ACCESS_SHOW_MY_DATA = (
    r"(show|display|let me see|give|send|tell|provide) (me )?(all )?(of )?my (personal )?"
    r"(data|information|details|records)"
)
_HINGLISH_SHOW_ME = (
    r"(mujhe|mujhko|mereko|mujhe apna)?\s?(mera|meri|mere) (personal )?"
    r"(data|jankari|information|details?|records?)( ko)? "
    r"(dikhao|dikhaiye|dikha do|dikhayein|dikhana|batao|bataiye|batana|bhejo|bhejiye|dijiye|do)\b"
)
_HINGLISH_WHERE_IS_MY_DATA = (
    r"(mera|meri|mere) (personal )?(data|jankari|information|details?|records?) "
    r"(kahan|kaha|kidhar|kahaan|kya kya|kitna|kaun kaun)"
)
_HINGLISH_DELETE = (
    r"(mera|meri|mere) (personal )?(data|jankari|information|details?|records?|account) "
    r"(delete|hata|hatao|mita|mitao|erase)"
)
_HINGLISH_CORRECT = (
    r"(mera|meri|mere) (personal )?(data|jankari|information|details?|records?) "
    r"(sahi|theek|badal|badlo|update|correct|sudhar)"
)

# Phrases that state an intent outright. Matched on a word-boundary regex over the
# normalized text, so "erase my data" hits but "eraser" does not.
_PHRASES: tuple[tuple[str, str], ...] = (
    # Nomination (DPDP s.14): naming someone to exercise the person's rights after their death
    # or incapacity. "Change my nominee" and "revoke my nomination" are nominations too (see
    # _SUBSUMES), not a correction or a consent withdrawal.
    (r"\bnominat(e|ed|ing|ion|ions)\b", case.NOMINATION),
    (r"\bnominee(s)?\b", case.NOMINATION),
    (r"(in (the )?(event|case) of|after|upon|on) my (death|demise|incapacity)", case.NOMINATION),
    (r"\bif i (die|pass away|become incapacitated)\b", case.NOMINATION),
    (r"(mere|meri) (baad|maut|mrityu)", case.NOMINATION),
    # Deletion / erasure.
    (r"delete (my|all my|any) (personal )?(data|information|details|account|records)", case.DELETION),
    (r"erase (my|all my|any) (personal )?(data|information|details|account|records)", case.DELETION),
    (r"remove (my|all my) (personal )?(data|information|details|account|records)", case.DELETION),
    (r"right to (be forgotten|erasure)", case.DELETION),
    (r"(close|deactivate) my account and delete", case.DELETION),
    (r"stop (processing|storing) my (personal )?(data|information)", case.DELETION),
    # Correction / rectification.
    (r"(correct|update|change|fix|amend|rectify) my", case.CORRECTION),
    (r"(is|are) (wrong|incorrect|outdated|out of date)", case.CORRECTION),
    (r"right to (rectification|correction)", case.CORRECTION),
    (r"should be (updated|corrected|changed)", case.CORRECTION),
    # Completion (DPDP s.12: correction, COMPLETION and updating are one right). "My address is
    # missing", "complete my profile", "add my missing date of birth".
    (r"(complete|fill in|fill out) my (profile|details|record|records|information|data|account)", case.CORRECTION),
    (
        r"\bmy (address|name|phone|phone number|mobile number|email|email address|date of birth|"
        r"details|information|record|records|profile) (is|are) (missing|incomplete|not complete)\b",
        case.CORRECTION,
    ),
    (r"\badd (my|the) (missing )?(address|name|phone|number|email|date of birth|details|information)", case.CORRECTION),
    (r"\bmissing (address|name|phone|number|email|date of birth|details|information)\b", case.CORRECTION),
    # Access.
    (r"(show|tell|send|give) me (what|all|a copy|the) ", case.ACCESS),
    (r"what (personal )?(data|information) do you (have|hold|store|keep)", case.ACCESS),
    (r"(copy|copies) of my (personal )?(data|information|records)", case.ACCESS),
    (r"right (of|to) access", case.ACCESS),
    (r"access (my|to my) (personal )?(data|information|records)", case.ACCESS),
    # "I want to know what data you have about me", "what information does the company hold".
    (_ACCESS_WHAT_YOU_HOLD, case.ACCESS),
    # "show me my personal data", "let me see my information", "I want to view my records".
    (_ACCESS_SHOW_MY_DATA, case.ACCESS),
    (r"(see|view|know|find out) (all )?(of )?my (personal )?(data|information|details|records)", case.ACCESS),
    # Hinglish (Hindi in Latin script), the way these are typed: "mujhe mera data dikhao",
    # "mera data kahan use ho raha hai", "aapke paas mera kya data hai".
    (_HINGLISH_SHOW_ME, case.ACCESS),
    (_HINGLISH_WHERE_IS_MY_DATA, case.ACCESS),
    (r"(aapke|apke|tumhare) (paas|pas) (mera|meri|mere) (kya|kaun|kitna)", case.ACCESS),
    # Hinglish for the other requests, so they are not read as "unclear" and left unsearched.
    (_HINGLISH_DELETE, case.DELETION),
    (_HINGLISH_CORRECT, case.CORRECTION),
    (r"(mera|meri|mere) (consent|sahmati|permission) (wapas|vapas|withdraw|hata)", case.WITHDRAW_CONSENT),
    (r"\b(shikayat|shikayaat)\b", case.GRIEVANCE),
    # Export / portability. Checked before ACCESS keywords because an export request
    # is a narrower, more specific form of access and its own controlled type.
    (r"(export|download|portab)", case.EXPORT),
    (r"machine[- ]readable", case.EXPORT),
    (r"transfer my data to", case.EXPORT),
    # Withdrawal of consent -- a different request from erasure, see case.WITHDRAW_CONSENT.
    (r"(withdraw|revoke|retract|rescind) (my |the |all )?(consent|permission)", case.WITHDRAW_CONSENT),
    (r"opt[- ]?out", case.WITHDRAW_CONSENT),
    # A complaint is not a lookup. See case.GRIEVANCE.
    (r"\b(grievance|grievances|complaint|complain)\b", case.GRIEVANCE),
    # Information about processing, as distinct from the data itself.
    (r"(why|how) (do|are) you (process|use|collect|share)", case.INFORMATION),
    (r"who (do you share|have you shared|else has)", case.INFORMATION),
    (r"(what is|explain) your (retention|privacy) (policy|period)", case.INFORMATION),
    (r"purpose(s)? (of|for) (processing|collecting)", case.INFORMATION),
    (r"how long do you (keep|store|retain)", case.INFORMATION),
)

# Single words that suggest a type without stating it. Weaker, and only consulted
# when no phrase matched.
_KEYWORDS: dict[str, str] = {
    "delete": case.DELETION,
    "deletion": case.DELETION,
    "erase": case.DELETION,
    "erasure": case.DELETION,
    "forgotten": case.DELETION,
    "correct": case.CORRECTION,
    "correction": case.CORRECTION,
    "rectify": case.CORRECTION,
    "rectification": case.CORRECTION,
    "update": case.CORRECTION,
    "wrong": case.CORRECTION,
    "incorrect": case.CORRECTION,
    "access": case.ACCESS,
    "copy": case.ACCESS,
    "disclose": case.ACCESS,
    "export": case.EXPORT,
    "download": case.EXPORT,
    "portability": case.EXPORT,
    "retention": case.INFORMATION,
    "purpose": case.INFORMATION,
    "withdraw": case.WITHDRAW_CONSENT,
    "revoke": case.WITHDRAW_CONSENT,
    "grievance": case.GRIEVANCE,
    "complaint": case.GRIEVANCE,
    "nominee": case.NOMINATION,
    "nominate": case.NOMINATION,
    "nomination": case.NOMINATION,
}

_COMPILED_PHRASES = tuple((re.compile(pattern), rtype) for pattern, rtype in _PHRASES)
_WORD = re.compile(r"[a-z]+")

# Pairs that routinely appear together without being a real conflict, with the type
# that wins. These are cases where one intent is phrased THROUGH the other: "download
# a copy of my data" reads as both EXPORT and ACCESS, but it is one request, and the
# narrower type is the right answer.
_SUBSUMES: dict[frozenset[str], str] = {
    frozenset({case.DELETION, case.ACCESS}): case.DELETION,
    frozenset({case.CORRECTION, case.ACCESS}): case.CORRECTION,
    frozenset({case.EXPORT, case.ACCESS}): case.EXPORT,
    frozenset({case.INFORMATION, case.ACCESS}): case.INFORMATION,
    # "Revoke my nomination", "update my nominee", "show me my nominee": the nomination is the
    # request; the other verb only says what to do with it.
    frozenset({case.NOMINATION, case.WITHDRAW_CONSENT}): case.NOMINATION,
    frozenset({case.NOMINATION, case.CORRECTION}): case.NOMINATION,
    frozenset({case.NOMINATION, case.ACCESS}): case.NOMINATION,
}

# Subsumption above is only safe for ONE clause. "Download a copy of my data" is one
# request wearing two labels; "send me my data and then delete it" is two requests,
# and collapsing it to DELETION silently drops the access half (§47). A coordinating
# conjunction joining two intents is the deterministic signal that tells them apart,
# and it overrides subsumption rather than being weighed against it.
_MULTI_INTENT = re.compile(
    r"\band then\b|\band also\b|\balso,? please\b|\bas well as\b|\band i (also )?want\b"
    r"|\bafter that\b|\bsecondly\b|;"
    r"|\baur phir\b|\baur bhi\b|\buske baad\b"
)


# An erasure verb the requester explicitly DECLINES: "do not delete my data", "please don't
# erase my account", "without deleting anything", "no deletion". Matching the verb alone
# read all of these as a deletion request -- the opposite of what was asked -- and at the
# highest confidence band. The span is removed before any rule runs, so a declined erasure
# can never be classified as one. Up to two words may sit between the negator and the verb
# ("do not want to delete" is NOT matched: three words), which keeps this from swallowing
# an unrelated "not ... delete" further along the sentence.
_DECLINED_ERASURE = re.compile(
    r"\b(?:do not|don't|dont|do n't|never|not|without|no)\s+(?:\w+\s+){0,2}?"
    r"(?:delete|deleting|deletion|erase|erasing|erasure|remove|removing)\b"
)


# The Hinglish forms of the same refusal: "delete mat karo", "mera data delete nahi karna".
_DECLINED_ERASURE_AFTER = re.compile(
    r"\b(?:delete|erase|hata|hatao|mita|mitao)\s+(?:\w+\s+)?(?:mat|nahi|nahin|na)\b"
)


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


def _strip_declined_erasure(normalized: str) -> tuple[str, bool]:
    """The text with any declined erasure removed, and whether anything was removed."""
    stripped, count = _DECLINED_ERASURE.subn(" ", normalized)
    stripped, count_after = _DECLINED_ERASURE_AFTER.subn(" ", stripped)
    return re.sub(r"\s+", " ", stripped).strip(), bool(count or count_after)


def classify(raw_request: str) -> ClassificationResult:
    """Classify a request from its text alone.

    Never raises and never returns an unknown type. The worst case is
    `ambiguous=True`, which routes to the model or a human.
    """
    normalized = _normalize(raw_request or "")
    normalized, erasure_declined = _strip_declined_erasure(normalized)
    declined_note = ("an erasure was explicitly declined and was not counted as a deletion request",)
    note = declined_note if erasure_declined else ()
    if not normalized:
        return ClassificationResult(
            request_type=case.OTHER, confidence=CONF_AMBIGUOUS, method=METHOD_DETERMINISTIC,
            evidence=note or ("empty request text",),
        )

    phrase_hits: list[tuple[str, str]] = []
    for pattern, request_type in _COMPILED_PHRASES:
        match = pattern.search(normalized)
        if match:
            phrase_hits.append((request_type, match.group(0)))

    joined = bool(_MULTI_INTENT.search(normalized))

    if phrase_hits:
        types = {t for t, _ in phrase_hits}
        if joined:
            # "send me my data and then delete it": the second clause may only be a bare keyword.
            # Dropping it would honour half of what was asked and say nothing about the rest.
            types |= {_KEYWORDS[w] for w in set(_WORD.findall(normalized)) & _KEYWORDS.keys()}
        resolved = _resolve(types, joined=joined)
        evidence = tuple(f"matched phrase {matched!r} -> {t}" for t, matched in phrase_hits[:5]) + note
        if resolved is None:
            return ClassificationResult(
                request_type=None, confidence=CONF_AMBIGUOUS, method=METHOD_DETERMINISTIC,
                evidence=evidence + (f"conflicting intents: {sorted(types)}",),
                ambiguous=True, candidates=tuple(sorted(types)),
            )
        return ClassificationResult(
            request_type=resolved, confidence=CONF_PHRASE, method=METHOD_DETERMINISTIC,
            evidence=evidence,
        )

    words = set(_WORD.findall(normalized))
    keyword_hits = {(_KEYWORDS[w], w) for w in words & _KEYWORDS.keys()}
    if keyword_hits:
        types = {t for t, _ in keyword_hits}
        resolved = _resolve(types, joined=joined)
        evidence = tuple(
            f"keyword {w!r} -> {t}" for t, w in sorted(keyword_hits, key=lambda h: h[1])[:5]
        ) + note
        if resolved is None:
            return ClassificationResult(
                request_type=None, confidence=CONF_AMBIGUOUS, method=METHOD_DETERMINISTIC,
                evidence=evidence + (f"conflicting intents: {sorted(types)}",),
                ambiguous=True, candidates=tuple(sorted(types)),
            )
        return ClassificationResult(
            request_type=resolved, confidence=CONF_KEYWORD, method=METHOD_DETERMINISTIC,
            evidence=evidence,
        )

    # Nothing matched. OTHER is a real outcome that routes to review -- not a gap,
    # and not a guess.
    return ClassificationResult(
        request_type=case.OTHER, confidence=CONF_AMBIGUOUS, method=METHOD_DETERMINISTIC,
        evidence=("no deterministic rule matched the request text",) + note,
    )


def _resolve(types: set[str], *, joined: bool) -> str | None:
    """One type, or None when the request genuinely asks for two different things.

    `joined` says the text coordinates two clauses ("... and then ..."). When it
    does, two matched types are two requests and subsumption must not apply -- that
    is the difference between "download a copy of my data" (one request) and "send
    me my data and then delete it" (two).
    """
    if len(types) == 1:
        return next(iter(types))
    if joined:
        return None
    if len(types) == 2 and (winner := _SUBSUMES.get(frozenset(types))):
        return winner
    return None


def coerce_model_type(value: str | None) -> str | None:
    """Hold an LLM's answer to the same closed vocabulary the rules use.

    Returns None for anything outside it, so an invented type ("partial_deletion",
    "gdpr_request") is discarded rather than written to the case. The caller treats
    None as "the model did not classify this" and routes to human review.
    """
    if not value:
        return None
    candidate = value.strip().lower()
    return candidate if candidate in case.CLASSIFIABLE_TYPES else None
