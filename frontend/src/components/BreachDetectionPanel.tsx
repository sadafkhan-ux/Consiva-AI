// Breach Detection panel, shown at the top of the Breach tab.
//
// Alerts are always SUSPECTED. Nothing here opens a Breach Response incident on its own:
// a person clicks "Open incident", and the incident then appears in the list below.

import { useCallback, useEffect, useState } from "react";
import {
  detection,
  type Canary,
  type DetectionAlert,
  type DetectionRule,
  type DetectionSignal,
  type DetectionSource,
  type EvidenceRequest,
  type SourceHealth,
  type SourceReadiness,
} from "../api/breachDetection";

type View = "alerts" | "sources" | "rules" | "canaries" | "context";

const SOURCE_KINDS = ["postgres", "sqlserver", "mysql", "rds", "azure_sql", "cloud_sql", "gdrive", "m365",
  "salesforce", "crm", "s3", "hims", "other"];

const SEV_COLOR: Record<string, string> = {
  critical: "#b91c1c", high: "#c2410c", medium: "#a16207", low: "#4b5563",
};

function when(v: string | null | undefined) {
  // Labelled with the zone (e.g. GMT+5:30) so it reads the same as the alert summary,
  // which is written in the client's local time from the context form.
  return v ? new Date(v).toLocaleString(undefined, { timeZoneName: "short" }) : "—";
}

function Sev({ s }: { s: string }) {
  return (
    <span style={{ color: "#fff", background: SEV_COLOR[s] ?? "#4b5563", borderRadius: 4,
      padding: "1px 6px", fontSize: 12, textTransform: "uppercase" }}>{s}</span>
  );
}

export function BreachDetectionPanel({ onIncidentOpened }: { onIncidentOpened: (agent4Id: string) => void }) {
  const [view, setView] = useState<View>("alerts");
  const [alerts, setAlerts] = useState<DetectionAlert[]>([]);
  const [selected, setSelected] = useState<(DetectionAlert & { signals: DetectionSignal[] }) | null>(null);
  const [evidence, setEvidence] = useState<EvidenceRequest[]>([]);
  const [sources, setSources] = useState<DetectionSource[]>([]);
  const [readiness, setReadiness] = useState<SourceReadiness[]>([]);
  const [health, setHealth] = useState<SourceHealth[]>([]);
  const [rules, setRules] = useState<DetectionRule[]>([]);
  const [canaries, setCanaries] = useState<Canary[]>([]);
  const [contextText, setContextText] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [newToken, setNewToken] = useState<DetectionSource | null>(null);

  // Forms
  const [srcName, setSrcName] = useState("");
  const [srcKind, setSrcKind] = useState("postgres");
  const [srcDelivery, setSrcDelivery] = useState("collector");
  const [canKind, setCanKind] = useState("record");
  const [canId, setCanId] = useState("");
  const [canPlace, setCanPlace] = useState("");
  const [fpReason, setFpReason] = useState("");
  const [evSource, setEvSource] = useState("");

  const run = useCallback(async (fn: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await fn();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }, []);

  const loadAlerts = useCallback(() => run(async () => setAlerts(await detection.listAlerts())), [run]);
  const loadSources = useCallback(() => run(async () => {
    const [s, r, h] = await Promise.all([detection.listSources(), detection.readiness(), detection.health()]);
    setSources(s); setReadiness(r); setHealth(h);
  }), [run]);

  useEffect(() => {
    void loadAlerts();
    const t = setInterval(() => { detection.listAlerts().then(setAlerts).catch(() => undefined); }, 30_000);
    return () => clearInterval(t);
  }, [loadAlerts]);

  useEffect(() => {
    if (view === "sources") void loadSources();
    if (view === "rules") void run(async () => setRules(await detection.rules()));
    if (view === "canaries") void run(async () => setCanaries(await detection.canaries()));
    if (view === "context") void run(async () => setContextText(JSON.stringify(await detection.getContext(), null, 2)));
  }, [view, loadSources, run]);

  const openAlert = (id: string) => run(async () => {
    const [a, ev] = await Promise.all([detection.getAlert(id), detection.listEvidence(id)]);
    setSelected(a); setEvidence(ev); setFpReason("");
    if (!sources.length) setSources(await detection.listSources());
  });

  const refreshSelected = async (id: string) => {
    const [a, ev, list] = await Promise.all([detection.getAlert(id), detection.listEvidence(id), detection.listAlerts()]);
    setSelected(a); setEvidence(ev); setAlerts(list);
  };

  const openCount = alerts.filter((a) => ["open", "escalated"].includes(a.status)).length;

  return (
    <section className="section">
      <h2>Breach detection {openCount > 0 && <Sev s={`${openCount} open`} />}</h2>
      <p className="hint">
        Watches activity logs from connected sources and raises <b>suspected</b> breach alerts. It detects
        and alerts only: it does not block or contain anything. An alert becomes an incident only when
        someone clicks <i>Open incident</i>.
      </p>
      <div style={{ display: "flex", gap: 6, flexWrap: "wrap", marginBottom: 8 }}>
        {(["alerts", "sources", "rules", "canaries", "context"] as View[]).map((v) => (
          <button key={v} type="button" className={view === v ? undefined : "secondary"} onClick={() => setView(v)}>
            {v === "context" ? "Context form" : v[0].toUpperCase() + v.slice(1)}
          </button>
        ))}
      </div>
      {error && <div className="banner banner-error">{error}</div>}
      {notice && <div className="banner banner-ok">{notice}</div>}

      {view === "alerts" && (
        <div style={{ display: "flex", gap: 16, flexWrap: "wrap" }}>
          <div style={{ flex: "1 1 320px", minWidth: 0 }}>
            {alerts.length === 0 && <p className="hint">No alerts. Connect a source under Sources to start.</p>}
            <ul style={{ listStyle: "none", padding: 0, margin: 0 }}>
              {alerts.map((a) => (
                <li key={a.id}>
                  <button type="button" onClick={() => openAlert(a.id)}
                    style={{ width: "100%", textAlign: "left", marginBottom: 4,
                      fontWeight: selected?.id === a.id ? 600 : 400 }}>
                    <Sev s={a.severity} /> {a.reference} · {a.title}
                    <br />
                    <small>{a.status} · {a.actor ?? "unknown"} · {when(a.last_event_at)}</small>
                  </button>
                </li>
              ))}
            </ul>
          </div>
          {selected && (
            <div style={{ flex: "2 1 420px", minWidth: 0 }}>
              <h3><Sev s={selected.severity} /> {selected.reference} — score {Math.round(selected.score)}/100</h3>
              <p><b>Status:</b> {selected.status}
                {selected.agent4_incident_id && <> · opened as an incident</>}</p>
              <pre style={{ whiteSpace: "pre-wrap", fontSize: 13 }}>{selected.summary}</pre>
              {selected.summary_method === "llm" && <p className="hint">Summary written by an AI model; the signals below are the record.</p>}
              <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                <button type="button" disabled={busy || !!selected.acknowledged_at}
                  onClick={() => run(async () => { await detection.ack(selected.id); await refreshSelected(selected.id); })}>
                  Acknowledge
                </button>
                <button type="button" disabled={busy || ["false_positive", "dismissed"].includes(selected.status)}
                  onClick={() => run(async () => {
                    const r = await detection.openIncident(selected.id);
                    await refreshSelected(selected.id);
                    setNotice(`Opened as Breach Response incident ${r.agent4_reference ?? ""}.`);
                    onIncidentOpened(r.agent4_incident_id);
                  })}>
                  {selected.agent4_incident_id ? "Go to incident" : "Open incident"}
                </button>
                <button type="button" disabled={busy}
                  onClick={() => run(async () => { await detection.summarise(selected.id); await refreshSelected(selected.id); })}>
                  AI summary
                </button>
              </div>
              {!selected.agent4_incident_id && (
                <div style={{ display: "flex", gap: 6, flexWrap: "wrap", marginTop: 8 }}>
                  <input placeholder="Why this is not a breach" value={fpReason} onChange={(e) => setFpReason(e.target.value)}
                    style={{ flex: "1 1 220px" }} />
                  <button type="button" disabled={busy || fpReason.trim().length < 3}
                    onClick={() => run(async () => { await detection.feedback(selected.id, "false_positive", fpReason); await refreshSelected(selected.id); })}>
                    False positive
                  </button>
                  <button type="button" disabled={busy || fpReason.trim().length < 3}
                    onClick={() => run(async () => { await detection.feedback(selected.id, "benign_expected", fpReason); await refreshSelected(selected.id); })}>
                    Expected activity
                  </button>
                </div>
              )}
              <h4>Signals</h4>
              <table className="table" style={{ width: "100%", fontSize: 13 }}>
                <thead><tr><th>Time</th><th>Rule</th><th>Severity</th><th>What was seen</th></tr></thead>
                <tbody>
                  {selected.signals.map((s) => (
                    <tr key={s.id} style={{ opacity: s.suppressed ? 0.5 : 1 }}>
                      <td>{when(s.occurred_at)}</td>
                      <td>{s.rule_id ?? s.detector} {s.attack_technique && <small>({s.attack_technique})</small>}</td>
                      <td><Sev s={s.severity} /></td>
                      <td>{s.reason}{s.suppressed && <small> — suppressed: {s.suppressed_reason}</small>}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              <h4>Raw log evidence</h4>
              <p className="hint">Raw lines stay at the client. Ask the collector for this alert's window only when needed.</p>
              <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                <select value={evSource} onChange={(e) => setEvSource(e.target.value)}>
                  <option value="">Choose a collector source</option>
                  {sources.filter((s) => s.delivery === "collector").map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}
                </select>
                <button type="button" disabled={busy || !evSource}
                  onClick={() => run(async () => { await detection.requestEvidence(selected.id, evSource); await refreshSelected(selected.id); })}>
                  Request log lines
                </button>
              </div>
              {evidence.map((r) => (
                <details key={r.id} style={{ marginTop: 6 }}>
                  <summary>{r.status} · {r.line_count} lines · {when(r.window_start)} – {when(r.window_end)}
                    {r.secrets_redacted && " · secrets redacted"}{r.error && ` · ${r.error}`}</summary>
                  <pre style={{ whiteSpace: "pre-wrap", fontSize: 12, maxHeight: 300, overflow: "auto" }}>
                    {(r.lines ?? []).join("\n")}
                  </pre>
                </details>
              ))}
            </div>
          )}
        </div>
      )}

      {view === "sources" && (
        <div>
          <form className="dsr-intake" onSubmit={(e) => {
            e.preventDefault();
            void run(async () => {
              const s = await detection.registerSource(srcName.trim(), srcKind, srcDelivery);
              setNewToken(s.collector_token ? s : null);
              setSrcName("");
              await loadSources();
            });
          }}>
            <label>Name (use the ROPA source name for a database)
              <input value={srcName} onChange={(e) => setSrcName(e.target.value)} placeholder="crm-postgres" />
            </label>
            <label>Kind
              <select value={srcKind} onChange={(e) => setSrcKind(e.target.value)}>
                {SOURCE_KINDS.map((k) => <option key={k}>{k}</option>)}
              </select>
            </label>
            <label>Delivery
              <select value={srcDelivery} onChange={(e) => setSrcDelivery(e.target.value)}>
                <option value="collector">collector</option>
                <option value="api_poll">api_poll</option>
                <option value="direct">direct</option>
              </select>
            </label>
            <button type="submit" disabled={busy || srcName.trim().length < 1}>Register source</button>
          </form>
          {newToken && (
            <div className="hint" style={{ border: "1px solid #c2410c", padding: 8, marginTop: 8 }}>
              <b>Copy these now — the token is shown only once.</b><br />
              CONSIVA_ORG_ID={newToken.org_id}<br />
              CONSIVA_SOURCE_ID={newToken.id}<br />
              CONSIVA_TOKEN=<code>{newToken.collector_token}</code>
            </div>
          )}
          <div style={{ display: "flex", gap: 6, margin: "8px 0" }}>
            <button type="button" disabled={busy} onClick={() => run(async () => {
              const r = await detection.healthCheck();
              setNotice(`Health check: ${r.gap_alerts.length} monitoring-gap alert(s), ${r.escalated} escalated.`);
              await loadSources();
            })}>Run health check</button>
          </div>
          {readiness.map((r) => {
            const h = health.find((x) => x.source_id === r.source_id);
            return (
              <details key={r.source_id} open={r.audit_status !== "on"} style={{ marginBottom: 8 }}>
                <summary>
                  <b>{r.name}</b> · audit {r.audit_status}
                  {h && <> · {h.silent ? "silent" : "receiving"} · {h.events_last_hour} events/h · last batch {when(h.last_batch_at)}</>}
                </summary>
                <p><b>Can see:</b> {r.can_see}<br /><b>Cannot see:</b> {r.cannot_see}</p>
                {r.fix_steps.length > 0 && (
                  <ol>{r.fix_steps.map((s, i) => <li key={i}>{s}</li>)}</ol>
                )}
              </details>
            );
          })}
        </div>
      )}

      {view === "rules" && (
        <table className="table" style={{ width: "100%", fontSize: 13 }}>
          <thead><tr><th>On</th><th>ID</th><th>Rule</th><th>Severity</th><th>ATT&CK</th><th>Sources</th></tr></thead>
          <tbody>
            {rules.map((r) => (
              <tr key={r.rule_id}>
                <td><input type="checkbox" checked={r.enabled} disabled={busy}
                  onChange={(e) => run(async () => { await detection.setRule(r.rule_id, e.target.checked); setRules(await detection.rules()); })} /></td>
                <td>{r.rule_id}</td><td>{r.title}</td><td><Sev s={r.severity} /></td>
                <td>{r.attack_technique}</td><td>{r.sources}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      {view === "canaries" && (
        <div>
          <form className="dsr-intake" onSubmit={(e) => {
            e.preventDefault();
            void run(async () => { await detection.addCanary(canKind, canId.trim(), canPlace.trim()); setCanId(""); setCanPlace(""); setCanaries(await detection.canaries()); });
          }}>
            <label>Kind
              <select value={canKind} onChange={(e) => setCanKind(e.target.value)}>
                <option value="record">record (fake person's email/phone)</option>
                <option value="db_user">db_user (fake DB login)</option>
                <option value="api_key">api_key (fake key fingerprint)</option>
              </select>
            </label>
            <label>Identifier<input value={canId} onChange={(e) => setCanId(e.target.value)} placeholder="priya.canary@…" /></label>
            <label>Placed in<input value={canPlace} onChange={(e) => setCanPlace(e.target.value)} placeholder="public.customers" /></label>
            <button type="submit" disabled={busy || canId.trim().length < 3}>Add canary</button>
          </form>
          <table className="table" style={{ width: "100%", fontSize: 13, marginTop: 8 }}>
            <thead><tr><th>Kind</th><th>Identifier</th><th>Placed in</th><th>Verified</th><th>Last hit</th><th /></tr></thead>
            <tbody>
              {canaries.map((c) => (
                <tr key={c.id}>
                  <td>{c.kind}</td><td>{c.identifier}</td><td>{c.placed_in ?? "—"}</td>
                  <td>{when(c.last_verified_at)}</td>
                  <td style={{ color: c.last_hit_at ? SEV_COLOR.critical : undefined }}>{when(c.last_hit_at)}</td>
                  <td><button type="button" disabled={busy}
                    onClick={() => run(async () => { await detection.verifyCanary(c.id); setCanaries(await detection.canaries()); })}>
                    Mark verified</button></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {view === "context" && (
        <div>
          <p className="hint">
            What is normal here: service accounts and what each does, scheduled jobs, maintenance windows, admin
            users, office/VPN IP prefixes, business hours (local time, utc_offset_minutes) and the escalation
            chain (level 1 security contact, 2 DPO, 3 CTO/CISO).
          </p>
          <textarea rows={18} style={{ width: "100%", fontFamily: "monospace", fontSize: 12 }}
            value={contextText} onChange={(e) => setContextText(e.target.value)} />
          <button type="button" disabled={busy} onClick={() => run(async () => {
            let parsed: Record<string, unknown>;
            try { parsed = JSON.parse(contextText); } catch { throw new Error("The context form is not valid JSON."); }
            setContextText(JSON.stringify(await detection.putContext(parsed), null, 2));
            setNotice("Context saved.");
          })}>Save context</button>
        </div>
      )}
    </section>
  );
}
