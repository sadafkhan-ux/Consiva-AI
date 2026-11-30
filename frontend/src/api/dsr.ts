// Agent 3 (DSR Fulfillment) API client. Separate file from client.ts and ropa.ts so
// Agent 1's and Agent 2's surfaces stay exactly as they were; all three share the
// same bearer token.

import { getToken } from "./auth";
import { handleUnauthorized } from "./client";
import { ApiError } from "./types";

const BASE_URL = import.meta.env.VITE_API_BASE_URL ?? "http://127.0.0.1:8000";

/** SLA figures come from the backend. The UI never computes its own deadline --
 *  two clocks disagreeing about whether a case is overdue is worse than one. */
export interface DsrSla {
  received_at: string | null;
  due_at: string;
  remaining_seconds: number;
  overdue: boolean;
  breached: boolean;
  escalated: boolean;
  closed: boolean;
}

export interface DsrCase {
  id: string;
  reference: string;
  status: string;
  /** Customer/portal-facing name projected from `status` (PENDING, VERIFICATION_REQUIRED,
   *  SEARCHING, AWAITING_APPROVAL, EXECUTING, COMPLETED, PARTIALLY_COMPLETED, FAILED, ...).
   *  Display only -- `status` and `allowed_transitions` stay the source of truth. */
  public_status?: string;
  /** True when POST /retry-execution can recover this failed case. */
  retryable?: boolean;
  /** Plain-language "what happened" and "what to do next", from the backend, so screens
   *  show words instead of status codes. */
  status_message?: string;
  next_step?: string | null;
  request_type: string;
  classification_method: string | null;
  classification_confidence: number | null;
  raw_request: string;
  requester_email: string | null;
  requester_phone: string | null;
  requester_reference: string | null;
  error_code: string | null;
  error_detail: string | null;
  identity_status: string | null;
  /** Straight from the backend's state machine, so the UI greys out what is
   *  genuinely impossible rather than keeping its own copy of the rules. */
  allowed_transitions: string[];
  is_terminal: boolean;
  sla: DsrSla;
  created_at: string | null;
  closed_at: string | null;
  /** The DPDP Act provision this type is handled under (null for other/unclassified). */
  legal_basis?: string | null;
  /** Who is asking (migration 0064). "self" = the data principal. */
  requester_role?: RequesterRole;
  representative?: {
    name: string | null;
    email: string | null;
    phone: string | null;
    relationship: string | null;
  } | null;
  /** "not_required" for the principal; a representative's must be "verified" before any search. */
  authority_status?: "not_required" | "pending" | "verified" | "rejected";
  authority_method?: string | null;
  /** A person's written outcome (grievance), quoted in the response letter. */
  resolution_note?: string | null;
}

export type RequesterRole = "self" | "nominee" | "guardian" | "authorised_agent";

export interface DsrNomination {
  id: string;
  status: "active" | "revoked" | "superseded";
  principal_email: string | null;
  principal_phone: string | null;
  principal_reference: string | null;
  nominee_name: string;
  nominee_email: string | null;
  nominee_phone: string | null;
  nominee_relationship: string | null;
  created_from_request_id: string | null;
  created_at: string | null;
  ended_at: string | null;
}

export interface DsrSlaPolicyRow {
  request_type: string;
  sla_days: number;
  source: "default" | "organisation";
  default_days: number;
  legal_max_days: number | null;
  legal_basis: string | null;
}

export interface DsrNotification {
  id: string;
  kind: "acknowledgement" | "verification_code" | "response";
  channel: string;
  recipient: string | null;
  subject: string | null;
  status: "sent" | "not_configured" | "failed";
  reason: string | null;
  response_id: string | null;
  created_at: string | null;
}

export interface DsrDelivery {
  status: "sent" | "not_configured" | "failed";
  reason: string | null;
  recipient: string | null;
  notification_id: string;
}

export interface DsrProcessorTask {
  id: string;
  processor_name: string;
  processor_role: string | null;
  operation: "erase" | "correct";
  data_shared: string[];
  tables: string[];
  status: "pending" | "notified" | "confirmed" | "not_applicable";
  contact: string | null;
  note: string | null;
  notified_at: string | null;
  confirmed_at: string | null;
  updated_at: string | null;
}

export interface DsrProcessingActivity {
  processing_activity: string;
  source: string;
  tables: string[];
  purpose: string | null;
  personal_data_categories: string[];
  retention: string | null;
  processors: Array<{
    name: string;
    role: string | null;
    purpose: string | null;
    data_shared: string[];
    location: string | null;
  }>;
  other_recipients: string[];
}

export interface DsrStats {
  total: number;
  open: number;
  closed: number;
  completed: number;
  partially_completed: number;
  rejected: number;
  cancelled: number;
  overdue: number;
  due_within_7_days: number;
  sla_breached: number;
  closed_on_time: number;
  closed_late: number;
  average_days_to_close: number | null;
  by_status: Record<string, number>;
  by_type: Record<string, number>;
  window_days: number | null;
}

export interface DsrSearchRun {
  id: string;
  source: string;
  status: string;
  matches: number;
  distinct_subjects: number;
  tables_searched: string[];
  error_code: string | null;
  error_detail: string | null;
  completed_at: string | null;
}

export interface DsrEvidence {
  id: string;
  /** The search run that found this record. A record is only ever shown under a search that ran. */
  search_run_id?: string;
  source: string;
  table: string;
  matched_column: string;
  identifier_kind: string;
  match_type: string;
  confidence: number;
  record_reference: Record<string, unknown>;
  record_snapshot: Record<string, unknown> | null;
  /** Agent 2's data category for the matched column — "Contact Data" rather than
   *  leaving a reviewer to infer what `customer_email` signifies. */
  ropa_category: string | null;
  observed_at: string | null;
}

export interface DsrAction {
  id: string;
  source: string;
  table: string;
  operation: string;
  payload: Record<string, unknown>;
  reason: string;
  expected_result: string;
  risk: string;
  requires_approval: boolean;
  status: string;
  /** Operator-facing: names tables, columns and configuration. Reviewer only. */
  blocked_reason: string | null;
  /** What the data subject is actually told. Never shows our internal state. */
  requester_explanation: string | null;
  record_reference: Record<string, unknown>;
}

/** What the requester chose for one discovered record. Mirrors the backend's
 *  closed vocabulary; the UI never invents a verb the engine cannot execute. */
export type DsrSelection = "delete" | "keep" | "correct" | "export" | "review";

export interface DsrPlan {
  plan: {
    id: string;
    version: number;
    status: string;
    summary: string;
    requires_approval: boolean;
    constraints_evaluated: Array<Record<string, unknown>>;
  } | null;
  actions: DsrAction[];
  decisions: {
    total: number;
    approved: number;
    rejected: number;
    blocked: number;
    awaiting_decision: number;
    no_approval_needed: number;
    ready_to_execute: boolean;
    nothing_to_execute: boolean;
  } | null;
}

export interface DsrExecution {
  id: string;
  action_id: string;
  status: string;
  rows_affected: number | null;
  /** Two separate fields on purpose: "the write ran" and "a read-back confirmed
   *  it" are different claims, and the UI shows both. */
  verification_status: string | null;
  verification_detail: Record<string, unknown> | null;
  verified_at: string | null;
  error_code: string | null;
  error_detail: string | null;
  attempts: number;
}

export interface DsrResponseDoc {
  id: string;
  version: number;
  status: string;
  body_text: string;
  grounded_facts: Array<Record<string, unknown>>;
  drafted_by_model: string | null;
  sent_at?: string | null;
}

export interface DsrAuditEntry {
  id: string;
  action: string;
  actor_user_id: string | null;
  before: Record<string, unknown> | null;
  after: Record<string, unknown> | null;
  created_at: string | null;
}

export interface DsrSourceAuthorization {
  id: string;
  data_source_id: string;
  source_name: string | null;
  searchable_tables: string[];
  identity_tables: string[];
  identifier_columns: Record<string, Record<string, string>>;
  returnable_columns: Record<string, string[]>;
  record_key_columns: Record<string, string[]>;
  erasable_columns: Record<string, string[]>;
  allow_execution: boolean;
  write_credential_configured: boolean;
  enabled: boolean;
}

export interface SourceAuthorizationInput {
  data_source_id: string;
  searchable_tables: string[];
  identity_tables: string[];
  identifier_columns: Record<string, Record<string, string>>;
  returnable_columns: Record<string, string[]>;
  record_key_columns: Record<string, string[]>;
  erasable_columns: Record<string, string[]>;
  allow_execution: boolean;
  write_credential_ref?: string | null;
}

export interface DsrRetentionRule {
  id: string;
  table_name: string;
  date_column: string;
  retention_days: number;
  authority: string;
  applies_to_operations: string[];
  data_source_id: string | null;
  scope: "source" | "organisation";
  notes: string | null;
  enabled: boolean;
}

export interface RetentionRuleInput {
  table_name: string;
  date_column: string;
  retention_days: number;
  authority: string;
  data_source_id?: string | null;
  applies_to_operations: string[];
  notes?: string | null;
}

export interface IdentityChallenge {
  verification_id: string;
  status: string;
  expires_at: string;
  /** Returned exactly once, and only when it was NOT emailed (no mail server, or the send
   *  failed). When it was emailed it is null: the operator never sees it. */
  challenge: string | null;
  delivery_note: string;
  /** True when the mail server accepted the code for the requester (or representative). */
  emailed?: boolean;
  /** Who the code is for: the representative when someone acts for the principal. */
  deliver_to?: string | null;
  max_attempts?: number;
}

/** How a person was verified by hand. The backend requires all three and records them
 *  separately on the audit trail. */
export type ManualVerificationMethod =
  | "id_document"
  | "account_login"
  | "known_fact_match"
  | "in_person"
  | "other";

export interface ActiveCaseSummary {
  id: string;
  reference: string;
  status: string;
  request_type: string;
  created_at: string | null;
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const token = getToken();
  if (!token) {
    // Already signed out -- tell the shell, or it keeps rendering a console for a
    // session that is gone and every request fails here without ever being sent.
    handleUnauthorized();
    throw new ApiError(401, "Not signed in.");
  }

  let res: Response;
  try {
    res = await fetch(`${BASE_URL}${path}`, {
      ...init,
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${token}`,
        ...(init?.headers ?? {}),
      },
    });
  } catch {
    throw new ApiError(0, `Network error -- could not reach the backend at ${BASE_URL}.`);
  }

  if (res.status === 204) return undefined as T;
  const body = await res.json().catch(() => null);

  // Not just logout(): the shell has to hear about it, or the console keeps
  // rendering for a session that no longer exists.
  if (res.status === 401) handleUnauthorized();
  if (!res.ok) {
    const detail =
      body && typeof body === "object" && "detail" in body
        ? typeof body.detail === "string"
          ? body.detail
          : JSON.stringify(body.detail)
        : `Request failed with status ${res.status}`;
    throw new ApiError(res.status, detail);
  }
  return body as T;
}

export const dsrApi = {
  listCases(): Promise<DsrCase[]> {
    return request("/api/v1/dsr/requests");
  },
  getCase(id: string): Promise<DsrCase> {
    return request(`/api/v1/dsr/requests/${id}`);
  },
  createCase(payload: {
    raw_request: string;
    requester_email?: string | null;
    requester_phone?: string | null;
    requester_reference?: string | null;
    /** Required by the backend to open a second case while one is open for the same requester. */
    duplicate_override_reason?: string | null;
    /** Someone asking for the data principal. The requester_* identifiers stay the principal's. */
    requester_role?: RequesterRole;
    representative_name?: string | null;
    representative_email?: string | null;
    representative_phone?: string | null;
    representative_relationship?: string | null;
  }): Promise<DsrCase> {
    return request("/api/v1/dsr/requests", { method: "POST", body: JSON.stringify(payload) });
  },
  /** Open cases for one requester email, so a screen can point at the existing one. */
  activeCases(email: string): Promise<ActiveCaseSummary[]> {
    return request(`/api/v1/dsr/requests/active?email=${encodeURIComponent(email)}`);
  },
  classify(id: string, overrideType?: string): Promise<DsrCase> {
    return request(`/api/v1/dsr/requests/${id}/classify`, {
      method: "POST",
      body: JSON.stringify({ override_type: overrideType ?? null }),
    });
  },
  startChallenge(id: string): Promise<IdentityChallenge> {
    return request(`/api/v1/dsr/requests/${id}/identity/challenge`, { method: "POST" });
  },
  verifyIdentity(
    id: string,
    payload: {
      challenge?: string;
      manual?: boolean;
      evidence_note?: string;
      method?: ManualVerificationMethod;
      reference?: string;
    },
  ): Promise<{
    status: string;
    satisfied: boolean;
    attempts: number;
    /** Null for a manual verification, which has no attempt counter. */
    max_attempts?: number | null;
    attempts_remaining?: number | null;
    case: DsrCase;
  }> {
    return request(`/api/v1/dsr/requests/${id}/identity/verify`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },
  startSearch(id: string): Promise<{
    job_id: string | null;
    /** True when the case was sent to a person instead of searched (a complaint, or a request
     *  the system could not classify). `job_id` is null and `case.status_message` says why. */
    triaged?: boolean;
    reason?: string;
    case: DsrCase;
  }> {
    return request(`/api/v1/dsr/requests/${id}/search`, { method: "POST" });
  },
  getResults(id: string): Promise<{
    search_runs: DsrSearchRun[];
    evidence: DsrEvidence[];
    case_status?: string;
    case_error_code?: string | null;
    /** Set when records are visible on a case that did not complete: found is not done. */
    evidence_notice?: string | null;
  }> {
    return request(`/api/v1/dsr/requests/${id}/results`);
  },
  getPlan(id: string): Promise<DsrPlan> {
    return request(`/api/v1/dsr/requests/${id}/plan`);
  },
  decideAction(
    caseId: string,
    actionId: string,
    decision: string,
    reason: string | null,
  ): Promise<{ decisions: DsrPlan["decisions"]; case: DsrCase }> {
    return request(`/api/v1/dsr/requests/${caseId}/actions/${actionId}/decision`, {
      method: "POST",
      body: JSON.stringify({ decision, reason }),
    });
  },
  /** Build the plan from per-record choices. The counts in the response come
   *  from the backend, so the review screen never tallies its own numbers. */
  buildPlan(
    id: string,
    selections: Array<{ evidence_id: string; action: DsrSelection; corrections?: Record<string, unknown> }>,
  ): Promise<DsrPlan> {
    return request(`/api/v1/dsr/requests/${id}/plan`, {
      method: "POST",
      body: JSON.stringify({ selections }),
    });
  },
  execute(id: string): Promise<{ job_id: string; case: DsrCase }> {
    return request(`/api/v1/dsr/requests/${id}/execute`, { method: "POST" });
  },
  retryExecution(id: string): Promise<DsrCase> {
    return request(`/api/v1/dsr/requests/${id}/retry-execution`, { method: "POST" });
  },
  getExecutions(id: string): Promise<DsrExecution[]> {
    return request(`/api/v1/dsr/requests/${id}/executions`);
  },
  generateResponse(id: string): Promise<DsrResponseDoc> {
    return request(`/api/v1/dsr/requests/${id}/response`, { method: "POST" });
  },
  getResponse(id: string): Promise<DsrResponseDoc | null> {
    return request(`/api/v1/dsr/requests/${id}/response`);
  },
  /** Closes the case and emails the letter; `response_delivery` says whether the email went. */
  complete(id: string): Promise<DsrCase & { response_delivery?: DsrDelivery }> {
    return request(`/api/v1/dsr/requests/${id}/complete`, { method: "POST" });
  },
  getAudit(id: string): Promise<DsrAuditEntry[]> {
    return request(`/api/v1/dsr/requests/${id}/audit`);
  },

  // Representatives, grievances, nominations (migration 0064)
  decideAuthority(
    id: string,
    payload: { decision: "verified" | "rejected"; method?: string | null; reference?: string | null; note: string },
  ): Promise<DsrCase> {
    return request(`/api/v1/dsr/requests/${id}/authority`, { method: "POST", body: JSON.stringify(payload) });
  },
  resolve(id: string, note: string): Promise<DsrCase> {
    return request(`/api/v1/dsr/requests/${id}/resolve`, { method: "POST", body: JSON.stringify({ note }) });
  },
  recordNomination(
    id: string,
    payload: {
      action: "register" | "revoke";
      nominee_name?: string | null;
      nominee_email?: string | null;
      nominee_phone?: string | null;
      nominee_relationship?: string | null;
      note?: string | null;
    },
  ): Promise<{ nomination: DsrNomination; case: DsrCase }> {
    return request(`/api/v1/dsr/requests/${id}/nomination`, { method: "POST", body: JSON.stringify(payload) });
  },
  getNomination(id: string): Promise<DsrNomination | null> {
    return request(`/api/v1/dsr/requests/${id}/nomination`);
  },
  listNominations(email?: string): Promise<DsrNomination[]> {
    return request(`/api/v1/dsr/nominations${email ? `?email=${encodeURIComponent(email)}` : ""}`);
  },

  // Messages to the requester (migration 0066)
  listNotifications(id: string): Promise<DsrNotification[]> {
    return request(`/api/v1/dsr/requests/${id}/notifications`);
  },
  sendResponseAgain(id: string): Promise<DsrDelivery> {
    return request(`/api/v1/dsr/requests/${id}/response/send`, { method: "POST" });
  },

  // Purposes, recipients and processor tasks (Agent 2's approved ROPA, read only; migration 0067)
  getProcessingContext(id: string): Promise<{
    activities: DsrProcessingActivity[];
    undocumented: Array<{ source: string; table: string }>;
  }> {
    return request(`/api/v1/dsr/requests/${id}/processing-context`);
  },
  listProcessorTasks(id: string): Promise<DsrProcessorTask[]> {
    return request(`/api/v1/dsr/requests/${id}/processor-tasks`);
  },
  updateProcessorTask(
    id: string,
    taskId: string,
    payload: { status: "notified" | "confirmed" | "not_applicable"; contact?: string | null; note?: string | null },
  ): Promise<DsrProcessorTask> {
    return request(`/api/v1/dsr/requests/${id}/processor-tasks/${taskId}`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },

  // Dashboard numbers and per-type deadlines (migration 0065)
  getStats(days?: number): Promise<DsrStats> {
    return request(`/api/v1/dsr/stats${days ? `?days=${days}` : ""}`);
  },
  getSlaPolicy(): Promise<DsrSlaPolicyRow[]> {
    return request("/api/v1/dsr/config/sla");
  },
  setSlaPolicy(requestType: string, slaDays: number | null): Promise<DsrSlaPolicyRow[]> {
    return request("/api/v1/dsr/config/sla", {
      method: "PUT",
      body: JSON.stringify({ request_type: requestType, sla_days: slaDays }),
    });
  },

  // Config: view is open to any signed-in member; the PUT/DELETE below are
  // rejected server-side (CaseNotReadyError) for anyone whose role isn't
  // "admin" -- the UI mirrors that rather than inventing its own rule.
  listSourceAuthorizations(): Promise<DsrSourceAuthorization[]> {
    return request("/api/v1/dsr/config/sources");
  },
  putSourceAuthorization(payload: SourceAuthorizationInput): Promise<{ id: string }> {
    return request("/api/v1/dsr/config/sources", { method: "PUT", body: JSON.stringify(payload) });
  },
  listRetentionRules(): Promise<DsrRetentionRule[]> {
    return request("/api/v1/dsr/config/retention");
  },
  putRetentionRule(payload: RetentionRuleInput): Promise<{ id: string }> {
    return request("/api/v1/dsr/config/retention", { method: "PUT", body: JSON.stringify(payload) });
  },
  disableRetentionRule(ruleId: string): Promise<{ id: string; enabled: boolean }> {
    return request(`/api/v1/dsr/config/retention/${ruleId}`, { method: "DELETE" });
  },
};
