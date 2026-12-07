"""Where personal data lives, and how sensitive it is.

Source of truth: the ROPA schema baselines -- the same inventory Agent 4 already uses
to scope a breach (investigation_service.derive_affected_data). Using one inventory for
both agents means they cannot disagree about which personal data a table holds.

If the inventory cannot be read, detection carries on with what it has; it never pauses
for another agent.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.ropa.rules import personal_data_rules as pdr

logger = logging.getLogger(__name__)

# 0..1. Government ID / financial / health / credentials high, contact low.
SENSITIVITY = {
    pdr.CATEGORY_GOVERNMENT_ID: 1.0,
    pdr.CATEGORY_FINANCIAL: 1.0,
    pdr.CATEGORY_HEALTH: 1.0,
    pdr.CATEGORY_CREDENTIAL: 1.0,
    pdr.CATEGORY_IDENTITY: 0.6,
    pdr.CATEGORY_LOCATION: 0.5,
    pdr.CATEGORY_FREE_TEXT: 0.5,
    pdr.CATEGORY_CONTACT: 0.4,
    pdr.CATEGORY_EMPLOYMENT: 0.4,
    pdr.CATEGORY_BEHAVIOURAL: 0.4,
    pdr.CATEGORY_ONLINE_ID: 0.3,
    pdr.CATEGORY_PROFESSIONAL: 0.3,
}
NON_PII_SENSITIVITY = 0.1


def sensitivity(categories) -> float:
    cats = list(categories or [])
    if not cats:
        return NON_PII_SENSITIVITY
    return max(SENSITIVITY.get(c, 0.5) for c in cats)


def _table_key(ref: str | None) -> str:
    """'public.Customers' and 'customers' are the same table for matching."""
    return (ref or "").strip().strip('"').split(".")[-1].lower()


@dataclass
class PiiInventory:
    tables: dict[str, set[str]] = field(default_factory=dict)   # table -> categories

    def categories_for(self, object_kind: str | None, ref: str | None,
                       file_categories: list[str] | None = None) -> list[str]:
        if object_kind == "file":
            return sorted({c for c in (file_categories or []) if c in pdr.PERSONAL_CATEGORIES})
        if object_kind in (None, "table", "report"):
            return sorted(self.tables.get(_table_key(ref), set()))
        return []

    @classmethod
    def from_snapshots(cls, snapshots: list[dict]) -> PiiInventory:
        inv = cls()
        for snap in snapshots:
            try:
                columns = snap.get("columns") or {}
                stored = snap.get("classifications") or {}
                for qualified in columns:
                    table, _, column = str(qualified).partition(".")
                    if not table or not column:
                        continue
                    category = stored.get(qualified)
                    if category is None:
                        verdict = pdr.classify_column(column, table_name=table)
                        category = verdict.category if verdict.is_personal_data else None
                    if category and pdr.is_personal_category(category):
                        inv.tables.setdefault(_table_key(table), set()).add(category)
            except (AttributeError, TypeError):
                logger.debug("unreadable ROPA snapshot skipped for the detection inventory")
        return inv


async def load(db: AsyncSession, org_id: uuid.UUID) -> PiiInventory:
    from app.db.models import RopaSchemaBaseline

    try:
        rows = (await db.execute(
            select(RopaSchemaBaseline.schema_snapshot).where(
                RopaSchemaBaseline.org_id == org_id, RopaSchemaBaseline.is_current.is_(True))
        )).scalars().all()
    except Exception:  # noqa: BLE001 -- detection never stops for the inventory
        logger.warning("ROPA inventory unavailable; detecting without it", exc_info=True)
        return PiiInventory()
    return PiiInventory.from_snapshots([r for r in rows if isinstance(r, dict)])
