// Breach Detection (part of the Breach agent) API client: /api/v1/breach-detection.
// Its own file so the incident client (incidents.ts) is unchanged.

import { getToken } from "./auth";
import { handleUnauthorized } from "./client";
import { ApiError } from "./types";

const BASE_URL = import.meta.env.VITE_API_BASE_URL ?? "http://127.0.0.1:8000";
const P = "/api/v1/breach-detection";

export type Severity = "low" | "medium" | "high" | "critical";

export interface DetectionAlert {
  id: string;
  reference: string;
  status: string;
  severity: Severity;
  score: number;
  title: string;
  summary: string;
  summary_method: string;
  actor: string | null;
  objects: string[];
  stages: string[];
  pii_categories: string[];
  estimated_people: number | null;
  first_event_at: string;
  last_event_at: string;
  acknowledged_at: string | null;
  agent4_incident_id: string | null;
  opened_at: string | null;
  created_at: string;
}

export interface DetectionSignal {
  id: string;
  detector: string;
  rule_id: string | null;
  attack_technique: string | null;
  severity: Severity;
  score: number;
  stage: string | null;
  title: string;
  reason: string;
  actor: string | null;
  object: string | null;
  suppressed: boolean;
  suppressed_reason: string | null;
  occurred_at: string;
}

export interface DetectionSource {
  id: string;
  name: string;
  source_kind: string;
  delivery: string;
  audit_status: string;
  audit_note: string | null;
  enabled: boolean;
  has_token: boolean;
  last_heartbeat_at: string | null;
  collector_token?: string;
  ingest_url?: string;
  org_id?: string;
}

export interface SourceReadiness {
  source_id: string;
  name: string;
  audit_status: string;
  audit_note: string | null;
  fix_steps: string[];
  snapshot_only: boolean;
  can_see: string;
  cannot_see: string;
}

export interface SourceHealth {
  source_id: string;
  name: string;
  silent: boolean;
  last_batch_at: string | null;
  events_last_hour: number;
  lag_seconds: number | null;
}

export interface DetectionRule {
  rule_id: string;
  title: string;
  severity: Severity;
  default_severity: Severity;
  attack_technique: string;
  stage: string;
  sources: string;
  enabled: boolean;
}

export interface Canary {
  id: string;
  kind: string;
  identifier: string;
  placed_in: string | null;
  active: boolean;
  last_verified_at: string | null;
  last_hit_at: string | null;
}

export interface EvidenceRequest {
  id: string;
  source_id: string;
  status: string;
  window_start: string;
  window_end: string;
  line_count: number;
  secrets_redacted: boolean;
  error: string | null;
  lines?: string[];
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const token = getToken();
  if (!token) {
    handleUnauthorized();
    throw new ApiError(401, "Not signed in.");
  }
  let res: Response;
  try {
    res = await fetch(`${BASE_URL}${P}${path}`, {
      ...init,
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}`, ...(init?.headers ?? {}) },
    });
  } catch {
    throw new ApiError(0, `Network error -- could not reach the backend at ${BASE_URL}.`);
  }
  const body = await res.json().catch(() => null);
  if (res.status === 401) handleUnauthorized();
  if (!res.ok) {
    const detail = body && typeof body === "object" && "detail" in body
      ? typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail)
      : `Request failed (${res.status})`;
    throw new ApiError(res.status, detail);
  }
  return body as T;
}

const post = <T>(path: string, body?: unknown) =>
  request<T>(path, { method: "POST", body: body === undefined ? undefined : JSON.stringify(body) });

export const detection = {
  listAlerts: () => request<DetectionAlert[]>("/alerts"),
  getAlert: (id: string) => request<DetectionAlert & { signals: DetectionSignal[] }>(`/alerts/${id}`),
  ack: (id: string) => post<DetectionAlert>(`/alerts/${id}/ack`),
  openIncident: (id: string) =>
    post<DetectionAlert & { agent4_incident_id: string; agent4_reference?: string }>(`/alerts/${id}/open-incident`),
  feedback: (id: string, label: string, reason: string) => post<DetectionAlert>(`/alerts/${id}/feedback`, { label, reason }),
  summarise: (id: string) => post<DetectionAlert>(`/alerts/${id}/summarise`),
  requestEvidence: (id: string, source_id: string) => post<EvidenceRequest>(`/alerts/${id}/evidence-requests`, { source_id }),
  listEvidence: (id: string) => request<EvidenceRequest[]>(`/alerts/${id}/evidence-requests`),
  listSources: () => request<DetectionSource[]>("/sources"),
  registerSource: (name: string, source_kind: string, delivery: string) =>
    post<DetectionSource>("/sources", { name, source_kind, delivery }),
  readiness: () => request<SourceReadiness[]>("/sources/readiness"),
  health: () => request<SourceHealth[]>("/sources/health"),
  healthCheck: () => post<{ gap_alerts: DetectionAlert[]; escalated: number }>("/sources/health-check"),
  rules: () => request<DetectionRule[]>("/rules"),
  setRule: (rule_id: string, enabled: boolean) =>
    request<unknown>(`/rules/${rule_id}`, { method: "PATCH", body: JSON.stringify({ enabled }) }),
  canaries: () => request<Canary[]>("/canaries"),
  addCanary: (kind: string, identifier: string, placed_in: string) =>
    post<Canary>("/canaries", { kind, identifier, placed_in: placed_in || null }),
  verifyCanary: (id: string) => post<Canary>(`/canaries/${id}/verify`),
  getContext: () => request<Record<string, unknown>>("/context"),
  putContext: (values: Record<string, unknown>) =>
    request<Record<string, unknown>>("/context", { method: "PUT", body: JSON.stringify(values) }),
};
