import type {
  AgentRunResponse,
  AuditLogResponse,
  FindingResponse,
  DpdpRequirementsResponse,
  ScanEvidenceResponse,
  PolicyAnalysis,
  ScanListItem,
  ScanUsage,
  UsageHistoryItem,
  ScanScreenshot,
  CrawlConfig,
  ScanResponse,
  UrlInventoryFilters,
  UrlInventoryResponse,
  ScanStatusResponse,
  StageResponse,
} from "./types";
import { getProfile, getToken, logout } from "../../api/auth";
import { ApiError } from "./types";
import { handleUnauthorized as shellHandleUnauthorized } from "../../api/client";
import { fromApiAssessment, type TenAssessment } from "../report/tenChecks";

// Read from Vite env config, not hardcoded -- see .env.example / .env.development.
// Falls back to the standard local backend address only if no env var is set at all,
// so this still works out of the box for `npm run dev` without extra setup, while
// staying overridable per-environment through the real Vite env mechanism.
const BASE_URL = import.meta.env.VITE_API_BASE_URL ?? "http://127.0.0.1:8000";

// Auth now comes from a real login (api/auth.ts -> POST /api/v1/auth/login).
// This previously called POST /api/v1/dev/demo-token, which is hard-gated to
// APP_ENV=development server-side and so forced the entire deployment into
// development mode -- letting anyone who reached the URL mint a token. The
// dev endpoint still exists for local scripting; the app no longer depends on it.
export async function ensureAuth(): Promise<void> {
  if (!getToken()) {
    throw new ApiError(401, "Not signed in.");
  }
}

export function currentOrgId(): string | null {
  return getProfile()?.org_id ?? null;
}

/** Signed out because the token was rejected, so the shell can show the login screen. */
export type UnauthorizedHandler = () => void;

let onUnauthorized: UnauthorizedHandler | null = null;

export function setUnauthorizedHandler(handler: UnauthorizedHandler | null): void {
  onUnauthorized = handler;
}

/**
 * Drop the dead token AND tell the shell, so it returns to the login screen.
 *
 * Every agent's API client must call this on a 401, not just `logout()`. Clearing
 * the token without telling the shell leaves the app in a state that looks signed in
 * and is not: the header still shows your email, the console still renders, and every
 * request fails locally with "Not signed in." before it reaches the server -- with no
 * way back except finding the Sign out button. Agents 2, 3 and 4 all did exactly that
 * until a real session expired on the Breach tab and showed it.
 */
export function handleUnauthorized(): void {
  logout();
  onUnauthorized?.();
  shellHandleUnauthorized();
}

/** The answer to stopping a scan. */
export interface CancelScanResponse {
  scan_id: string;
  status: string;
  message: string;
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
    // A network-level failure (backend down, DNS, CORS rejection) never reaches the
    // server at all -- fetch() throws a generic TypeError with no useful detail, so
    // this is the one case where the message here is ours, not the backend's.
    throw new ApiError(
      0,
      "Network error -- could not reach the backend" + (BASE_URL ? ` at ${BASE_URL}` : "") + ". Check your connection and that the service is running.",
    );
  }

  if (res.status === 204) return undefined as T;

  const isJson = res.headers.get("content-type")?.includes("application/json");
  const body = isJson ? await res.json().catch(() => null) : await res.text().catch(() => "");

  if (res.status === 401) {
    // The token expired or was rejected -- clear it and let the shell fall back
    // to the login screen rather than leaving a dead session in place.
    handleUnauthorized();
  }

  if (!res.ok) {
    // FastAPI's own error shape is {"detail": "..."} for both our ConsivaError
    // handler and its built-in HTTPException/validation errors -- never surface a
    // raw stack trace, only ever this message.
    const detail =
      typeof body === "object" && body !== null && "detail" in body
        ? typeof body.detail === "string"
          ? body.detail
          : JSON.stringify(body.detail)
        : typeof body === "string" && body
          ? body
          : STATUS_FALLBACKS[res.status] ?? `Request failed with status ${res.status}`;
    throw new ApiError(res.status, detail);
  }

  return body as T;
}

/**
 * The PDF report the server prints for one completed scan (GET /api/v1/ml-five-page/scans/{id}/report.pdf), as the file's bytes and the name the
 * server gave it. The server renders the same report page the web shows, so the file and the page carry the same values.
 */
export async function fetchReportPdf(scanId: string, variant: "free" | "full" | "long" | "summary" = "long"): Promise<{ blob: Blob; filename: string }> {
  const token = getToken();
  if (!token) {
    handleUnauthorized();
    throw new ApiError(401, "Not signed in.");
  }
  let res: Response;
  try {
    res = await fetch(`${BASE_URL}/api/v1/ml-five-page-agent/scans/${encodeURIComponent(scanId)}/report.pdf?variant=${variant}`, { headers: { Authorization: `Bearer ${token}`, Accept: "application/pdf" } });
  } catch {
    throw new ApiError(0, "Network error -- could not reach the backend" + (BASE_URL ? ` at ${BASE_URL}` : "") + ". Check your connection and that the service is running.");
  }
  if (res.status === 401) handleUnauthorized();
  if (!res.ok) {
    const body = await res.json().catch(() => null);
    const detail = body && typeof body === "object" && "detail" in body && typeof body.detail === "string" ? body.detail : STATUS_FALLBACKS[res.status] ?? `Request failed with status ${res.status}`;
    throw new ApiError(res.status, detail);
  }
  const blob = await res.blob();
  if (!(res.headers.get("content-type") ?? "").includes("application/pdf")) throw new ApiError(502, "The server did not return a PDF.");
  const named = /filename="?([^";]+)"?/i.exec(res.headers.get("content-disposition") ?? "")?.[1];
  return { blob, filename: named ?? `consiva-privacy-report-${variant}-${scanId.slice(0, 8)}.pdf` };
}

/** Saves a blob as a file through a temporary link, then releases it. */
export function saveBlob(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10_000);
}

const STATUS_FALLBACKS: Record<number, string> = {
  400: "The request was invalid.",
  401: "Not authenticated.",
  403: "Not authorized for this action.",
  404: "Not found.",
  409: "This conflicts with the current state (e.g. already decided, or analysis already running).",
  422: "The request did not pass validation.",
  429: "Rate limit exceeded.",
  500: "The server encountered an internal error.",
  502: "An upstream service (LLM or notification delivery) failed.",
  503: "The service is temporarily unavailable.",
  504: "The upstream request timed out.",
};

export const api = {
  getScreenshot(scanId: string): Promise<ScanScreenshot> {
    return request(`/api/v1/ml-five-page-agent/scans/${scanId}/screenshot`);
  },
  getPolicyAnalysis(scanId: string): Promise<PolicyAnalysis> {
    return request(`/api/v1/ml-five-page-agent/scans/${scanId}/policy-analysis`);
  },
  getScanUsage(scanId: string): Promise<ScanUsage> {
    return request(`/api/v1/ml-five-page-agent/scans/${scanId}/usage`);
  },
  getUsageHistory(limit = 20, offset = 0): Promise<UsageHistoryItem[]> {
    return request(`/api/v1/ml-five-page-agent/usage/history?limit=${limit}${offset ? `&offset=${offset}` : ""}`);
  },
  listScans(limit = 15): Promise<ScanListItem[]> {
    return request(`/api/v1/ml-five-page/scans?limit=${limit}`);
  },
  createScan(url: string, authorized: boolean): Promise<ScanResponse> {
    return request("/api/v1/ml-five-page/scans", { method: "POST", body: JSON.stringify({ url, authorized }) });
  },
  /** A whole-site scan (the application profile): organisation administrators, and domains that have passed DNS ownership verification, only. The server decides; this only asks. */
  async createApplicationScan(url: string, authorized: boolean, crawl: CrawlConfig): Promise<ScanResponse> {
    const body = { website_url: url, authorized, scan_options: Object.fromEntries(Object.entries(crawl).filter(([, v]) => v !== null && v !== undefined)) };
    const res = await request<{ scan_id: string; status: string }>("/api/v1/ml-five-page-agent/scans/application", { method: "POST", body: JSON.stringify(body) });
    return { id: res.scan_id, url, status: res.status };
  },
  /** The ten checks and the Privacy Readiness Score: the one score, worked out on the server (GET .../assessment). */
  async getAssessment(scanId: string): Promise<TenAssessment> {
    return fromApiAssessment(await request(`/api/v1/ml-five-page-agent/scans/${scanId}/assessment`));
  },
  getUrlInventory(scanId: string, filters: UrlInventoryFilters = {}, limit = 100, offset = 0): Promise<UrlInventoryResponse> {
    const q = new URLSearchParams();
    if (filters.status) q.set("status", filters.status);
    if (filters.http_status != null) q.set("http_status", String(filters.http_status));
    if (filters.source) q.set("source", filters.source);
    if (filters.depth != null) q.set("depth", String(filters.depth));
    if (filters.q?.trim()) q.set("q", filters.q.trim());
    if (filters.failure?.trim()) q.set("failure", filters.failure.trim());
    q.set("limit", String(limit));
    q.set("offset", String(offset));
    return request(`/api/v1/ml-five-page-agent/scans/${scanId}/url-inventory?${q.toString()}`);
  },
  getScan(scanId: string): Promise<ScanStatusResponse> {
    return request(`/api/v1/ml-five-page/scans/${scanId}`);
  },
  getStages(scanId: string): Promise<StageResponse[]> {
    return request(`/api/v1/ml-five-page-agent/scans/${scanId}/stages`);
  },
  getEvidence(scanId: string): Promise<ScanEvidenceResponse> {
    return request(`/api/v1/ml-five-page-agent/scans/${scanId}/evidence`);
  },
  getRequirements(scanId: string): Promise<DpdpRequirementsResponse> {
    return request(`/api/v1/ml-five-page-agent/scans/${scanId}/requirements`);
  },
  analyze(scanId: string): Promise<AgentRunResponse> {
    return request(`/api/v1/ml-five-page-agent/scans/${scanId}/analyze`, { method: "POST" });
  },
  /** Stops a queued or running scan (POST .../cancel). A queued scan leaves the queue; a running crawl stops after the page it is on, so the stop is not instant. 409: already finished; 404: not this caller's scan. */
  cancelScan(scanId: string): Promise<CancelScanResponse> {
    return request(`/api/v1/ml-five-page-agent/scans/${scanId}/cancel`, { method: "POST" });
  },
  getFindings(scanId: string): Promise<FindingResponse[]> {
    return request(`/api/v1/ml-five-page/scans/${scanId}/findings`);
  },
  getAudit(scanId: string): Promise<AuditLogResponse[]> {
    return request(`/api/v1/ml-five-page-agent/scans/${scanId}/audit`);
  },
  approveFinding(findingId: string, reason: string | null): Promise<{ id: string; status: string }> {
    return request(`/api/v1/ml-five-page-agent/findings/${findingId}/approve`, { method: "POST", body: JSON.stringify({ reason }) });
  },
  rejectFinding(findingId: string, reason: string): Promise<{ id: string; status: string }> {
    return request(`/api/v1/ml-five-page-agent/findings/${findingId}/reject`, { method: "POST", body: JSON.stringify({ reason }) });
  },
  editFinding(findingId: string, editedPayload: Record<string, unknown>, reason: string): Promise<{ id: string; status: string }> {
    return request(`/api/v1/ml-five-page-agent/findings/${findingId}/edit`, {
      method: "POST",
      body: JSON.stringify({ edited_payload: editedPayload, reason }),
    });
  },
};
