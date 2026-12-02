"""The ML Five-Page Scan's API: the original 5-page routes, copied, under their own paths:
  /api/v1/ml-five-page/scans      (console API, original /api/v1/consent/scans)
  /api/v1/ml-five-page-agent      (integration API, original /api/v1/consent-agent)
As in the original, the findings routes (api/v1/routes/consent_findings.py) are served through the integration API, not registered on their own.
"""

from fastapi import APIRouter

from app.ml_five_page.api.v1.routes import consent_agent, consent_scans

router = APIRouter()
router.include_router(consent_scans.router)
router.include_router(consent_agent.router)
