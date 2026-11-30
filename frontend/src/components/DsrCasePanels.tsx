import { useEffect, useState } from "react";
import {
  dsrApi,
  type DsrCase,
  type DsrNotification,
  type DsrProcessingActivity,
  type DsrProcessorTask,
  type DsrStats,
} from "../api/dsr";
import { AUTHORITY_METHODS, REQUESTER_ROLE_OPTIONS, formatDate, requesterRoleLabel } from "./dsrLogic";

/**
 * The DSR screens added on 30 Nov 2026: who is asking (a representative and their authority),
 * nominations, a grievance's written outcome, processors that must also act, the messages sent
 * to the requester, and the dashboard's numbers. Each panel only calls the backend and shows what
 * it returns; every rule (what proof a role needs, when a case may close) is the backend's.
 */

// ── Numbers ──────────────────────────────────────────────────────────────────────

export function StatsStrip({ refreshKey }: { refreshKey: number }) {
  const [stats, setStats] = useState<DsrStats | null>(null);
  useEffect(() => {
    let live = true;
    dsrApi.getStats().then((s) => { if (live) setStats(s); }).catch(() => { if (live) setStats(null); });
    return () => { live = false; };
  }, [refreshKey]);
  if (!stats) return null;
  const tiles: [string, string | number, string?][] = [
    ["Open", stats.open],
    ["Overdue", stats.overdue, stats.overdue ? "bad" : undefined],
    ["Due in 7 days", stats.due_within_7_days, stats.due_within_7_days ? "warn" : undefined],
    ["Completed", stats.completed],
    ["Rejected", stats.rejected],
    ["Closed late", stats.closed_late, stats.closed_late ? "warn" : undefined],
    ["Avg. days to close", stats.average_days_to_close ?? "—"],
  ];
  return (
    <section className="card dsr-stats" aria-label="DSR totals">
      {tiles.map(([label, value, tone]) => (
        <div key={label} className="dsr-stat">
          <span className={`dsr-stat-value${tone ? ` pill-${tone}` : ""}`}>{value}</span>
          <span className="muted small">{label}</span>
        </div>
      ))}
    </section>
  );
}

// ── Intake: who is asking ────────────────────────────────────────────────────────

export interface RepresentativeInput {
  role: string;
  name: string;
  email: string;
  relationship: string;
}

export const NO_REPRESENTATIVE: RepresentativeInput = { role: "self", name: "", email: "", relationship: "" };

export function RepresentativeFields({
  value,
  onChange,
}: {
  value: RepresentativeInput;
  onChange: (v: RepresentativeInput) => void;
}) {
  return (
    <>
      <label>
        Who is asking
        <select value={value.role} onChange={(e) => onChange({ ...value, role: e.target.value })}>
          {REQUESTER_ROLE_OPTIONS.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
        </select>
      </label>
      {value.role !== "self" && (
        <>
          <p className="small muted">
            The requester email above is the data principal's — it is what is searched. The person
            below is verified, must prove they may act for the principal, and receives the answer.
          </p>
          <label>
            Their name
            <input value={value.name} onChange={(e) => onChange({ ...value, name: e.target.value })} />
          </label>
          <label>
            Their email
            <input type="email" value={value.email} onChange={(e) => onChange({ ...value, email: e.target.value })} />
          </label>
          <label>
            Relationship to the principal
            <input
              value={value.relationship}
              placeholder="e.g. mother, son, lawyer"
              onChange={(e) => onChange({ ...value, relationship: e.target.value })}
            />
          </label>
        </>
      )}
    </>
  );
}

export function representativeReady(v: RepresentativeInput): boolean {
  return v.role === "self" || (!!v.name.trim() && !!v.email.trim());
}

export function representativePayload(v: RepresentativeInput) {
  if (v.role === "self") return {};
  return {
    requester_role: v.role as DsrCase["requester_role"],
    representative_name: v.name.trim(),
    representative_email: v.email.trim(),
    representative_relationship: v.relationship.trim() || null,
  };
}

// ── A representative's authority ─────────────────────────────────────────────────

export function RepresentativeSummary({ kase }: { kase: DsrCase }) {
  if (!kase.requester_role || kase.requester_role === "self" || !kase.representative) return null;
  const tone = kase.authority_status === "verified" ? "ok" : kase.authority_status === "rejected" ? "bad" : "warn";
  return (
    <p className="small">
      Asked by <strong>{kase.representative.name}</strong> ({requesterRoleLabel(kase.requester_role)}
      {kase.representative.relationship ? `, ${kase.representative.relationship}` : ""}) ·{" "}
      <span className={`pill pill-${tone}`}>Authority: {kase.authority_status}</span>
    </p>
  );
}

export function AuthorityPanel({
  kase,
  busy,
  onDecide,
}: {
  kase: DsrCase;
  busy: boolean;
  onDecide: (p: { decision: "verified" | "rejected"; method: string | null; reference: string; note: string }) => void;
}) {
  const methods = AUTHORITY_METHODS[kase.requester_role ?? ""] ?? [];
  const [method, setMethod] = useState(methods[0]?.value ?? "");
  const [reference, setReference] = useState("");
  const [note, setNote] = useState("");
  const ready = note.trim().length >= 10;
  return (
    <section className="card dsr-subpanel" aria-label="Authority to act">
      <h3>Check their authority to act</h3>
      <p className="small muted">
        Nothing about the data principal is searched or disclosed until this is accepted.
        {kase.requester_role === "nominee" && " A nominee is accepted only if the principal's registered nomination names them."}
      </p>
      <label>
        What was checked
        <select value={method} onChange={(e) => setMethod(e.target.value)}>
          {methods.map((m) => <option key={m.value} value={m.value}>{m.label}</option>)}
        </select>
      </label>
      <label>
        Document reference
        <input value={reference} placeholder="certificate / order number" onChange={(e) => setReference(e.target.value)} />
      </label>
      <label>
        Note (what you saw)
        <textarea rows={2} value={note} onChange={(e) => setNote(e.target.value)} />
      </label>
      <div className="dsr-actions">
        <button
          disabled={busy || !ready || !reference.trim()}
          onClick={() => onDecide({ decision: "verified", method, reference, note })}
        >
          Accept authority
        </button>
        <button
          disabled={busy || !ready}
          onClick={() => onDecide({ decision: "rejected", method: null, reference, note })}
        >
          Reject (closes the case)
        </button>
      </div>
    </section>
  );
}

// ── Nomination ───────────────────────────────────────────────────────────────────

export function NominationPanel({
  busy,
  onRecord,
}: {
  busy: boolean;
  onRecord: (p: { action: "register" | "revoke"; nominee_name?: string; nominee_email?: string; nominee_relationship?: string }) => void;
}) {
  const [name, setName] = useState("");
  const [email, setEmail] = useState("");
  const [relationship, setRelationship] = useState("");
  return (
    <section className="card dsr-subpanel" aria-label="Nomination">
      <h3>Record the nomination</h3>
      <p className="small muted">
        The nominee may exercise the principal's rights after their death or incapacity (DPDP s.14).
        A new nomination replaces any earlier one.
      </p>
      <label>Nominee's name<input value={name} onChange={(e) => setName(e.target.value)} /></label>
      <label>Nominee's email<input type="email" value={email} onChange={(e) => setEmail(e.target.value)} /></label>
      <label>Relationship<input value={relationship} onChange={(e) => setRelationship(e.target.value)} /></label>
      <div className="dsr-actions">
        <button
          disabled={busy || !name.trim() || !email.trim()}
          onClick={() => onRecord({ action: "register", nominee_name: name, nominee_email: email, nominee_relationship: relationship })}
        >
          Register nominee
        </button>
        <button disabled={busy} onClick={() => onRecord({ action: "revoke" })}>
          Revoke current nomination
        </button>
      </div>
    </section>
  );
}

// ── Grievance outcome ────────────────────────────────────────────────────────────

export function ResolvePanel({ busy, onResolve }: { busy: boolean; onResolve: (note: string) => void }) {
  const [note, setNote] = useState("");
  return (
    <section className="card dsr-subpanel" aria-label="Complaint outcome">
      <h3>Record the outcome of the complaint</h3>
      <p className="small muted">Written for the requester: it is quoted in the response letter.</p>
      <textarea rows={3} value={note} onChange={(e) => setNote(e.target.value)} />
      <div className="dsr-actions">
        <button disabled={busy || note.trim().length < 10} onClick={() => onResolve(note)}>
          Record outcome
        </button>
      </div>
    </section>
  );
}

// ── Processors ───────────────────────────────────────────────────────────────────

export function ProcessorsTab({
  caseId,
  busy,
  refreshKey,
  onUpdate,
}: {
  caseId: string;
  busy: boolean;
  refreshKey: number;
  onUpdate: (taskId: string, p: { status: "notified" | "confirmed" | "not_applicable"; contact?: string; note?: string }) => void;
}) {
  const [tasks, setTasks] = useState<DsrProcessorTask[] | null>(null);
  const [context, setContext] = useState<{ activities: DsrProcessingActivity[]; undocumented: { source: string; table: string }[] } | null>(null);
  useEffect(() => {
    let live = true;
    dsrApi.listProcessorTasks(caseId).then((t) => { if (live) setTasks(t); }).catch(() => { if (live) setTasks([]); });
    dsrApi.getProcessingContext(caseId).then((c) => { if (live) setContext(c); }).catch(() => { if (live) setContext(null); });
    return () => { live = false; };
  }, [caseId, refreshKey]);

  return (
    <div>
      <h4>How this data is used (approved processing records)</h4>
      {!context || (context.activities.length === 0 && context.undocumented.length === 0) ? (
        <p className="muted">Nothing found for this case yet.</p>
      ) : (
        <ul>
          {context.activities.map((a) => (
            <li key={`${a.source}-${a.processing_activity}`}>
              <strong>{a.processing_activity}</strong> ({a.tables.join(", ")}) — {a.purpose ?? "purpose not recorded"}
              {a.processors.length > 0 && <> · shared with {a.processors.map((p) => p.name).join(", ")}</>}
            </li>
          ))}
          {context.undocumented.map((u) => (
            <li key={`${u.source}/${u.table}`} className="muted">
              {u.source}/{u.table}: no approved processing record covers this table — add it in ROPA.
            </li>
          ))}
        </ul>
      )}

      <h4>Processors that must also act</h4>
      {tasks === null && <p className="muted">Loading…</p>}
      {tasks?.length === 0 && (
        <p className="muted">None: no verified erasure or correction of data shared with a processor.</p>
      )}
      {tasks && tasks.length > 0 && (
        <table className="data">
          <thead>
            <tr><th>Processor</th><th>Must</th><th>Data</th><th>Status</th><th /></tr>
          </thead>
          <tbody>
            {tasks.map((t) => (
              <ProcessorRow key={t.id} task={t} busy={busy} onUpdate={(p) => onUpdate(t.id, p)} />
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}

function ProcessorRow({
  task,
  busy,
  onUpdate,
}: {
  task: DsrProcessorTask;
  busy: boolean;
  onUpdate: (p: { status: "notified" | "confirmed" | "not_applicable"; contact?: string; note?: string }) => void;
}) {
  const [contact, setContact] = useState(task.contact ?? "");
  const [note, setNote] = useState("");
  const tone = task.status === "confirmed" ? "ok" : task.status === "pending" ? "warn" : "muted";
  return (
    <tr>
      <td>{task.processor_name}{task.processor_role ? ` (${task.processor_role})` : ""}</td>
      <td>{task.operation === "erase" ? "Delete" : "Correct"}</td>
      <td className="small">{task.data_shared.join(", ") || task.tables.join(", ")}</td>
      <td>
        <span className={`pill pill-${tone}`}>{task.status.replace("_", " ")}</span>
        {task.confirmed_at && <div className="small muted">confirmed {formatDate(task.confirmed_at)}</div>}
      </td>
      <td>
        {task.status !== "confirmed" && task.status !== "not_applicable" && (
          <div className="dsr-inline-form">
            <input value={contact} placeholder="who was told (email / ticket)" onChange={(e) => setContact(e.target.value)} />
            <input value={note} placeholder="note" onChange={(e) => setNote(e.target.value)} />
            <button disabled={busy || (!contact.trim() && note.trim().length < 10)}
              onClick={() => onUpdate({ status: "notified", contact, note })}>Told</button>
            <button disabled={busy || note.trim().length < 10}
              onClick={() => onUpdate({ status: "confirmed", contact, note })}>Confirmed</button>
            <button disabled={busy || note.trim().length < 10}
              onClick={() => onUpdate({ status: "not_applicable", note })}>Not applicable</button>
          </div>
        )}
      </td>
    </tr>
  );
}

// ── Messages ─────────────────────────────────────────────────────────────────────

export function MessagesTab({
  caseId,
  refreshKey,
  canResend,
  busy,
  onResend,
}: {
  caseId: string;
  refreshKey: number;
  canResend: boolean;
  busy: boolean;
  onResend: () => void;
}) {
  const [rows, setRows] = useState<DsrNotification[] | null>(null);
  useEffect(() => {
    let live = true;
    dsrApi.listNotifications(caseId).then((r) => { if (live) setRows(r); }).catch(() => { if (live) setRows([]); });
    return () => { live = false; };
  }, [caseId, refreshKey]);
  const label: Record<string, string> = {
    acknowledgement: "Acknowledgement",
    verification_code: "Verification code",
    response: "Response letter",
  };
  return (
    <div>
      {rows === null && <p className="muted">Loading…</p>}
      {rows?.length === 0 && <p className="muted">No message has been sent for this case.</p>}
      {rows && rows.length > 0 && (
        <table className="data">
          <thead><tr><th>When</th><th>Message</th><th>To</th><th>Result</th></tr></thead>
          <tbody>
            {rows.map((n) => (
              <tr key={n.id}>
                <td>{formatDate(n.created_at)}</td>
                <td>{label[n.kind] ?? n.kind}</td>
                <td>{n.recipient ?? "—"}</td>
                <td>
                  <span className={`pill pill-${n.status === "sent" ? "ok" : n.status === "failed" ? "bad" : "muted"}`}>
                    {n.status === "not_configured" ? "not sent" : n.status}
                  </span>
                  {n.reason && <div className="small muted">{n.reason}</div>}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {canResend && (
        <div className="dsr-actions">
          <button disabled={busy} onClick={onResend}>Email the letter again</button>
        </div>
      )}
    </div>
  );
}
