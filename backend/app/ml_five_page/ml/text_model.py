"""A small, dependency-free text classifier: one binary naive Bayes model per requirement, over words and word pairs.

Why this and not a large model: the question is narrow ("does this sentence state requirement X"), the examples are few (hundreds), the answer must be
the same on every run, and it must run on the worker's CPU in milliseconds with nothing to install. Saved as plain JSON, so a model is readable and diffable.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from pathlib import Path

_WORD = re.compile(r"[a-z0-9]+(?:'[a-z]+)?")
_STOP = frozenset("a an the of to and or in on for by with as at be is are was were this that these those it its we our us you your".split())


def features(text: str) -> set[str]:
    """Words (without the most common function words) and adjacent word pairs, present/absent. Presence suits short passages better than counts."""
    words = [w for w in _WORD.findall(text.lower()) if w not in _STOP]
    return set(words) | {f"{a}_{b}" for a, b in zip(words, words[1:])}


class BinaryNB:
    """Bernoulli-style naive Bayes for one requirement: positive = the passage states it."""

    def __init__(self, alpha: float = 1.0):
        self.alpha = alpha
        self.pos: Counter[str] = Counter()
        self.neg: Counter[str] = Counter()
        self.n_pos = 0
        self.n_neg = 0
        self.threshold = 0.5

    def fit(self, positives: list[str], negatives: list[str]) -> BinaryNB:
        for t in positives:
            self.pos.update(features(t))
        for t in negatives:
            self.neg.update(features(t))
        self.n_pos, self.n_neg = len(positives), len(negatives)
        return self

    def prob(self, text: str) -> float:
        """P(states the requirement | passage), from the features the passage has. Features never seen in training carry no weight."""
        if not self.n_pos or not self.n_neg:
            return 0.0
        a = self.alpha
        score = math.log(self.n_pos / self.n_neg)
        for f in features(text):
            cp, cn = self.pos.get(f, 0), self.neg.get(f, 0)
            if cp == 0 and cn == 0:
                continue
            score += math.log((cp + a) / (self.n_pos + 2 * a)) - math.log((cn + a) / (self.n_neg + 2 * a))
        return 1.0 / (1.0 + math.exp(-max(-50.0, min(50.0, score))))

    def to_dict(self) -> dict:
        return {"alpha": self.alpha, "pos": dict(self.pos), "neg": dict(self.neg), "n_pos": self.n_pos, "n_neg": self.n_neg, "threshold": self.threshold}

    @classmethod
    def from_dict(cls, d: dict) -> BinaryNB:
        m = cls(d.get("alpha", 1.0))
        m.pos, m.neg = Counter(d["pos"]), Counter(d["neg"])
        m.n_pos, m.n_neg, m.threshold = d["n_pos"], d["n_neg"], d.get("threshold", 0.5)
        return m


class BinaryLR:
    """Logistic regression for one requirement, trained by stochastic gradient descent with L2 and balanced class weights.

    Chosen over BinaryNB after the first leave-one-site-out run: naive Bayes over hundreds of rare words was confidently wrong (nearly every sentence
    scored above 0.9 for every requirement). Logistic regression weighs the words jointly, so its probabilities can be thresholded."""

    kind = "lr"

    def __init__(self, l2: float = 1e-3, epochs: int = 40, lr: float = 0.2, seed: int = 7):
        self.l2, self.epochs, self.lr, self.seed = l2, epochs, lr, seed
        self.w: dict[str, float] = {}
        self.b = 0.0
        self.n_pos = 0
        self.n_neg = 0
        self.threshold = 0.5

    def fit(self, positives: list[str], negatives: list[str]) -> BinaryLR:
        import random

        data = [(features(t), 1.0) for t in positives] + [(features(t), 0.0) for t in negatives]
        self.n_pos, self.n_neg = len(positives), len(negatives)
        if not self.n_pos or not self.n_neg:
            return self
        # balanced: each class contributes the same total weight
        cw = {1.0: len(data) / (2 * self.n_pos), 0.0: len(data) / (2 * self.n_neg)}
        rng = random.Random(self.seed)
        w: dict[str, float] = defaultdict(float)
        b = 0.0
        for epoch in range(self.epochs):
            rng.shuffle(data)
            step = self.lr / (1 + epoch * 0.1)
            for feats, y in data:
                z = b + sum(w[f] for f in feats)
                p = 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, z))))
                g = (p - y) * cw[y]
                b -= step * g
                for f in feats:
                    w[f] -= step * (g + self.l2 * w[f])
        self.w = {f: round(v, 5) for f, v in w.items() if abs(v) > 1e-4}
        self.b = b
        return self

    def prob(self, text: str) -> float:
        if not self.n_pos or not self.n_neg:
            return 0.0
        z = self.b + sum(self.w.get(f, 0.0) for f in features(text))
        return 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, z))))

    def to_dict(self) -> dict:
        return {"kind": "lr", "w": self.w, "b": self.b, "n_pos": self.n_pos, "n_neg": self.n_neg, "threshold": self.threshold,
                "l2": self.l2, "epochs": self.epochs, "lr": self.lr}

    @classmethod
    def from_dict(cls, d: dict) -> BinaryLR:
        m = cls(d.get("l2", 1e-3), d.get("epochs", 40), d.get("lr", 0.2))
        m.w, m.b, m.n_pos, m.n_neg, m.threshold = d["w"], d["b"], d["n_pos"], d["n_neg"], d.get("threshold", 0.5)
        return m


def model_from_dict(d: dict):
    return BinaryLR.from_dict(d) if d.get("kind") == "lr" else BinaryNB.from_dict(d)


class PolicyReader:
    """One binary model per requirement id."""

    def __init__(self, models: dict, meta: dict | None = None):
        self.models = models
        self.meta = meta or {}

    def scores(self, text: str) -> dict[str, float]:
        return {rid: m.prob(text) for rid, m in self.models.items()}

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"meta": self.meta, "models": {k: m.to_dict() for k, m in self.models.items()}}, ensure_ascii=False), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> PolicyReader:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls({k: model_from_dict(v) for k, v in d["models"].items()}, d.get("meta"))
