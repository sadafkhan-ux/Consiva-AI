"""PII-aware scoring and correlation arithmetic. Pure functions.

signal score = anomaly strength x sensitivity x volume, on a 0..100 scale. A high rule on
a KYC table with 200k rows lands near 75; the same rule on a contact table near 30.
"""

from __future__ import annotations

import math
import statistics

from app.agents.breach.detection import vocab

STRENGTH = {"low": 0.25, "medium": 0.5, "high": 0.75, "critical": 1.0}


def volume_factor(people: int | None) -> float:
    """1.0 for one person (or unknown), up to 3.0 from about 10,000 people."""
    if not people or people <= 1:
        return 1.0
    return 1.0 + min(2.0, math.log10(people) / 2.0)


def estimate_people(rows: int | None, files: int | None) -> int | None:
    """Upper-bound estimate: one row is at most one person. Files give no count."""
    if rows:
        return int(rows)
    return None


def signal_score(strength: float, sensitivity: float, people: int | None) -> float:
    raw = max(0.0, min(1.0, strength)) * max(0.0, min(1.0, sensitivity)) * volume_factor(people)
    return round(min(100.0, raw / 3.0 * 100.0), 1)


def band(score: float) -> str:
    if score >= 70:
        return "critical"
    if score >= 45:
        return "high"
    if score >= 20:
        return "medium"
    return "low"


def incident_score(signal_scores: list[float], stages: set[str]) -> float:
    """Highest signal, multiplied up for a chain: each extra kill-chain stage adds 25%."""
    if not signal_scores:
        return 0.0
    chain = 1.0 + 0.25 * max(0, len(stages) - 1)
    return round(min(100.0, max(signal_scores) * chain), 1)


def incident_severity(score: float, has_canary: bool) -> str:
    return "critical" if has_canary else band(score)


def ordered_stages(stages) -> list[str]:
    return [s for s in vocab.STAGE_ORDER if s in set(stages)]


# ── Behaviour baselines ──────────────────────────────────────────────────────────

def zscore(history: list[float], current: float) -> float | None:
    """z-score of `current` against an hourly history. None when there is too little
    history to say anything (fewer than 24 hourly points)."""
    if len(history) < 24:
        return None
    mean = statistics.fmean(history)
    std = statistics.pstdev(history)
    return (current - mean) / max(std, 1.0)


def anomaly_strength(z: float) -> float:
    return max(0.0, min(1.0, z / 6.0))
