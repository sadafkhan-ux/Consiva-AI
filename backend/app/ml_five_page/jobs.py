"""The ML Five-Page Scan's background jobs: the original five-page jobs (app/jobs/worker.py, "scan", "consent_api_chain", "consent_webhook",
"analyze", "render_reports"), run against this agent's own copy of the code. The worker hands every mlfive_* job here."""

from __future__ import annotations

import uuid

from app.ml_five_page.services import analysis_service, consent_api_chain_service, report_cache_service, scan_service


async def run_mlfive_job(job_type: str, payload: dict) -> None:
    if job_type == "mlfive_scan":
        await scan_service.execute_scan_and_persist(uuid.UUID(payload["scan_id"]), payload["url"])
    elif job_type == "mlfive_consent_api_chain":
        await consent_api_chain_service.run(uuid.UUID(payload["scan_id"]), uuid.UUID(payload["org_id"]), uuid.UUID(payload["user_id"]))
    elif job_type == "mlfive_consent_webhook":
        await consent_api_chain_service.deliver_webhook(payload)
    elif job_type == "mlfive_analyze":
        await analysis_service.run_analysis(uuid.UUID(payload["agent_run_id"]), uuid.UUID(payload["scan_id"]), uuid.UUID(payload["org_id"]))
    elif job_type == "mlfive_render_reports":
        await report_cache_service.prewarm(uuid.UUID(payload["scan_id"]))
    else:
        raise ValueError(f"Unknown job_type: {job_type}")
