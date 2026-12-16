# Audit documentation

Every audit, formal review, legal-verification, gap-analysis, or sign-off artifact produced for this project lives here, gathered from across the repo on 2026-12-16 so they stop being scattered through `docs/` alongside ordinary reference material. Nothing here was rewritten — files were moved with their git history intact (`git mv`), and one new report was added.

| File | What it is | Originally added |
|---|---|---|
| [AGENT_AUDIT_2026-12-16.md](AGENT_AUDIT_2026-12-16.md) | Full agent inventory + dead-code/duplication audit (this pass) | 2026-12-16 |
| [CODE_AUDIT_2026-10-26.md](CODE_AUDIT_2026-10-26.md) | 10-reviewer line-by-line code audit, Fixed/Open findings table | moved from `docs/` |
| [Consent_Agent_Deep_Review.md](Consent_Agent_Deep_Review.md) | Deep validation review of the Consent Agent (2026-08-31) | moved from `docs/` |
| [GR24_SIGNOFF_PACK.md](GR24_SIGNOFF_PACK.md) | Scoring changes awaiting named legal sign-off (Functional Scope GR-24) | moved from `docs/` |
| [PRIVACY_CHECKPOINT_LEGAL_REVIEW.md](PRIVACY_CHECKPOINT_LEGAL_REVIEW.md) | Legal review of the ten privacy checkpoints against DPDP Act/Rules (2026-11-04) | moved from `docs/` |
| [SCANNER_FUNCTIONAL_SCOPE_GAP_ANALYSIS.md](SCANNER_FUNCTIONAL_SCOPE_GAP_ANALYSIS.md) | Gap analysis: Functional Scope v1.0 spec vs. code (2026-11-05) | moved from `docs/` |
| [SCANNER_REQUIREMENTS_TRACEABILITY.md](SCANNER_REQUIREMENTS_TRACEABILITY.md) | Traceability matrix: spec requirement IDs vs. implementation status | moved from `docs/` |
| [development-reports/development-report-2026-11-03-17-07-23.md](development-reports/development-report-2026-11-03-17-07-23.md) | "Phase 1: repository audit" — executive summary, feature-completion status | moved from `docs/development-reports/` |
| [development-reports/development-report-2026-11-03-17-44-14.md](development-reports/development-report-2026-11-03-17-44-14.md) | Companion development/tracking report, same session | moved from `docs/development-reports/` |
| [Consiva_AI2_Validation_Report.docx](Consiva_AI2_Validation_Report.docx) | Original validation report that `Consent_Agent_Deep_Review.md` builds on | moved from repo root |

## Left in `docs/` (not moved)

- `docs/DPDP_PARAMETER_LEGAL_VERIFICATION.md` — a formal legal-verification artifact, but actively relied on as a live source of truth for scoring's legal basis, not purely historical. Flagged in the 2026-12-16 audit for an owner decision on whether to move it later.
- `docs/development-logs/*.md` — routine per-session development logs, not findings documents.
- `Enterprise_DPDP_Rules_Acts_Parameters.docx`, `Enterprise_DPDP_Rules_Acts_Parameters_FULL.docx` (repo root) — read as reference/parameter documents, not reviews; not opened/verified in the 2026-12-16 pass.

## Convention going forward

New audit, review, or sign-off documents should be added directly under `docs/audit/` (or `docs/audit/development-reports/` for dated session-audit reports) rather than the general `docs/` folder, so this stays the single place to look.
