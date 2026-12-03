"""How the requester's data is used and who it is shared with (DPDP s.11(1)).

An access request is answered with more than the records: the person is entitled to a summary of
the processing activities, and to the identities of the Data Fiduciaries and Data Processors their
data was shared with, with a description of what was shared. The DSR search finds the records; the
organisation's Record of Processing Activities (Agent 2's ROPA) says why each table is processed
and who receives it. This module joins the two.

READ ONLY, APPROVED ONLY
-----------------------
The ROPA is read, never written. Only APPROVED records are used: a draft is the discovery engine's
proposal, not something the organisation has confirmed, and a person must not be told a guess as a
fact about their own data. A record found in a table no approved processing record covers is
reported as exactly that -- undocumented -- so a reviewer can fix the ROPA, and the letter says
the details were not available rather than inventing them.

MATCHING
--------
A ROPA record lists its data elements as "table.column" (schema-qualified or not) and names its
source. A DSR record (source, table) belongs to a processing activity when the activity's source
matches and one of its data elements is in that table.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.repositories import dsr_repository


def _table_of(element: str) -> str:
    """'public.customers.email' -> 'customers'; 'customers.email' -> 'customers'."""
    parts = [p for p in (element or "").split(".") if p]
    return parts[-2].lower() if len(parts) >= 2 else ""


def _payload(row) -> dict:
    return (getattr(row, "edited_payload", None) or getattr(row, "payload", None) or {})


def _latest_per_activity(rows) -> list:
    """One record per (source, activity): the highest approved version."""
    best: dict[tuple[str, str], object] = {}
    for row in rows:
        key = (row.source_name, row.processing_activity)
        if key not in best or (row.version or 0) > (best[key].version or 0):
            best[key] = row
    return list(best.values())


def _known(value) -> str | None:
    text = (value or "").strip() if isinstance(value, str) else ""
    return None if not text or text.lower() == "unknown" else text


def build_context(evidence, ropa_rows) -> dict:
    """{"activities": [...], "undocumented": [(source, table), ...]} for the tables the requester's
    records were found in. Pure: no database."""
    found = sorted({(e.source_name, (e.table_name or "").lower()) for e in evidence})
    activities: list[dict] = []
    covered: set[tuple[str, str]] = set()
    for row in _latest_per_activity(ropa_rows):
        payload = _payload(row)
        tables = {_table_of(el) for el in payload.get("data_elements") or []}
        hits = sorted(t for (src, t) in found if src == row.source_name and t in tables)
        if not hits:
            continue
        covered |= {(row.source_name, t) for t in hits}
        processors = []
        for p in payload.get("processors") or []:
            name = _known(p.get("name"))
            if not name:
                continue
            processors.append({
                "name": name,
                "role": _known(p.get("role")),
                "purpose": _known(p.get("purpose")),
                "data_shared": list(p.get("data_shared") or []),
                "location": _known(p.get("location")),
            })
        recipients = sorted({r for r in (payload.get("recipients") or []) if _known(r)} - {p["name"] for p in processors})
        activities.append({
            "processing_activity": row.processing_activity,
            "source": row.source_name,
            "tables": hits,
            "purpose": _known(payload.get("purpose")),
            # Records from the Consiva platform say whether a reviewer confirmed the purpose or
            # the classifier only proposed it; any other approved record is confirmed.
            "purpose_status": payload.get("purpose_status") or "confirmed",
            "personal_data_categories": list(payload.get("personal_data_categories") or []),
            "retention": _known(payload.get("retention")),
            "processors": processors,
            "other_recipients": recipients,
            "ropa_record_id": str(row.id),
            "ropa_version": row.version,
        })
    undocumented = [pair for pair in found if pair not in covered]
    return {"activities": activities, "undocumented": undocumented}


async def context_for_case(db: AsyncSession, request, evidence) -> dict:
    sources = sorted({e.source_name for e in evidence})
    rows = await dsr_repository.list_approved_ropa_records(db, request.org_id, sources)
    return build_context(evidence, rows)


def facts(context: dict) -> list[dict]:
    """The grounded facts a letter's processing section is built from."""
    out = []
    for activity in context["activities"]:
        out.append({
            "type": "processing",
            "processing_activity": activity["processing_activity"],
            "source": activity["source"],
            "tables": activity["tables"],
            "purpose": activity["purpose"],
            "purpose_status": activity.get("purpose_status", "confirmed"),
            "recipients": [p["name"] for p in activity["processors"]] + activity["other_recipients"],
            "ropa_record_id": activity["ropa_record_id"],
            "ropa_version": activity["ropa_version"],
        })
    for source, table in context["undocumented"]:
        out.append({"type": "processing_undocumented", "source": source, "table": table})
    return out


def letter_lines(context: dict) -> list[str]:
    """The section of an access letter that says how the data is used and who receives it."""
    lines: list[str] = []
    if context["activities"]:
        lines.append("")
        lines.append("How we use this data, and who we share it with:")
        for activity in context["activities"]:
            lines.append(f"  - {activity['processing_activity']} ({', '.join(activity['tables'])})")
            purpose = activity["purpose"] or "not recorded"
            if activity.get("purpose_status") == "proposed" and activity["purpose"]:
                purpose += " (our assessment; not yet confirmed by our review)"
            lines.append(f"      Purpose: {purpose}")
            if activity["personal_data_categories"]:
                lines.append(f"      Kinds of data: {', '.join(activity['personal_data_categories'])}")
            if activity["retention"]:
                lines.append(f"      How long we keep it: {activity['retention']}")
            if activity["processors"] or activity["other_recipients"]:
                lines.append("      Shared with:")
                for p in activity["processors"]:
                    detail = ", ".join(x for x in (
                        p["role"], p["purpose"] and f"for {p['purpose']}",
                        p["data_shared"] and f"data shared: {', '.join(p['data_shared'])}",
                        p["location"] and f"located in {p['location']}",
                    ) if x)
                    lines.append(f"        * {p['name']}" + (f" ({detail})" if detail else ""))
                for name in activity["other_recipients"]:
                    lines.append(f"        * {name}")
            else:
                lines.append("      Shared with: no other organisation is recorded for this activity.")
    if context["undocumented"]:
        lines.append("")
        lines.append(
            "For data held in "
            + ", ".join(f"{s}/{t}" for s, t in context["undocumented"])
            + ", our records did not yet describe how it is used or who receives it when this "
            "response was prepared. Contact us and we will tell you."
        )
    return lines
