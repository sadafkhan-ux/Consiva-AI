"""Shadow mode: the ML reads the same policy as the cloud model, and the comparison is logged. The result the scan shows is always the cloud model's.

One JSON line per scan in backend/logs/ml_shadow_policy.jsonl: per requirement, found by each, the two quotes, and whether they point at the same passage.
This is the evidence for switching a requirement to the ML: many scans, unseen sites, high agreement, and the disagreements looked at by a person.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path

from app.ml_five_page.ml import extractor as ml_extractor
from app.ml_five_page.policy.analysis import PolicyDocument, PolicyExtraction, normalise
from app.ml_five_page.policy.requirements import PolicyRequirement

logger = logging.getLogger(__name__)
LOG_PATH = Path(__file__).resolve().parents[3] / "logs" / "ml_shadow_policy.jsonl"


def _same_passage(a: str, b: str) -> bool:
    na, nb = normalise(a), normalise(b)
    return bool(na and nb) and (na in nb or nb in na)


def compare(scan_id: str, llm: PolicyExtraction, docs: list[PolicyDocument], reqs: list[PolicyRequirement]) -> dict | None:
    """Runs the ML on the documents and logs the comparison. Never raises; returns the logged row (None when no model is trained or on error)."""
    try:
        reader = ml_extractor.load_reader()
        if reader is None:
            return None
        ml, meta = ml_extractor.read(reader, docs, reqs)
        by_llm = {r.id: r for r in llm.results}
        rows, agree = [], 0
        for m in ml.results:
            l = by_llm.get(m.id)
            l_found = bool(l and l.found and l.quote)
            same = l_found == m.found and (not m.found or _same_passage(l.quote, m.quote))
            agree += same
            rows.append({"id": m.id, "llm_found": l_found, "ml_found": m.found, "agree": same, "ml_score": meta["best_scores"].get(m.id),
                         "llm_quote": (l.quote if l_found else "")[:300], "ml_quote": m.quote[:300]})
        row = {"at": datetime.now(UTC).isoformat(), "scan_id": scan_id, "model": meta["model"], "documents": [d.url for d in docs],
               "agreement": round(agree / len(rows), 3) if rows else None, "requirements": rows}
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        logger.info("ML shadow for %s: %s of requirements agree with the cloud model", scan_id, row["agreement"])
        return row
    except Exception:
        logger.warning("ML shadow comparison failed for %s", scan_id, exc_info=True)
        return None
