"""Agent 3 domain errors (prompt §38).

Every one subclasses the platform's own `ConsivaError`, so `main.py`'s existing
exception handler turns it into `{"detail": ...}` with the right HTTP status without
Agent 3 registering a handler of its own.

Each carries a `code` from schemas/case.py's ERROR_CODES. That code is what gets
written to `dsr_requests.error_code` / `dsr_search_runs.error_code`, so the reason a
case stopped is queryable rather than only readable in a message string. A failure
without a code is the thing this module exists to prevent -- "never silently swallow
exceptions, never convert a failed operation into success" (§38).
"""

from __future__ import annotations

from app.agents.dsr.schemas import case
from app.core.exceptions import ConsivaError


class DsrError(ConsivaError):
    """Base for every Agent 3 domain failure."""

    status_code = 500
    code: str | None = None

    def __init__(self, message: str, *, code: str | None = None):
        # An explicit code beats the class default, so one exception class can serve
        # several codes where the distinction is runtime (e.g. timeout vs unreachable).
        self.code = code or self.code
        super().__init__(message)


# ── Identity (§13) ───────────────────────────────────────────────────────────────

class IdentityRequiredError(DsrError):
    """A step that reads the requester's records was attempted before identity
    verification succeeded. This is the security boundary, so it is 403, not 409."""

    status_code = 403
    code = case.ERR_IDENTITY_REQUIRED


class IdentityFailedError(DsrError):
    status_code = 403
    code = case.ERR_IDENTITY_FAILED


class AuthorityRequiredError(DsrError):
    """The request comes from a representative (nominee, guardian, authorised agent) whose
    entitlement to act for the data principal has not been verified -- or was rejected. Proving
    WHO someone is does not prove they may see another person's data, so this is a second gate
    beside identity, and like it a 403."""

    status_code = 403
    code = case.ERR_AUTHORITY_REQUIRED


class IdentityLimitError(DsrError):
    """Too many verification challenges for this case or requester, or one was asked for
    too soon after a lockout. Without this, a locked-out case could be reset by simply
    asking for another code. 429: the caller is not wrong, only early or over the limit."""

    status_code = 429
    code = case.ERR_IDENTITY_FAILED


class DuplicateActiveCaseError(DsrError):
    """An open case already exists for this requester and no override reason was given."""

    status_code = 409


# ── Sources and connectors (§15, §16, §38) ───────────────────────────────────────

class SourceNotAuthorizedError(DsrError):
    """The source is not authorized for DSR at all, or not for the operation asked
    of it -- searching a table outside the allowlist, or executing against a source
    whose `allow_execution` is false."""

    status_code = 403
    code = case.ERR_SOURCE_NOT_AUTHORIZED


class ConnectorUnavailableError(DsrError):
    status_code = 502
    code = case.ERR_CONNECTOR_UNAVAILABLE


class ConnectorTimeoutError(DsrError):
    status_code = 504
    code = case.ERR_CONNECTOR_TIMEOUT


# ── Search (§17) ─────────────────────────────────────────────────────────────────

class SearchFailedError(DsrError):
    status_code = 502
    code = case.ERR_SEARCH_FAILED


# ── Push evidence (Consiva-run search posted back to the agent) ─────────────────

class EvidenceTooLargeError(DsrError):
    """A POST /requests/{id}/evidence push exceeded a documented ceiling (tables,
    rows per table, total rows, or payload bytes). Rejected whole -- never silently
    truncated, which would hand a plan-builder an incomplete answer it believes is
    complete (§47's same principle, applied at the door)."""

    status_code = 413
    code = case.ERR_EVIDENCE_TOO_LARGE


# ── Policy and approval (§20, §22, §23) ──────────────────────────────────────────

class ApprovalRequiredError(DsrError):
    """Execution was attempted without a current, unexpired approval. The one guard
    that makes "approval is not execution" (§23) real."""

    status_code = 403
    code = case.ERR_APPROVAL_REQUIRED


class AdminRequiredError(DsrError):
    """A config-changing route was called by a person token without the admin role.
    This is a permission failure, not a case-state one -- distinct from
    CaseNotReadyError (409, a precondition about THIS case), which this used to be
    raised as, incorrectly: changing who an agent is allowed to search/write isn't
    blocked on any case's state, it's blocked on who is asking."""

    status_code = 403


class SelfApprovalError(DsrError):
    """The person who opened a case tried to approve an action that writes to a source
    (correct, anonymise, delete). A permission failure about WHO is deciding, so 403 like
    AdminRequiredError, not a 409 about the case's state."""

    status_code = 403


class ActionBlockedError(DsrError):
    status_code = 409
    code = case.ERR_ACTION_BLOCKED


# ── Execution and verification (§24) ─────────────────────────────────────────────

class ActionFailedError(DsrError):
    status_code = 502
    code = case.ERR_ACTION_FAILED


class VerificationFailedError(DsrError):
    """The write reported success but the read-back did not confirm it. This is the
    difference between "the command returned OK" and "the data actually changed",
    and it is never reported as success."""

    status_code = 502
    code = case.ERR_VERIFICATION_FAILED


# ── Lifecycle (§12) ──────────────────────────────────────────────────────────────

class EncryptionNotConfiguredError(DsrError):
    """The server has no credential-encryption key, so nothing sensitive can be stored.

    503, not 500: nothing is wrong with the request and nothing crashed -- the deployment is
    missing configuration an administrator can add. The message names the setting, never a
    value, so it is safe to show to the caller.
    """

    status_code = 503
    code = "ENCRYPTION_NOT_CONFIGURED"


class InvalidCaseTransitionError(DsrError):
    """A DSR case was asked to move to a status it cannot legally reach from where it
    is. 409, not 500 -- it means the caller (or a stale UI) acted on an out-of-date
    view of the case, which is a conflict, not a server fault."""

    status_code = 409


class CaseNotReadyError(DsrError):
    """A precondition for this step is not met -- identity not verified, no approved
    plan, no evidence. Distinct from InvalidCaseTransitionError: the status may be
    legal to leave, but something the step depends on is missing."""

    status_code = 409


class DsrNotFoundError(DsrError):
    """The case does not exist, or belongs to another org. Deliberately the same
    error for both: telling a caller "this case exists but is not yours" confirms the
    id, which is the IDOR disclosure the org scoping exists to prevent (§37)."""

    status_code = 404
