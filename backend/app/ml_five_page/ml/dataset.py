"""Builds the training data from ml_training_data/ (the report PDFs and manifest.csv).

Output, in <data>/dataset/:
  reports.jsonl   one row per report that carried a policy checklist: site, split, which requirements were quoted / not found
  quotes.jsonl    one row per distinct (requirement, quote): the positive examples, with the site and split they came from

A quote seen in several reports of the same site is kept once: the many rescans of one site must not outweigh every other site.
Only the five_page reports are used (the 5-page agent's own reading); enterprise and third-party reports have other formats.
"""

from __future__ import annotations

import csv
import json
import logging
from pathlib import Path

from app.ml_five_page.ml.report_parser import parse_pdf

logger = logging.getLogger(__name__)


def build(data_dir: Path) -> dict:
    data_dir = Path(data_dir)
    rows = list(csv.DictReader(open(data_dir / "manifest.csv", encoding="utf-8")))
    out_dir = data_dir / "dataset"
    out_dir.mkdir(parents=True, exist_ok=True)

    reports, quotes, seen = [], [], set()
    skipped = 0
    for r in rows:
        if r["category"] != "five_page":
            continue
        try:
            labels = parse_pdf(data_dir / r["file"])
        except Exception as exc:  # an unreadable PDF is reported and skipped
            logger.warning("Could not read %s: %s", r["file"], exc)
            skipped += 1
            continue
        if not labels.has_labels:
            skipped += 1
            continue
        reports.append({"file": r["file"], "site": r["site"], "scan_date": r["scan_date"], "split": r["split"],
                        "quoted": sorted(labels.quoted), "not_found": sorted(labels.not_found)})
        for rid, items in labels.quoted.items():
            for quote, url in items:
                key = (rid, r["site"], " ".join(quote.lower().split()))
                if key in seen:
                    continue
                seen.add(key)
                quotes.append({"requirement": rid, "quote": quote, "source_url": url, "site": r["site"], "split": r["split"], "file": r["file"]})

    with open(out_dir / "reports.jsonl", "w", encoding="utf-8") as f:
        for x in reports:
            f.write(json.dumps(x, ensure_ascii=False) + "\n")
    with open(out_dir / "quotes.jsonl", "w", encoding="utf-8") as f:
        for x in quotes:
            f.write(json.dumps(x, ensure_ascii=False) + "\n")
    return {"reports_with_labels": len(reports), "reports_without_checklist": skipped, "distinct_quotes": len(quotes),
            "sites": len({x["site"] for x in reports})}


def load_db_readings(data_dir: Path) -> tuple[list[dict], list[dict]]:
    """Policy readings exported from the scan database (<data>/db_export/policy_readings.jsonl: the policy text the scan read, and the cloud model's
    per-requirement reading of it). Returns (quotes, background): quotes in the quotes.jsonl shape; background = every other sentence of those
    policies, which states none of the quoted requirements -- the negative examples the report PDFs cannot give."""
    from urllib.parse import urlparse

    from app.ml_five_page.ml.extractor import sentences
    from app.ml_five_page.policy.analysis import normalise

    path = Path(data_dir) / "db_export" / "policy_readings.jsonl"
    if not path.is_file():
        return [], []
    quotes, background, seen_q, seen_b = [], [], set(), set()
    for line in open(path, encoding="utf-8"):
        if not line.strip():
            continue
        d = json.loads(line)
        site = (urlparse(d.get("url") or "").hostname or "").removeprefix("www.")
        reqs = d.get("requirements") or []
        quoted = [(r["id"], r["quote"]) for r in reqs if r.get("quote") and r.get("status") in ("verified", "partial")]
        for rid, q in quoted:
            key = (rid, site, " ".join(q.lower().split()))
            if key not in seen_q:
                seen_q.add(key)
                quotes.append({"requirement": rid, "quote": q, "source_url": "", "site": site, "split": "train", "file": "db_export"})
        nq = [normalise(q) for _, q in quoted]
        for doc in d.get("documents") or []:
            for s in sentences(doc.get("text") or ""):
                ns = normalise(s)
                if any(ns in x or x in ns for x in nq) or (site, ns) in seen_b:
                    continue
                seen_b.add((site, ns))
                background.append({"text": s, "site": site})
    return quotes, background


def load_quotes(data_dir: Path) -> list[dict]:
    with open(Path(data_dir) / "dataset" / "quotes.jsonl", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def load_reports(data_dir: Path) -> list[dict]:
    with open(Path(data_dir) / "dataset" / "reports.jsonl", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]
