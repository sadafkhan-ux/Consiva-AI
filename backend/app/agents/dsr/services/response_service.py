"""Building the response the requester receives (prompt §18, §19, §26, §27).

GROUNDING
---------
Every factual sentence is assembled from `dsr_evidence` and `dsr_executions` rows.
The LLM is not in this path at all by default: the prose here is deterministic,
because a response that disagrees with the evidence beneath it is worse than a
plainly-worded one that does not.

`grounded_facts` is the machine-checkable list the prose was built from. It is
stored alongside the body so a reviewer can check every claim against a row, and so
a future LLM-drafted variant can be validated against it rather than trusted.

WHAT A RESPONSE MUST SAY
------------------------
Not just what was done -- what was NOT done, and why (§47). A deletion that removed
four records and kept one under a retention rule produces a response that says so.
A search where one source was unreachable says that too, because "we found no data"
and "we could not check one of our systems" are different answers and only one of
them is true.
"""

from __future__ import annotations

import uuid
from collections import Counter

from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.dsr.errors import CaseNotReadyError, IdentityRequiredError
from app.agents.dsr.rules import constraints as rules
from app.agents.dsr.schemas import case
from app.agents.dsr.schemas.evidence_push import UNCONFIRMED_MATCHES
from app.agents.dsr.services import (
    identity_service,
    processing_context_service,
    processor_coordination_service,
)
from app.db.models import DsrRequest, DsrResponse
from app.db.repositories import dsr_repository
from app.services import audit_service

# A search run in one of these states finished and says something true about the source. A run
# that is pending, running or failed says nothing about whether data is held.
SEARCH_FINISHED_STATUSES = frozenset({"completed", "no_match", "multiple_matches"})

# Requests answered by telling the person what is held (and, by s.11(1), how it is used and who
# receives it).
DISCLOSING_TYPES = frozenset({case.ACCESS, case.EXPORT, case.INFORMATION})


async def assert_ready_to_draft(db: AsyncSession, request: DsrRequest) -> None:
    """Refuse to draft a letter that would make a claim nothing established.

    The letter says what was searched and what was found. With no verified requester there
    was no search, and with no finished search "we found no record" is a statement about a
    search that never happened -- a false answer to someone exercising a right. So both are
    required first. A complaint is the exception: nothing is searched for it, and its letter
    says so instead of reporting a search.
    """
    if request.request_type == case.GRIEVANCE:
        # Always draftable: before a person records the outcome the letter is an acknowledgement,
        # after it (POST /requests/{id}/resolve) the letter reports the outcome.
        return
    verification = await dsr_repository.get_latest_identity_verification(db, request.id, request.org_id)
    if not identity_service.is_satisfied(verification):
        raise IdentityRequiredError(
            f"Case {request.reference} has not had the requester's identity verified, so no "
            "search has been run and a response cannot say what was or was not found. "
            "Verify the requester, run the search, then draft the response."
        )
    # A representative's letter discloses the principal's data, so their authority must be verified.
    identity_service.assert_authority_satisfied(request)
    if request.request_type == case.NOMINATION:
        # Nothing is searched for a nomination; the letter reports the nomination recorded.
        if await dsr_repository.get_nomination_for_request(db, request.id, request.org_id) is None:
            raise CaseNotReadyError(
                f"Case {request.reference} is a nomination that has not been registered or revoked "
                "yet. Record it (POST /requests/{id}/nomination) before drafting the response."
            )
        return
    runs = await dsr_repository.list_search_runs(db, request.id, request.org_id)
    if not any(r.status in SEARCH_FINISHED_STATUSES for r in runs):
        if not runs:
            raise CaseNotReadyError(
                f"No search has been run for case {request.reference}, so a response cannot say "
                "what was or was not found. Run the search first."
            )
        raise CaseNotReadyError(
            f"The search for case {request.reference} did not complete, so a response cannot say "
            "what was or was not found. Retry the search first."
        )


async def build_response(
    db: AsyncSession,
    request: DsrRequest,
    *,
    actor_user_id: uuid.UUID | None = None,
) -> DsrResponse:
    """Assemble the response from what the case actually established."""
    evidence = await dsr_repository.list_evidence(db, request.id, request.org_id)
    runs = await dsr_repository.list_search_runs(db, request.id, request.org_id)
    executions = await dsr_repository.list_executions(db, request.id, request.org_id)
    plan = await dsr_repository.get_current_plan(db, request.id, request.org_id)
    actions = (
        await dsr_repository.list_actions(db, plan.id, request.org_id) if plan else []
    )
    # A record found by one identifier only, or with a disagreeing one, whose action a reviewer
    # rejected is taken as someone else's: the letter neither counts nor describes it, and it
    # is not reported as "reviewed and not changed" either (that would still say it exists).
    others = _rejected_unconfirmed(evidence, actions)
    if others:
        evidence = [e for e in evidence if e.id not in others]
        actions = [a for a in actions if a.evidence_id not in others]

    nomination = (
        await dsr_repository.get_nomination_for_request(db, request.id, request.org_id)
        if request.request_type == case.NOMINATION else None
    )
    # s.11(1): an access answer says how the data is used and who receives it, from the
    # organisation's approved processing records (Agent 2's ROPA, read only).
    processing = (
        await processing_context_service.context_for_case(db, request, evidence)
        if evidence and request.request_type in DISCLOSING_TYPES else None
    )
    # An erasure or correction passed on to the processors who received the data (migration 0067).
    processor_tasks = (
        await processor_coordination_service.generate_tasks(db, request, actor_user_id=actor_user_id)
        if request.request_type in case.MUTATING_TYPES else []
    )
    facts = _collect_facts(evidence, runs, executions, actions)
    facts.extend(_case_facts(request, nomination))
    if processing is not None:
        facts.extend(processing_context_service.facts(processing))
    facts.extend(processor_coordination_service.facts(processor_tasks))
    body = _compose(
        request, evidence, runs, executions, actions, nomination=nomination, processing=processing,
        processor_tasks=processor_tasks,
    )

    version = await dsr_repository.next_response_version(db, request.id, request.org_id)
    response = await dsr_repository.create_response(
        db,
        org_id=request.org_id,
        request_id=request.id,
        version=version,
        body_text=body,
        grounded_facts=facts,
        drafted_by_model=None,  # deterministic; no model in this path
    )
    await audit_service.record(
        db,
        org_id=request.org_id,
        actor_user_id=actor_user_id,
        action=case.AUDIT_RESPONSE_GENERATED,
        entity_type=case.AUDIT_ENTITY,
        entity_id=request.id,
        after={
            "response_id": str(response.id), "version": version,
            "fact_count": len(facts), "drafted_by_model": None,
        },
    )
    return response


def _rejected_unconfirmed(evidence, actions) -> set:
    """Evidence ids of unconfirmed matches (single identifier / conflicting) whose action a
    reviewer rejected: not the requester's records."""
    rejected = {a.evidence_id for a in actions if a.status == "rejected"}
    return {
        e.id for e in evidence
        if e.id in rejected and getattr(e, "match_type", None) in UNCONFIRMED_MATCHES
    }


def _collect_facts(evidence, runs, executions, actions) -> list[dict]:
    """The machine-checkable claims. Every entry names the row it came from, so a
    reviewer can verify the response against the database rather than against a
    narrative."""
    facts: list[dict] = []
    for run in runs:
        facts.append({
            "type": "search",
            "source": run.source_name,
            "status": run.status,
            "matches": run.match_count,
            "tables_searched": list(run.tables_searched or []),
            "error_code": run.error_code,
            "search_run_id": str(run.id),
        })
    for item in evidence:
        facts.append({
            "type": "record_found",
            "source": item.source_name,
            "table": item.table_name,
            "matched_on": item.matched_column,
            "match_type": item.match_type,
            "fields_disclosed": sorted(item.record_snapshot or {}),
            "evidence_id": str(item.id),
        })
    for action in actions:
        if action.status == "blocked":
            facts.append({
                "type": "action_blocked",
                "source": action.source_name,
                "table": action.table_name,
                "operation": action.operation,
                # Both, deliberately: grounded_facts is the reviewer's audit view of
                # what the response was built from, so it keeps the internal reason
                # alongside the sentence the requester actually saw.
                "reason": action.blocked_reason,
                "requester_explanation": getattr(action, "requester_explanation", None),
                "action_id": str(action.id),
            })
    for execution in executions:
        facts.append({
            "type": "action_executed",
            "status": execution.status,
            "verified": execution.verification_status == "passed",
            "rows_affected": execution.rows_affected,
            "error_code": execution.error_code,
            "execution_id": str(execution.id),
            "action_id": str(execution.action_id),
        })
    return facts


_ROLE_WORDS = {
    case.ROLE_NOMINEE: "nominee",
    case.ROLE_GUARDIAN: "parent or lawful guardian",
    case.ROLE_AUTHORISED_AGENT: "authorised representative",
}


def _case_facts(request: DsrRequest, nomination) -> list[dict]:
    """The facts that come from the case itself rather than from a search: who it was answered
    to, a person's recorded outcome, and the nomination registered or revoked."""
    facts: list[dict] = []
    role = getattr(request, "requester_role", None) or case.ROLE_SELF
    if role != case.ROLE_SELF:
        facts.append({
            "type": "representative",
            "role": role,
            "authority_status": getattr(request, "authority_status", None),
            "authority_method": getattr(request, "authority_method", None),
        })
    if (getattr(request, "resolution_note", None) or "").strip():
        facts.append({"type": "resolution", "note": request.resolution_note.strip()})
    if nomination is not None:
        facts.append({
            "type": "nomination",
            "status": nomination.status,
            "nominee_name": nomination.nominee_name,
            "nomination_id": str(nomination.id),
        })
    return facts


def _compose(
    request: DsrRequest, evidence, runs, executions, actions, *, nomination=None, processing=None,
    processor_tasks=(),
) -> str:
    """Deterministic prose. Assembled from counts and reasons, never generated."""
    lines = [
        f"Reference: {request.reference}",
        f"Request type: {request.request_type}",
        f"Received: {request.received_at.date().isoformat() if request.received_at else 'unknown'}",
        "",
    ]
    role = getattr(request, "requester_role", None) or case.ROLE_SELF
    if role != case.ROLE_SELF:
        name = getattr(request, "representative_name", None) or "the representative"
        lines.append(
            f"This response is addressed to {name}, who made this request as the data principal's "
            f"{_ROLE_WORDS.get(role, role)}. Their authority to act was checked before any of the "
            "principal's data was searched."
        )
        lines.append("")

    if request.request_type == case.GRIEVANCE:
        # A complaint is read by a person; no search is run for it, so none is reported.
        note = (getattr(request, "resolution_note", None) or "").strip()
        if not note:
            lines.append(
                "We have received your complaint. A member of our team will review it and "
                "respond to you directly."
            )
        else:
            lines.append("We have received and reviewed your complaint.")
            lines.append("")
            lines.append("Outcome of our review:")
            lines.append(note)
            lines.append("")
            lines.append(
                "If you are not satisfied with this outcome, you may raise the matter with the "
                "Data Protection Board of India."
            )
        lines.append("No search of your data was performed for this request, and no data was changed.")
        return "\n".join(lines)

    if request.request_type == case.NOMINATION:
        if nomination is not None and nomination.status == case.NOMINATION_ACTIVE:
            lines.append(
                f"We have recorded {nomination.nominee_name} as your nominee. In the event of your "
                "death or incapacity, they may exercise your rights over your personal data with "
                "us, after we check their identity and the proof of that event."
            )
            lines.append("Any nomination you made with us before this one no longer applies.")
        elif nomination is not None:
            lines.append(
                "We have revoked your nomination. No one is now recorded as your nominee with us."
            )
        note = (getattr(request, "resolution_note", None) or "").strip()
        if note:
            lines.append("")
            lines.append(note)
        lines.append("")
        lines.append("No search of your data was performed for this request, and no data was changed.")
        return "\n".join(lines)

    searched = [r for r in runs if r.status in SEARCH_FINISHED_STATUSES]
    failed = [r for r in runs if r.status == "failed"]

    # What was searched. Stated before what was found, because the scope of the
    # search is part of the answer.
    if searched:
        lines.append(
            f"We searched {len(searched)} system(s): "
            + ", ".join(sorted({r.source_name for r in searched}))
            + "."
        )
    if failed:
        # Never folded into "no data found" -- they are different answers.
        lines.append(
            f"We were unable to complete the search in {len(failed)} system(s): "
            + ", ".join(f"{r.source_name} ({r.error_code})" for r in failed)
            + ". The findings below are therefore incomplete."
        )

    if not evidence:
        lines.append("")
        if searched:
            lines.append(
                "We did not find any record matching the details you provided in the systems "
                "we searched. No data was changed."
            )
        else:
            # Never "we found nothing" when nothing was searched or the search did not finish.
            lines.append(
                "No search of our systems has been completed for this request, so this letter "
                "does not say whether we hold any data about you. No data was changed."
            )
        return "\n".join(lines)

    by_source = Counter((e.source_name, e.table_name) for e in evidence)
    lines.append("")
    lines.append(f"We found {len(evidence)} record(s) relating to you:")
    for (source, table), count in sorted(by_source.items()):
        columns = sorted({c for e in evidence
                          if e.source_name == source and e.table_name == table
                          for c in (e.record_snapshot or {})})
        detail = f" holding: {', '.join(columns)}" if columns else ""
        lines.append(f"  - {count} record(s) in {source}/{table}{detail}")

    if request.request_type in DISCLOSING_TYPES:
        lines.append("")
        lines.append("The data held in those records is attached to this response.")
        if processing is not None:
            lines.extend(processing_context_service.letter_lines(processing))

    # Only a verified MUTATING action changed anything. A disclose is executed and
    # verified like any other action, with rows_affected=0, so selecting on
    # verification alone told an access requester we had "updated 0 record(s)" and
    # "confirmed the change". An execution whose action is not in the current plan
    # (a superseded plan's work) is kept: its change really happened.
    operation_of = {a.id: a.operation for a in actions}
    verified = [
        e for e in executions
        if e.verification_status == "passed"
        and operation_of.get(e.action_id, case.OP_DELETE_RECORD) in case.MUTATING_OPERATIONS
    ]
    failed_exec = [e for e in executions if e.status == "failed"]
    blocked = [a for a in actions if a.status == "blocked"]
    rejected = [a for a in actions if a.status == "rejected"]

    if verified:
        total_rows = sum(e.rows_affected or 0 for e in verified)
        verb = "deleted" if request.request_type == case.DELETION else "updated"
        lines.append("")
        lines.append(
            f"We {verb} {total_rows} record(s) as requested, and confirmed the change by "
            "re-reading each record afterwards."
        )
        lines.extend(processor_coordination_service.letter_lines(processor_tasks))

    if blocked:
        lines.append("")
        lines.append(
            f"{len(blocked)} record(s) were NOT changed. The reasons are:"
        )
        for action in blocked:
            # The REQUESTER-facing sentence, never `blocked_reason` -- that one names
            # our credentials and configuration and is written for a reviewer.
            explanation = (
                getattr(action, "requester_explanation", None) or rules.REFERRED_TO_TEAM
            )
            lines.append(f"  - {action.source_name}/{action.table_name}: {explanation}")

    if failed_exec:
        lines.append("")
        lines.append(
            f"{len(failed_exec)} action(s) did not complete successfully "
            f"({', '.join(sorted({e.error_code or 'unknown' for e in failed_exec}))}). "
            "These are being followed up and you will receive a further update."
        )

    if rejected:
        # Deliberately generic, not the reviewer's `DsrApproval.reason` -- that text is
        # written for the audit trail by an internal reviewer and was never vetted as
        # requester-facing, the same distinction this function already keeps between
        # `blocked_reason` (reviewer) and `requester_explanation` (requester) above.
        lines.append("")
        lines.append(
            f"{len(rejected)} record(s) were reviewed and were NOT changed. A member of "
            "our team made this decision after reviewing your request; contact us if "
            "you would like more detail."
        )

    return "\n".join(lines)
