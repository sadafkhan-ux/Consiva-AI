"""Reads the policy checklist out of Consiva report PDFs.

The long (evidence) reports list, for every policy requirement, either
    <requirement title>: quoted: "<exact passage>" (<url>)
or
    <requirement title>: not found in the policy text
Those two forms are the labels: a quote is a positive example of that requirement; "not found" says the policy had no such passage.
Reports without the checklist (the 2-page summaries, older formats) give no labels and are skipped, not guessed at.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from app.ml_five_page.policy.requirements import REQUIREMENTS

_OPEN, _CLOSE = "[“\"�]", "[”\"�]"
_TITLES = {r.title: r.id for r in REQUIREMENTS}
# Longest title first, so a title that contains another is matched as itself.
_TITLE_RE = "|".join(re.escape(t) for t in sorted(_TITLES, key=len, reverse=True))
_QUOTED = re.compile(rf"({_TITLE_RE}): quoted: {_OPEN}(.+?){_CLOSE}\s*\((https?://[^)\s]+)\)")
_NOT_FOUND = re.compile(rf"({_TITLE_RE}): not found in the policy text")
# The appendix table: <title> Quoted|Partially stated <basis> <provisions, starting "DPDP"> "<passage>"
_BASIS = r"(?:Required by the Act or Rules|Good practice with a duty behind it)"
_TABLE_QUOTED = re.compile(rf"({_TITLE_RE}) (?:Quoted|Partially stated) {_BASIS} (?:DPDP[^“]{{0,300}}?)“(.+?)”")
_TABLE_NOT_FOUND = re.compile(rf"({_TITLE_RE}) Not found {_BASIS}")


@dataclass
class ReportLabels:
    file: str
    quoted: dict[str, list[tuple[str, str]]] = field(default_factory=dict)   # requirement id -> [(quote, source url)]
    not_found: set[str] = field(default_factory=set)                        # requirement ids the report says are absent

    @property
    def has_labels(self) -> bool:
        return bool(self.quoted or self.not_found)


def pdf_text(path: Path) -> str:
    import pypdf

    reader = pypdf.PdfReader(str(path))
    return "\n".join((p.extract_text() or "") for p in reader.pages)


def flatten(text: str) -> str:
    """One line, single spaces: titles and quotes wrap across lines in the PDF. A hyphen left at a line end by the layout is kept as written."""
    return re.sub(r"\s+", " ", text).strip()


def parse_text(text: str, file: str = "") -> ReportLabels:
    flat = flatten(text)
    out = ReportLabels(file=file)
    for title, quote, url in _QUOTED.findall(flat):
        rid = _TITLES[title]
        q = quote.strip()
        if q and (q, url) not in out.quoted.setdefault(rid, []):
            out.quoted[rid].append((q, url))
    for title, quote in _TABLE_QUOTED.findall(flat):
        rid = _TITLES[title]
        q = quote.strip()
        if q and q not in [x for x, _ in out.quoted.get(rid, [])]:
            out.quoted.setdefault(rid, []).append((q, ""))
    for title in [*_NOT_FOUND.findall(flat), *_TABLE_NOT_FOUND.findall(flat)]:
        out.not_found.add(_TITLES[title])
    # A report that quotes a requirement somewhere and calls it not found elsewhere (two documents) counts it as found.
    out.not_found -= set(out.quoted)
    return out


def parse_pdf(path: Path) -> ReportLabels:
    return parse_text(pdf_text(path), file=str(path))
