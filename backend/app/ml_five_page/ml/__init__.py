"""In-house ML for the ML Five-Page Scan: a model that reads the privacy policy in place of the cloud model.

What it replaces: the one model call in policy/analysis.py that, for each of the 20 policy requirements, returns found / an exact quote / the document
(PolicyExtraction). Everything after that call (quote verification, judging, the contact and period rules, the score) is unchanged, so the ML only has to
answer "which sentence of this policy states requirement X, if any".

Pieces:
  report_parser.py  reads the Consiva report PDFs: per requirement, the quoted passage or "not found" (the labels), from each report's policy checklist.
  dataset.py        builds ml_training_data/dataset/*.jsonl from the manifest (train/eval split by site, as in the manifest).
  text_model.py     a small dependency-free classifier (one-vs-rest naive Bayes over words and word pairs), saved as JSON.
  train.py          builds the dataset, trains, measures on the eval split, writes models/policy_reader.json and models/metrics.json.
  extractor.py      the trained model as a drop-in extractor: splits the policy into exact sentences and returns a PolicyExtraction.
  shadow.py         runs the ML next to the cloud model and logs where they agree, without changing any result.

Mode (environment variable ML_FIVE_PAGE_POLICY_MODE, read per scan):
  llm     (default) the cloud model only: the clone behaves exactly as the original agent.
  shadow  the cloud model decides; the ML also reads the policy and the comparison goes to logs/ml_shadow_policy.jsonl.
  ml      the ML decides; no cloud model call for the policy. Never stored in, or reused from, the shared policy-analysis cache.

The labels are earlier reports, i.e. the cloud model's own readings, not answers checked by a person: the model learns to agree with the cloud model,
including its mistakes. Agreement measured here is agreement, not accuracy.
"""
