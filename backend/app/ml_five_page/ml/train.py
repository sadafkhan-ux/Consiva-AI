"""Trains the policy reader, every requirement, from the report PDFs and the scan database export.

    python -m app.ml_five_page.ml.train --data ../ml_training_data

Data:
  positives   quotes from the report PDFs (dataset.py) and from the database export (db_export/policy_readings.jsonl), one per (requirement, site, quote)
  negatives   for requirement X: the quotes of every other requirement, plus the policy sentences that state no requirement (database export only)

Measurement: leave-one-site-out. For each site with labels, the model is trained on all OTHER sites and scored on that site's quotes and sentences;
the predictions of every fold are pooled. A requirement's threshold is chosen on those pooled, never-seen-in-training predictions (best recall at
precision >= MIN_PRECISION). The final model is then trained on every site with those thresholds.

Requirements with no example at all are answered by a fixed, written rule (extractor.RULES), marked as such in the model and the metrics.
What is measured is agreement with the cloud model's past readings, not accuracy checked by a person.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

from app.ml_five_page.ml import dataset
from app.ml_five_page.ml.text_model import BinaryLR, PolicyReader
from app.ml_five_page.policy.requirements import REQUIREMENTS

MODEL_DIR = Path(__file__).resolve().parent / "models"
MODEL_PATH = MODEL_DIR / "policy_reader.json"
METRICS_PATH = MODEL_DIR / "metrics.json"
DEFAULT_THRESHOLD = 0.7          # where the held-out predictions are too few to choose one
MIN_HELD_OUT_POSITIVES = 3
MIN_PRECISION = 0.8


def _norm(t: str) -> str:
    return " ".join(t.lower().split())


def _fit(rid: str, quotes: list[dict], background: list[dict]) -> BinaryLR:
    pos = [q["quote"] for q in quotes if q["requirement"] == rid]
    pos_norm = {_norm(t) for t in pos}
    neg = [q["quote"] for q in quotes if q["requirement"] != rid and _norm(q["quote"]) not in pos_norm]
    neg += [b["text"] for b in background]
    return BinaryLR().fit(pos, neg)


def _prf(tp: int, fp: int, fn: int) -> dict:
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    return {"precision": round(p, 3), "recall": round(r, 3), "f1": round(2 * p * r / (p + r), 3) if p + r else 0.0, "tp": tp, "fp": fp, "fn": fn}


def _choose_threshold(scored: list[tuple[float, bool]]) -> float | None:
    best = None
    for t in sorted({round(s, 3) for s, _ in scored if s >= 0.5} | {0.5, 0.6, 0.7, 0.8, 0.9}):
        tp = sum(1 for s, y in scored if s >= t and y)
        fp = sum(1 for s, y in scored if s >= t and not y)
        if tp and tp / (tp + fp) >= MIN_PRECISION:
            best = t if best is None else min(best, t)
    return best


def train(data_dir: Path) -> dict:
    data_dir = Path(data_dir)
    built = dataset.build(data_dir)
    pdf_quotes = dataset.load_quotes(data_dir)
    db_quotes, background = dataset.load_db_readings(data_dir)

    seen, quotes = set(), []
    for q in [*pdf_quotes, *db_quotes]:
        key = (q["requirement"], q["site"], _norm(q["quote"]))
        if key not in seen:
            seen.add(key)
            quotes.append(q)
    sites = sorted({q["site"] for q in quotes} | {b["site"] for b in background})
    learned = [r.id for r in REQUIREMENTS if any(q["requirement"] == r.id for q in quotes)]
    rule_only = [r.id for r in REQUIREMENTS if r.id not in learned]

    # 1. Leave one site out: score each site's passages with a model that never saw that site.
    pooled: dict[str, list[tuple[float, bool]]] = defaultdict(list)
    top1 = {"correct": 0, "total": 0}
    per_site = {}
    for site in sites:
        tr_q = [q for q in quotes if q["site"] != site]
        tr_b = [b for b in background if b["site"] != site]
        te_q = [q for q in quotes if q["site"] == site]
        te_b = [b for b in background if b["site"] == site]
        if not te_q and not te_b:
            continue
        models = {rid: _fit(rid, tr_q, tr_b) for rid in learned}
        models = {rid: m for rid, m in models.items() if m.n_pos}
        site_hits = 0
        for q in te_q:
            sc = {rid: m.prob(q["quote"]) for rid, m in models.items()}
            for rid in models:
                pooled[rid].append((sc[rid], q["requirement"] == rid))
            if sc and q["requirement"] in models:
                top1["total"] += 1
                if max(sc, key=sc.get) == q["requirement"]:
                    top1["correct"] += 1
                    site_hits += 1
        for b in te_b:
            for rid, m in models.items():
                pooled[rid].append((m.prob(b["text"]), False))
        per_site[site] = {"held_out_quotes": len(te_q), "held_out_other_sentences": len(te_b), "top1_correct": site_hits}

    per_req, thresholds = {}, {}
    for r in REQUIREMENTS:
        rid = r.id
        if rid in rule_only:
            per_req[rid] = {"method": "rule (no training example)", "examples": 0}
            continue
        scored = pooled.get(rid, [])
        n_pos = sum(1 for _, y in scored if y)
        chosen = _choose_threshold(scored) if n_pos >= MIN_HELD_OUT_POSITIVES else None
        thresholds[rid] = chosen if chosen is not None else DEFAULT_THRESHOLD
        t = thresholds[rid]
        per_req[rid] = {
            "method": "learned",
            "examples": sum(1 for q in quotes if q["requirement"] == rid),
            "sites_with_examples": len({q["site"] for q in quotes if q["requirement"] == rid}),
            "held_out_positives": n_pos,
            "threshold": t,
            "threshold_source": "held-out sites" if chosen is not None else "default (held-out precision never reached the bar)",
            **_prf(sum(1 for s, y in scored if s >= t and y), sum(1 for s, y in scored if s >= t and not y), sum(1 for s, y in scored if s < t and y)),
        }

    # 2. Final model on every site.
    final = {}
    for rid in learned:
        m = _fit(rid, quotes, background)
        m.threshold = thresholds[rid]
        final[rid] = m
    data_hash = hashlib.sha256(json.dumps(sorted((q["requirement"], q["quote"]) for q in quotes)).encode()).hexdigest()[:16]
    version = f"policy_reader-{datetime.now(UTC).strftime('%Y%m%d%H%M')}-{data_hash[:8]}"
    meta = {"version": version, "trained_at": datetime.now(UTC).isoformat(), "data_hash": data_hash,
            "quotes": len(quotes), "quotes_from_reports": len(pdf_quotes), "quotes_from_database": len(db_quotes),
            "other_sentences": len(background), **{f"pdf_{k}": v for k, v in built.items()}, "sites": sites, "learned": learned, "rule_only": rule_only,
            "labels_note": "Labels are the cloud model's earlier readings (reports and stored analyses), not answers checked by a person."}
    PolicyReader(final, meta).save(MODEL_PATH)

    metrics = {"meta": meta, "evaluation": "leave-one-site-out",
               "held_out_top1_agreement": round(top1["correct"] / top1["total"], 3) if top1["total"] else None,
               "held_out_quotes": top1["total"], "per_site": per_site, "per_requirement": per_req}
    METRICS_PATH.write_text(json.dumps(metrics, indent=1), encoding="utf-8")
    return metrics


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data", default=str(Path(__file__).resolve().parents[4] / "ml_training_data"), help="the ml_training_data folder")
    args = ap.parse_args()
    m = train(Path(args.data))
    print(json.dumps({"version": m["meta"]["version"], "quotes": m["meta"]["quotes"], "other_sentences": m["meta"]["other_sentences"],
                      "sites": len(m["meta"]["sites"]), "held_out_top1_agreement": m["held_out_top1_agreement"],
                      "rule_only": m["meta"]["rule_only"]}, indent=1))
    print(f"model: {MODEL_PATH}\nmetrics: {METRICS_PATH}")


if __name__ == "__main__":
    main()
