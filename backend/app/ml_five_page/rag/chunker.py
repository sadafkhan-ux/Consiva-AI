"""Token-bounded chunking with overlap, per source page — kept simple (character-count
approximation of tokens) rather than pulling in a tokenizer dependency for Phase 1."""

import re
from dataclasses import dataclass, field

from app.ml_five_page.rag.text_quality import is_readable_text

_CHARS_PER_TOKEN_ESTIMATE = 4

# Conservative on purpose: only explicit "Section"/"Rule"/"Chapter"-prefixed headings are
# matched, never a bare numbered line — a missed section beats a wrong one (master
# prompt's "never fabricate" principle applies to citations too).
#
# The capture stops at the next sentence-ending punctuation (or newline) rather than a
# flat character count: a fixed-width cutoff was found, live, to slice a real match off
# mid-word/mid-clause (e.g. "...shall come into" instead of "...shall come into force.")
# when a PDF line-wrap happened to put a body-text phrase like "section 6 and clause..."
# at the start of a line -- this doesn't fix that false-positive match itself (this
# module still can't tell a true heading from a mid-sentence section reference without
# layout/font info the plain-text extraction has already lost), but it stops the
# captured snippet from being truncated into a garbled, misleading fragment either way.
# 200 chars is a fallback ceiling, not the normal case -- most sentences end well before it.
#
# The keyword is matched CASE-SENSITIVELY, which is the one signal plain-text extraction
# still carries once layout and font are gone, and it is what separates a real heading
# from a mid-sentence cross-reference. Measured over the whole ingested corpus (279
# chunks, 7 documents): all 15 capitalised matches are genuine headings ("CHAPTER II",
# "CHAPTER XIIA"), and all 21 lower-case ones are body text a PDF line-wrap had pushed to
# the start of a line -- "section 35;]", "section 28 were", "section 2 of the National
# Commission for Allied and Healthcare Professions Act, 2021", "rule 38-A, sub-rules (1)
# and (2) and sub-clauses (i)...". Those were reaching the customer-facing report as the
# cited DPDP reference for a finding, which is worse than citing nothing: a real-looking
# legal reference that does not support the claim. Requiring the capital drops all 21 and
# loses none of the 15 -- the "a missed section beats a wrong one" rule above, applied.
_SECTION_HEADING_RE = re.compile(
    r"(?m)^\s*((?:CHAPTER|Chapter|SECTION|Section|RULE|Rule)\s+[IVXLCDM\d]+[A-Za-z]?\b[^\n]{0,200}?)"
    r"(?=\(hereinafter|[.;]\s|[.;]$|\n|$)"
)

# A line repeated identically on most pages of a document is a running header/footer
# (title banner, page number, copyright line), not body text -- left in, it runs
# straight into whatever real heading follows it on the page (e.g. a title banner
# "...Act, 2023" immediately followed by "Section 7 (hereinafter...)" with no sentence
# break pypdf's plain-text extraction preserves), which is exactly what produced a
# `section` value like "DPDP Act 2023 2023 -- Section 7 (hereinafter referred to..."
# a duplicated "2023" and a run-on of two unrelated lines glued into one "heading".
_MIN_PAGES_FOR_BOILERPLATE_DETECTION = 3
_BOILERPLATE_LINE_FRACTION = 0.5

# A duplicated word pair ("2023 2023") is a near-universal pypdf artifact of the same
# repeated line being extracted immediately adjacent to itself (column/overlay text,
# or boilerplate detection above not catching a near-miss). Collapsed rather than left
# in, since a citation's `section` text is shown to a customer verbatim.
_DUPLICATE_WORD_RE = re.compile(r"\b(\w+)\s+\1\b", re.IGNORECASE)


def _strip_boilerplate_lines(pages: list[dict]) -> list[dict]:
    """Drops lines that repeat, verbatim, across at least half of a multi-page
    document's pages -- running headers/footers, not content. Skipped for short
    documents, where a genuinely repeated short phrase (a defined term, a cross-
    reference) is far more likely than a page banner."""
    if len(pages) < _MIN_PAGES_FOR_BOILERPLATE_DETECTION:
        return pages

    counts: dict[str, int] = {}
    for page in pages:
        for line in {ln.strip() for ln in page["text"].splitlines() if ln.strip()}:
            counts[line] = counts.get(line, 0) + 1

    threshold = len(pages) * _BOILERPLATE_LINE_FRACTION
    boilerplate = {line for line, count in counts.items() if count >= threshold}
    if not boilerplate:
        return pages

    return [
        {**page, "text": "\n".join(
            ln for ln in page["text"].splitlines() if ln.strip() not in boilerplate
        )}
        for page in pages
    ]


def _clean_heading(text: str) -> str:
    return _DUPLICATE_WORD_RE.sub(r"\1", text).strip(" -–—")


@dataclass
class Chunk:
    content: str
    chunk_index: int
    token_count: int
    metadata: dict = field(default_factory=dict)


def _split_with_overlap(text: str, max_chars: int, overlap_chars: int) -> list[tuple[str, int]]:
    """Returns [(piece, start_offset_in_text), ...]."""
    text = text.strip()
    if not text:
        return []
    if len(text) <= max_chars:
        return [(text, 0)]

    pieces = []
    start = 0
    while start < len(text):
        end = min(start + max_chars, len(text))
        if end < len(text):
            last_space = text.rfind(" ", start, end)
            if last_space > start:
                end = last_space
        piece = text[start:end].strip()
        if piece:
            pieces.append((piece, start))
        if end >= len(text):
            break
        start = max(end - overlap_chars, start + 1)
    return pieces


# ── Numbered provisions of an Act or Rules ─────────────────────────────────────────────────────────────────────────────────────────
# An Act's sections and the Rules' rules do not start with the word "Section" or "Rule": they start with their number ("8. (1) A Data Fiduciary shall ...",
# "3. Notice given by Data Fiduciary to Data Principal.—(1) ..."), which the heading pattern above cannot see, so the stored labels were a chapter at best and a
# cross-reference at worst ("section 8, to direct any urgent remedial ..."). A numbered line is taken as a provision only when its number follows the last one
# taken (a footnote "1." under section 43 is not section 1), and never on a table of contents (a page among the first five with a dozen or more numbered lines).
_NUMBERED_LINE_RE = re.compile(r"(?m)^[ \t]*(\d{1,3})([A-Z]{0,2})\.[ \t]*([^\n]{0,220})")
_SCHEDULE_LINE_RE = re.compile(r"(?m)^[ \t]*((?:FIRST|SECOND|THIRD|FOURTH|FIFTH|SIXTH|SEVENTH|EIGHTH|NINTH|TENTH|ELEVENTH|TWELFTH)\s+SCHEDULE)[ \t]*$")
# "Notice given by Data Fiduciary to Data Principal.—(1)": the provision's own title, before the dash that opens its text.
_PROVISION_TITLE_RE = re.compile(r"^([A-Z][^.\n—–]{3,120}?)\.\s?[—–-]")
_MAX_NUMBER_STEP = 12          # sections omitted from an Act leave gaps (IT Act 48 to 50); a larger jump is not the next provision
_CONTENTS_PAGE_LINES = 12
_CONTENTS_FIRST_PAGES = 5


def provision_kind(source_type: str, title: str = "") -> str | None:
    """"Section" for an Act, "Rule" for the Rules, None for anything else (a notification, guidance), which keeps the heading pattern alone."""
    if source_type == "dpdp_rules":
        return "Rule"
    if source_type == "dpdp_act" or re.search(r"\bAct\b", title):
        return "Section"
    return None


def _mostly_latin(text: str) -> bool:
    return bool(text) and sum(ch.isascii() for ch in text) / len(text) >= 0.6


def provision_markers(pages: list[dict], kind: str | None) -> list[tuple[int, int, str]]:
    """(page index, offset in the page's stripped text, label) for every provision start, in document order. `pages` are already boilerplate-stripped.
    A bilingual document (the Rules: Hindi, then English) starts counting again with each language."""
    if kind not in ("Section", "Rule"):
        return []
    markers: list[tuple[int, int, str]] = []
    prev, prev_suffix, in_schedules, language = 0, "", False, None
    for index, page in enumerate(pages):
        text = page["text"].strip()
        latin = _mostly_latin(text)
        if latin != language:
            language, prev, prev_suffix, in_schedules = latin, 0, "", False
        numbered = list(_NUMBERED_LINE_RE.finditer(text))
        if kind == "Section" and index < _CONTENTS_FIRST_PAGES and len(numbered) >= _CONTENTS_PAGE_LINES:
            markers.append((index, 0, "Arrangement of sections"))
            continue
        events = sorted([(m.start(), "n", m) for m in numbered] + [(m.start(), "s", m) for m in _SCHEDULE_LINE_RE.finditer(text)], key=lambda e: e[0])
        for offset, what, m in events:
            if what == "s":
                in_schedules = True
                markers.append((index, offset, m.group(1).title()))
                continue
            if in_schedules:
                continue
            number, suffix = int(m.group(1)), m.group(2)
            if prev < number <= prev + _MAX_NUMBER_STEP or (number == prev and suffix > prev_suffix):
                title = _PROVISION_TITLE_RE.match((m.group(3) or "").strip()) if latin else None
                markers.append((index, offset, f"{kind} {number}{suffix}" + (f" — {title.group(1).strip()}" if title else "")))
                prev, prev_suffix = number, suffix
            elif kind == "Rule" and number == 1 and prev >= 5:
                # The rules have ended and the schedules begin; in the Hindi text their headings cannot be read, so they are named generically.
                in_schedules = True
                markers.append((index, offset, "Schedule"))
    return markers


def provision_at(markers: list[tuple[int, int, str]], page_index: int, offset: int) -> str | None:
    """The provision in force at this place: the last marker at or before it, carried over from earlier pages."""
    found = None
    for m_page, m_offset, label in markers:
        if (m_page, m_offset) <= (page_index, offset):
            found = label
        else:
            break
    return found


def _nearest_heading(text: str, upto_offset: int) -> str | None:
    """Last Section/Rule/Chapter heading at or before `upto_offset` in `text`."""
    best: str | None = None
    for match in _SECTION_HEADING_RE.finditer(text):
        if match.start() > upto_offset:
            break
        best = _clean_heading(match.group(1))
    return best


def section_label(markers: list[tuple[int, int, str]], page_index: int, stripped_page: str, offset: int) -> str | None:
    """The label for a place in a document: the numbered provision in force there, else the heading pattern's match on the page."""
    return provision_at(markers, page_index, offset) or _nearest_heading(stripped_page, offset)


def chunk_pages(pages: list[dict], *, max_chars: int = 1500, overlap_chars: int = 200, kind: str | None = None) -> list[Chunk]:
    """`pages`: [{"page_number": int, "text": str}, ...] from a loader. Chunks never
    span multiple pages, so each chunk's `metadata.page_number` is unambiguous.
    `metadata.section` is a best-effort heading match — None when nothing was
    confidently detected, never guessed. `kind` ("Section" or "Rule", see provision_kind) also reads numbered provisions."""
    pages = _strip_boilerplate_lines(pages)
    markers = provision_markers(pages, kind)
    chunks: list[Chunk] = []
    for page_index, page in enumerate(pages):
        stripped = page["text"].strip()
        for piece, offset in _split_with_overlap(page["text"], max_chars, overlap_chars):
            if not is_readable_text(piece):
                continue   # legacy-encoded Hindi pages extract as garbage: see rag/text_quality.py
            chunks.append(Chunk(
                content=piece,
                chunk_index=len(chunks),
                token_count=len(piece) // _CHARS_PER_TOKEN_ESTIMATE,
                metadata={
                    "page_number": page["page_number"],
                    # The heading in force at the middle of the chunk, where most of its text sits. The heading reached by the chunk's END labelled a chunk about
                    # Section 6 (consent) "Section 7" when the next heading began in its last lines, so a finding cited the wrong section (audit, 2 Dec 2026).
                    "section": section_label(markers, page_index, stripped, offset + len(piece) // 2),
                },
            ))
    return chunks
