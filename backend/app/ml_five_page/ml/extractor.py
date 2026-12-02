"""The trained policy reader as a drop-in replacement for the cloud model's policy extraction.

It answers in the cloud model's own shape (PolicyExtraction: per requirement found / quote / document), so policy/analysis.py treats the answer exactly as
it treats the model's: the quote must be an exact slice of the page (verify_quote), and judge() and the fixed-pattern rescue then apply unchanged.
Every quote offered is a slice of the document text, so it always passes verification.
"""

from __future__ import annotations

import logging
import re
from functools import lru_cache
from pathlib import Path

from app.ml_five_page.ml.text_model import PolicyReader
from app.ml_five_page.policy.analysis import MAX_QUOTE_CHARS, MIN_QUOTE_CHARS, PolicyDocument, PolicyExtraction, PolicyReqResult
from app.ml_five_page.policy.requirements import PolicyRequirement

logger = logging.getLogger(__name__)
MODEL_PATH = Path(__file__).resolve().parent / "models" / "policy_reader.json"
_BREAK = re.compile(r"(?<=[.!?;:])\s+(?=[A-Z0-9“\"(])|\n+|\s[•●▪–-]\s")


# Requirements with no training example yet are answered by a written rule: the first sentence that names the topic. Replaced by a learned model as
# soon as examples exist (train.py lists them under meta.rule_only).
_LANGS = r"English|Hindi|Bengali|Bangla|Tamil|Telugu|Marathi|Gujarati|Kannada|Malayalam|Odia|Oriya|Punjabi|Urdu|Assamese|scheduled languages?|Eighth Schedule"
RULES: dict[str, re.Pattern[str]] = {
    "notice_language": re.compile(rf"\b(?:available|provided|published|offered|accessible|read|translated)\b[^.]{{0,100}}\b(?:{_LANGS})\b|"
                                  rf"\b(?:{_LANGS})\b[^.]{{0,60}}\b(?:version|translation|language)\b", re.IGNORECASE),
    "children_data": re.compile(r"\b(?:child(?:ren)?|minors?|under (?:the age of )?(?:18|eighteen)|below (?:the age of )?(?:18|eighteen)|"
                                r"parental consent|parent or (?:lawful )?guardian)\b", re.IGNORECASE),
}


@lru_cache(maxsize=1)
def _load(path: str, mtime: float) -> PolicyReader:
    return PolicyReader.load(Path(path))


def load_reader(path: Path = MODEL_PATH) -> PolicyReader | None:
    """The trained reader, or None when no model has been trained yet. Reloaded when the file changes."""
    if not path.is_file():
        return None
    return _load(str(path), path.stat().st_mtime)


def sentences(text: str) -> list[str]:
    """Exact slices of `text` that a reader can quote: sentence-like pieces, short ones joined to the next, long ones cut at a comma (or hard)."""
    spans, start = [], 0
    for m in _BREAK.finditer(text):
        spans.append((start, m.start()))
        start = m.end()
    spans.append((start, len(text)))
    out, carry = [], None
    for s, e in spans:
        if carry is not None:
            s = carry
            carry = None
        piece = text[s:e].strip()
        if not piece:
            continue
        if len(piece) < MIN_QUOTE_CHARS:
            carry = s
            continue
        while len(piece) > MAX_QUOTE_CHARS:
            cut = piece.rfind(", ", 0, MAX_QUOTE_CHARS)
            cut = cut + 1 if cut >= MIN_QUOTE_CHARS else MAX_QUOTE_CHARS
            out.append(piece[:cut].strip())
            piece = piece[cut:].strip()
        if len(piece) >= MIN_QUOTE_CHARS:
            out.append(piece)
    return out


def read(reader: PolicyReader, docs: list[PolicyDocument], reqs: list[PolicyRequirement]) -> tuple[PolicyExtraction, dict]:
    """For each requirement, the highest-scoring sentence across the documents; found when it clears that requirement's threshold."""
    pieces = [(i, s) for i, d in enumerate(docs, 1) for s in sentences(d.text)]
    scored = [(i, s, reader.scores(s)) for i, s in pieces]
    results, best_scores = [], {}
    for r in reqs:
        model = reader.models.get(r.id)
        if model is None and r.id in RULES:
            hit = next(((i, s) for i, s in pieces if RULES[r.id].search(s)), None)
            best_scores[r.id] = "rule"
            results.append(PolicyReqResult(id=r.id, found=hit is not None, quote=hit[1] if hit else "", document=hit[0] if hit else 0))
            continue
        if model is None or not scored:
            results.append(PolicyReqResult(id=r.id, found=False, quote="", document=0))
            continue
        doc, quote, sc = max(scored, key=lambda x: x[2].get(r.id, 0.0))
        p = sc.get(r.id, 0.0)
        best_scores[r.id] = round(p, 4)
        found = p >= model.threshold
        results.append(PolicyReqResult(id=r.id, found=found, quote=quote if found else "", document=doc if found else 0))
    meta = {"provider": "consiva-ml", "model": reader.meta.get("version", "policy_reader"), "tokens_in": 0, "tokens_out": 0,
            "sentences_read": len(pieces), "best_scores": best_scores}
    return PolicyExtraction(results=results), meta


def make_extractor(docs: list[PolicyDocument], reqs: list[PolicyRequirement]):
    """An extractor with the cloud model's signature, `(system, user) -> (PolicyExtraction, meta)`, or None when no model is trained.
    The prompt is ignored: the reader works on the documents themselves."""
    reader = load_reader()
    if reader is None:
        return None

    async def extractor(system: str, user: str):
        return read(reader, docs, reqs)

    return extractor
