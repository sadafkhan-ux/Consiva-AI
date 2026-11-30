import { useCallback, useEffect, useRef, useState } from "react";
import {
  dsrApi,
  type ActiveCaseSummary,
  type DsrAction,
  type DsrAuditEntry,
  type DsrCase,
  type DsrEvidence,
  type DsrExecution,
  type DsrPlan,
  type DsrResponseDoc,
  type DsrSearchRun,
  type DsrSelection,
  type IdentityChallenge,
  type ManualVerificationMethod,
} from "../api/dsr";
import {
  CaseId,
  CodeEntry,
  CodePanel,
  DuplicateNotice,
  ManualVerifyForm,
  Notice,
  SourceWarning,
  TypeSelector,
  WhyDisabled,
} from "./dsrShared";
import {
  canDraftResponse,
  caseStatusLabel,
  identityLabel,
  identityVerified,
  needsTypeSelection,
  searchState,
  statusTone,
  stepForCase,
  useSourceStatus,
  visibleEvidence,
  wrongCodeMessage,
  type WizardStep,
} from "./dsrLogic";

/**
 * Agent 3 — email-first data subject request.
 *
 * One email in, then a decision per record found. The screens map one-to-one onto
 * the backend's own case lifecycle rather than onto a wizard invented here: each
 * step advances only because the server said the case moved, and `allowed_transitions`
 * (computed from the same state machine the server enforces) decides what is
 * offered. Nothing is optimistically advanced, and no progress is shown that the
 * backend did not report.
 *
 * The underlying DSR case is unchanged — it is created behind the email lookup, and
 * every artefact (evidence, plan, approvals, executions, audit) still hangs off it.
 */

type Step = WizardStep;

/** What "Find my data" asks for. The wording is recorded on the case; the TYPE is set explicitly
 *  afterwards (see findMyData), because this sentence is not something the keyword classifier is
 *  meant to recognise -- it classified as "other" and sent every case to review. */
const FIND_MY_DATA_TEXT =
  "Self-service data request: the requester asked to see what personal data is " +
  "held about them and will choose an action for each record found.";

const SELECTIONS: { value: DsrSelection; label: string; tone: string; hint: string }[] = [
  { value: "keep", label: "Keep", tone: "ok", hint: "Leave this record exactly as it is" },
  { value: "delete", label: "Delete", tone: "bad", hint: "Erase this record — needs approval" },
  { value: "correct", label: "Correct", tone: "warn", hint: "Change a value — needs approval" },
  { value: "export", label: "Export", tone: "info", hint: "Include this record in the response" },
  { value: "review", label: "Review", tone: "muted", hint: "Ask a person to decide" },
];

/** Values are masked by default. A reviewer can reveal one, but the page does not
 *  open showing somebody's address and phone number to whoever walks past. */
function mask(value: unknown): string {
  const text = value === null || value === undefined ? "" : String(value);
  if (!text) return "—";
  if (text.includes("@")) {
    const [local, domain] = text.split("@");
    return `${local.slice(0, 2)}${"•".repeat(Math.max(local.length - 2, 3))}@${domain}`;
  }
  if (text.length <= 4) return "•".repeat(text.length);
  return `${"•".repeat(Math.max(text.length - 4, 4))}${text.slice(-4)}`;
}

interface Props {
  /** A case to resume (from the address after a reload). Read once, on mount. */
  initialCaseId?: string | null;
  /** Reports the open case so the address can follow it. */
  onCaseChange?: (id: string | null) => void;
  onOpenConfig?: () => void;
  /** Open an existing case in the All cases view. */
  onOpenCase?: (id: string) => void;
}

export function DsrEmailFirst({ initialCaseId = null, onCaseChange, onOpenConfig, onOpenCase }: Props = {}) {
  const [step, setStep] = useState<Step>("email");
  const [email, setEmail] = useState("");
  const [kase, setKase] = useState<DsrCase | null>(null);
  const [runs, setRuns] = useState<DsrSearchRun[]>([]);
  const [evidence, setEvidence] = useState<DsrEvidence[]>([]);
  const [plan, setPlan] = useState<DsrPlan | null>(null);
  const [executions, setExecutions] = useState<DsrExecution[]>([]);
  const [response, setResponse] = useState<DsrResponseDoc | null>(null);
  const [audit, setAudit] = useState<DsrAuditEntry[]>([]);
  const [choices, setChoices] = useState<Record<string, DsrSelection>>({});
  const [corrections, setCorrections] = useState<Record<string, Record<string, string>>>({});
  const [revealed, setRevealed] = useState<Record<string, boolean>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [showAudit, setShowAudit] = useState(false);
  const [issued, setIssued] = useState<IdentityChallenge | null>(null);
  const [showManual, setShowManual] = useState(false);
  const [duplicates, setDuplicates] = useState<ActiveCaseSummary[] | null>(null);
  // The refusal the backend gave when a search could not start (no source, identity, ...).
  const [searchBlock, setSearchBlock] = useState<string | null>(null);
  const sources = useSourceStatus();
  const poll = useRef<number | null>(null);

  useEffect(() => () => { if (poll.current) window.clearInterval(poll.current); }, []);

  const refresh = useCallback(async (id: string) => {
    const [c, results, p, ex, resp] = await Promise.all([
      dsrApi.getCase(id),
      dsrApi.getResults(id).catch(() => ({ search_runs: [], evidence: [] })),
      dsrApi.getPlan(id).catch(() => null),
      dsrApi.getExecutions(id).catch(() => []),
      dsrApi.getResponse(id).catch(() => null),
    ]);
    setKase(c); setRuns(results.search_runs); setEvidence(results.evidence);
    setPlan(p); setExecutions(ex); setResponse(resp);
    return c;
  }, []);

  // The address follows the open case, so a reload can come back to it.
  useEffect(() => { onCaseChange?.(kase?.id ?? null); }, [kase?.id]); // eslint-disable-line react-hooks/exhaustive-deps

  // Resume a case named in the address. The position comes from what the backend says about it.
  useEffect(() => {
    if (!initialCaseId) return;
    let alive = true;
    (async () => {
      try {
        const c = await refresh(initialCaseId);
        if (!alive) return;
        const resumeAt = stepForCase(c);
        setStep(resumeAt);
        if (resumeAt === "searching") watchSearch(initialCaseId);
      } catch (err) {
        if (alive) setError(err instanceof Error ? err.message : "Could not reopen that case.");
      }
    })();
    return () => { alive = false; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [initialCaseId]);

  async function run<T>(label: string, fn: () => Promise<T>): Promise<T | null> {
    setBusy(true); setError(null); setNote(null);
    try { const out = await fn(); setNote(label); return out; }
    catch (err) { setError(err instanceof Error ? err.message : `${label} failed.`); return null; }
    finally { setBusy(false); }
  }

  // ── 1. Email ───────────────────────────────────────────────────────────────
  async function findMyData(e: React.FormEvent, overrideReason?: string) {
    e.preventDefault();
    const address = email.trim().toLowerCase();
    if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(address)) {
      setError("Enter a valid email address."); return;
    }
    setBusy(true); setError(null); setNote(null);
    try {
      // One open case per requester unless a person says otherwise. A failed lookup does not
      // block intake: the backend refuses a duplicate itself, so this only saves a round trip.
      if (!overrideReason) {
        const open = await dsrApi.activeCases(address).catch(() => [] as ActiveCaseSummary[]);
        if (open.length > 0) { setDuplicates(open); return; }
      }
      setDuplicates(null);
      const created = await dsrApi.createCase({
        // The case still records what was asked for, in words -- the email is the
        // lookup key, not a replacement for the request itself.
        raw_request: FIND_MY_DATA_TEXT,
        requester_email: address,
        ...(overrideReason ? { duplicate_override_reason: overrideReason } : {}),
      });
      // "Find my data" IS an access request, so say so through the classification endpoint rather
      // than leaving the case as "other" (which routes it to review and blocks the flow). This
      // does not bypass identity verification or source authorisation -- both still apply.
      let opened = created;
      try {
        opened = await dsrApi.classify(created.id, "access");
        setNote("Case opened as an access request.");
      } catch (err) {
        setError(
          `The case was opened, but it could not be set as an access request: ${
            err instanceof Error ? err.message : "unknown error"
          }. You can set the type from All cases.`,
        );
      }
      setKase(opened); setStep("verify");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Case opened failed.");
    } finally {
      setBusy(false);
    }
  }

  // ── 2. Verify ──────────────────────────────────────────────────────────────
  function afterIdentityChecked(out: { satisfied: boolean; case: DsrCase }) {
    setKase(out.case);
    if (out.satisfied) {
      setIssued(null); setShowManual(false);
      void startSearch(out.case.id);
    }
  }

  async function verifyManually(v: { method: ManualVerificationMethod; reference: string; note: string }) {
    if (!kase) return;
    const out = await run("Identity verified.", () =>
      dsrApi.verifyIdentity(kase.id, {
        manual: true, method: v.method, reference: v.reference, evidence_note: v.note,
      }),
    );
    if (out) afterIdentityChecked(out);
  }

  async function generateCode() {
    if (!kase) return;
    const out = await run("Code generated. No email was sent -- give it to the requester.", () =>
      dsrApi.startChallenge(kase.id),
    );
    if (out) setIssued(out);
    await refresh(kase.id).catch(() => null);
  }

  async function submitCode(code: string) {
    if (!kase) return;
    const out = await run("Code checked.", () => dsrApi.verifyIdentity(kase.id, { challenge: code }));
    if (!out) return;
    afterIdentityChecked(out);
    if (out.satisfied) return;
    setNote(null);
    setError(wrongCodeMessage(out));
  }

  // ── 3. Search ──────────────────────────────────────────────────────────────
  function watchSearch(id: string) {
    if (poll.current) window.clearInterval(poll.current);
    poll.current = window.setInterval(async () => {
      const c = await refresh(id).catch(() => null);
      if (!c) return;
      // The backend decides when the search is done; this only watches for it.
      if (c.status !== "searching") {
        if (poll.current) window.clearInterval(poll.current);
        poll.current = null;
        setNote(null);
        setStep("data");
      }
    }, 2000);
  }

  async function startSearch(id: string) {
    setSearchBlock(null); setError(null); setNote(null); setStep("searching");
    setBusy(true);
    try {
      const out = await dsrApi.startSearch(id);
      setKase(out.case);
      if (out.triaged || !out.job_id) {
        // Sent to a person instead of searched. Nothing was searched, and the data step says so.
        await refresh(id).catch(() => null);
        setStep("data");
        return;
      }
      watchSearch(id);
    } catch (err) {
      // The backend refused (no source connected, identity, ...). That refusal IS the result:
      // show it as it is on the data step, where it is not mistaken for "searched, found nothing".
      setSearchBlock(err instanceof Error ? err.message : "The search could not be started.");
      await refresh(id).catch(() => null);
      setStep("data");
    } finally {
      setBusy(false);
    }
  }

  async function applyType(type: string) {
    if (!kase) return;
    const out = await run("Request type set.", () => dsrApi.classify(kase.id, type));
    if (out) { setKase(out); setSearchBlock(null); await refresh(kase.id); }
  }

  // ── 4/5. Data + per-record action ──────────────────────────────────────────
  function choose(id: string, action: DsrSelection) {
    setChoices((prev) => ({ ...prev, [id]: action }));
  }

  const counts = SELECTIONS.reduce<Record<string, number>>((acc, s) => {
    acc[s.value] = Object.values(choices).filter((c) => c === s.value).length;
    return acc;
  }, {});
  const decided = Object.keys(choices).length;

  // ── 6. Review → build the plan on the server ───────────────────────────────
  async function submitForApproval() {
    if (!kase) return;
    const payload = shownEvidence
      .filter((e) => choices[e.id])
      .map((e) => ({
        evidence_id: e.id,
        action: choices[e.id],
        corrections: choices[e.id] === "correct" ? corrections[e.id] : undefined,
      }));
    const built = await run("Plan submitted for approval.", () =>
      dsrApi.buildPlan(kase.id, payload),
    );
    if (built) { setPlan(built); await refresh(kase.id); setStep("approval"); }
  }

  // ── 7/8. Approval + execution ──────────────────────────────────────────────
  async function decide(action: DsrAction, decision: "approved" | "rejected") {
    if (!kase) return;
    const needsReason = decision === "rejected" || action.risk === "high";
    const reason = needsReason
      ? window.prompt(`Reason for ${decision} (required for ${action.risk}-risk actions):`)
      : null;
    if (needsReason && !reason) return;
    const out = await run(`Action ${decision}.`, () =>
      dsrApi.decideAction(kase.id, action.id, decision, reason),
    );
    if (out) { setKase(out.case); setPlan(await dsrApi.getPlan(kase.id)); }
  }

  async function execute() {
    if (!kase) return;
    const ok = await run("Execution queued.", () => dsrApi.execute(kase.id));
    if (!ok) return;
    if (poll.current) window.clearInterval(poll.current);
    poll.current = window.setInterval(async () => {
      const c = await refresh(kase.id).catch(() => null);
      if (c && c.status !== "executing" && c.status !== "approved") {
        if (poll.current) window.clearInterval(poll.current);
        poll.current = null;
        setStep("result");
      }
    }, 2000);
  }

  async function generateResponse() {
    if (!kase) return;
    const doc = await run("Response generated.", () => dsrApi.generateResponse(kase.id));
    if (doc) setResponse(doc);
  }

  async function loadAudit() {
    if (!kase) return;
    setAudit(await dsrApi.getAudit(kase.id));
    setShowAudit(true);
  }

  function startOver() {
    if (poll.current) window.clearInterval(poll.current);
    setStep("email"); setEmail(""); setKase(null); setEvidence([]); setRuns([]);
    setPlan(null); setExecutions([]); setResponse(null); setChoices({});
    setCorrections({}); setRevealed({}); setShowAudit(false); setError(null); setNote(null);
    setIssued(null); setShowManual(false); setDuplicates(null); setSearchBlock(null);
  }

  const identityOk = identityVerified(kase);
  const outcome = searchState(runs, evidence, kase?.status ?? "");
  const shownEvidence = visibleEvidence(runs, evidence);
  const drafting = kase ? canDraftResponse(kase, runs) : false;
  const codeReady = issued !== null || kase?.identity_status === "in_progress";

  // Grouped source → table → record, which is how a reviewer reads it.
  const grouped = shownEvidence.reduce<Record<string, Record<string, DsrEvidence[]>>>((acc, e) => {
    (acc[e.source] ??= {});
    (acc[e.source][e.table] ??= []).push(e);
    return acc;
  }, {});

  return (
    <div className="dsr ef">
      <ol className="stepper" aria-label="Progress">
        {(["email", "verify", "searching", "data", "review", "approval", "result"] as Step[])
          .map((s, i) => (
            <li key={s} className={step === s ? "now" : ""} aria-current={step === s ? "step" : undefined}>
              <span className="n">{i + 1}</span>
              <span>{s === "searching" ? "search" : s}</span>
            </li>
          ))}
      </ol>

      {error && <Notice tone="error">{error}</Notice>}
      {note && !error && <Notice tone="ok">{note}</Notice>}

      {kase && (
        <div className="case-strip">
          <span className="mono"><strong>{kase.reference}</strong></span>
          <span className={`pill pill-${statusTone(kase.status, kase.error_code)}`} title={kase.status}>
            {caseStatusLabel(kase)}
          </span>
          <span className={`pill pill-${identityOk ? "ok" : "warn"}`}>
            Identity: {identityLabel(kase.identity_status)}
          </span>
          {kase.error_code && <span className="pill pill-warn">{kase.error_code}</span>}
          {onOpenCase && (
            <button className="linkish" onClick={() => onOpenCase(kase.id)}>Open case details</button>
          )}
          <button className="linkish" onClick={startOver}>Start a new request</button>
          <CaseId id={kase.id} />
        </div>
      )}

      {/* ── 1. Email ─────────────────────────────────────────────────────── */}
      {step === "email" && (
        <section className="card hero">
          <h2>Find my data</h2>
          <p className="muted">
            Enter the email address the person gave you. Nothing is searched until their
            identity has been verified.
          </p>
          <SourceWarning status={sources} onOpenConfig={onOpenConfig} />
          <form className="email-form" onSubmit={(e) => void findMyData(e)}>
            <label htmlFor="dsr-email">Email address</label>
            <input
              id="dsr-email" type="email" value={email} autoComplete="off"
              placeholder="person@example.com"
              onChange={(e) => { setEmail(e.target.value); setDuplicates(null); }}
            />
            <button type="submit" disabled={busy || !email.trim()}>Find my data</button>
          </form>
          {duplicates && (
            <DuplicateNotice
              existing={duplicates}
              busy={busy}
              onOpen={(id) => (onOpenCase ? onOpenCase(id) : void refresh(id).then((c) => setStep(stepForCase(c))))}
              onProceed={(reason) => void findMyData({ preventDefault() {} } as React.FormEvent, reason)}
              onCancel={() => setDuplicates(null)}
            />
          )}
        </section>
      )}

      {/* ── 2. Verify ────────────────────────────────────────────────────── */}
      {step === "verify" && kase && (
        <section className="card hero">
          <h2>Verify the requester</h2>
          <p className="muted">
            This is a security boundary, not a formality. No record is read until it passes.
          </p>
          {needsTypeSelection(kase) && <TypeSelector busy={busy} onApply={(t) => void applyType(t)} />}
          <div className="dsr-actions">
            <button disabled={busy} onClick={() => void generateCode()}>Generate code</button>
            <button disabled={busy} aria-expanded={showManual} onClick={() => setShowManual((v) => !v)}>
              Verify manually
            </button>
          </div>
          <p className="small muted">
            Generate a code: it is emailed to the requester when a mail server is set up, otherwise
            it is shown here once for you to pass on. Manual verification records who checked what.
          </p>
          {issued && (
            <CodePanel
              challenge={issued.challenge} expiresAt={issued.expires_at} emailed={issued.emailed}
              deliverTo={issued.deliver_to} onDismiss={() => setIssued(null)}
            />
          )}
          <CodeEntry enabled={codeReady} busy={busy} onSubmit={(c) => void submitCode(c)} />
          {showManual && (
            <ManualVerifyForm busy={busy} onSubmit={(v) => void verifyManually(v)} onCancel={() => setShowManual(false)} />
          )}
        </section>
      )}

      {/* ── 3. Searching ─────────────────────────────────────────────────── */}
      {step === "searching" && (
        <section className="card hero">
          <h2>Searching connected systems…</h2>
          <p className="muted">
            Only sources an administrator has authorized for DSR, and only the columns
            they allow-listed.
          </p>
          <div className="bar"><span /></div>
        </section>
      )}

      {/* ── 4/5. Data found + action per record ──────────────────────────── */}
      {step === "data" && (
        <>
          <section className="card">
            <h2>Search results</h2>
            {runs.map((r) => (
              <p key={r.id} className="small muted">
                {r.source}: <strong>{r.status}</strong> · {r.matches} record(s) ·
                {" "}{r.tables_searched.join(", ") || "no tables"}
                {r.error_code && <> · <span className="pill pill-warn">{r.error_code}</span> {r.error_detail}</>}
              </p>
            ))}

            {outcome === "not_run" && kase && (
              <>
                <Notice tone="warn">
                  <strong>No search has been run for this case.</strong>{" "}
                  {searchBlock ?? kase.status_message}
                  {searchBlock && kase.status_message ? <> {kase.status_message}</> : null}
                  {kase.next_step && <> <strong>Next step:</strong> {kase.next_step}</>}
                </Notice>
                {needsTypeSelection(kase) && <TypeSelector busy={busy} onApply={(t) => void applyType(t)} />}
                <div className="dsr-actions">
                  <button
                    disabled={busy || !identityOk || !kase.allowed_transitions.includes("searching")}
                    onClick={() => void startSearch(kase.id)}
                  >
                    Start search
                  </button>
                </div>
                <WhyDisabled
                  reasons={[
                    !identityOk ? "Start search is off until the requester's identity is verified." : "",
                    identityOk && !kase.allowed_transitions.includes("searching")
                      ? "Start search is off while the case is in this state." : "",
                  ].filter(Boolean)}
                />
              </>
            )}

            {outcome === "running" && (
              <Notice tone="info">A search is in progress. Results appear here when it finishes.</Notice>
            )}

            {outcome === "failed" && kase && (
              <>
                <Notice tone="warn">
                  The search did not complete -- it failed with{" "}
                  {kase.error_code ?? "an unrecorded error"}
                  {kase.error_detail ? `: ${kase.error_detail}` : ""}. This is not the same as
                  finding no data; resolve the error above and start the search again.
                </Notice>
                <div className="dsr-actions">
                  <button disabled={busy} onClick={() => void startSearch(kase.id)}>Retry search</button>
                </div>
              </>
            )}

            {outcome === "partial" && kase && (
              <>
                <Notice tone="warn">
                  Some sources could not be searched, so these results are incomplete
                  {" "}({runs.filter((r) => r.status === "failed").map((r) => r.source).join(", ")}).
                  {" "}This is not the same as finding no data elsewhere.
                </Notice>
                <div className="dsr-actions">
                  <button disabled={busy} onClick={() => void startSearch(kase.id)}>Retry search</button>
                </div>
              </>
            )}

            {outcome === "no_match" && (
              <>
                <p className="muted">
                  No matching records found. The search completed in{" "}
                  {[...new Set(runs.map((r) => r.source))].join(", ")} and found no record for this email.
                  Nothing will be changed.
                </p>
                <div className="dsr-actions">
                  <button disabled={busy} onClick={() => setStep("result")}>Continue to the response</button>
                </div>
              </>
            )}
          </section>

          {Object.entries(grouped).map(([source, tables]) => (
            <section className="card" key={source}>
              <h2>{source}</h2>
              {Object.entries(tables).map(([table, rows]) => (
                <div key={table} className="table-group">
                  <h3>
                    {table} <span className="count">{rows.length} record(s)</span>
                    {/* One category per table is enough -- every row here matched the
                        same column, so repeating it per record would be noise. */}
                    {rows[0]?.ropa_category && (
                      <span className="pill pill-pd">{rows[0].ropa_category}</span>
                    )}
                  </h3>
                  {rows.map((e) => (
                    <div className="record" key={e.id}>
                      <div className="fields">
                        {Object.entries(e.record_snapshot ?? {}).map(([k, v]) => (
                          <div className="field" key={k}>
                            <span className="k">{k}</span>
                            <span className="v mono">
                              {revealed[e.id] ? String(v ?? "—") : mask(v)}
                            </span>
                          </div>
                        ))}
                        {!e.record_snapshot && (
                          <div className="field"><span className="k">record</span>
                            <span className="v mono">{JSON.stringify(e.record_reference)}</span></div>
                        )}
                        <button
                          className="linkish"
                          onClick={() => setRevealed((p) => ({ ...p, [e.id]: !p[e.id] }))}
                        >
                          {revealed[e.id] ? "Hide values" : "Reveal values"}
                        </button>
                      </div>

                      <div className="choices" role="group" aria-label={`Action for ${table} record`}>
                        {SELECTIONS.map((s) => (
                          <button
                            key={s.value}
                            title={s.hint}
                            className={`choice ${choices[e.id] === s.value ? `on on-${s.tone}` : ""}`}
                            disabled={busy}
                            onClick={() => choose(e.id, s.value)}
                          >
                            {s.label}
                          </button>
                        ))}
                      </div>

                      {choices[e.id] === "correct" && (
                        <div className="correct-box">
                          {Object.keys(e.record_snapshot ?? {}).map((col) => (
                            <label key={col}>
                              <span className="k">{col}</span>
                              <input
                                id={`fix-${e.id}-${col}`}
                                placeholder="new value (leave blank to keep)"
                                value={corrections[e.id]?.[col] ?? ""}
                                onChange={(ev) =>
                                  setCorrections((p) => ({
                                    ...p,
                                    [e.id]: { ...(p[e.id] ?? {}), [col]: ev.target.value },
                                  }))
                                }
                              />
                            </label>
                          ))}
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              ))}
            </section>
          ))}

          {shownEvidence.length > 0 && (
            <section className="card summary-bar">
              <div className="tallies">
                {SELECTIONS.map((s) => (
                  <span key={s.value} className={`tally ${counts[s.value] ? `on-${s.tone}` : ""}`}>
                    <b>{counts[s.value]}</b> {s.label.toLowerCase()}
                  </span>
                ))}
              </div>
              <div className="grow" />
              <span className="small muted">{decided} of {shownEvidence.length} decided</span>
              <button disabled={busy || decided === 0} onClick={() => setStep("review")}>
                Review actions
              </button>
            </section>
          )}
        </>
      )}

      {/* ── 6. Review ────────────────────────────────────────────────────── */}
      {step === "review" && (
        <section className="card">
          <h2>Review before anything happens</h2>
          <p className="muted">Nothing has been executed. This is what will be submitted.</p>
          <table className="data">
            <thead><tr><th>Where</th><th>Record</th><th>Action</th></tr></thead>
            <tbody>
              {shownEvidence.filter((e) => choices[e.id]).map((e) => (
                <tr key={e.id}>
                  <td>{e.source}/{e.table}</td>
                  <td className="mono small">{JSON.stringify(e.record_reference)}</td>
                  <td>
                    <span className={`pill pill-${SELECTIONS.find((s) => s.value === choices[e.id])?.tone}`}>
                      {choices[e.id]}
                    </span>
                    {choices[e.id] === "correct" && (
                      <span className="small muted"> {JSON.stringify(corrections[e.id] ?? {})}</span>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          <div className="dsr-actions">
            <button disabled={busy} onClick={() => setStep("data")}>Back</button>
            <button disabled={busy} onClick={submitForApproval}>Submit for approval</button>
          </div>
        </section>
      )}

      {/* ── 7. Approval + execution ──────────────────────────────────────── */}
      {step === "approval" && plan?.plan && (
        <section className="card">
          <h2>Approval</h2>
          <p className="muted">{plan.plan.summary}</p>
          {plan.decisions && (
            <p className="small muted">
              {plan.decisions.approved} approved · {plan.decisions.rejected} rejected ·
              {" "}{plan.decisions.blocked} blocked · {plan.decisions.awaiting_decision} awaiting
              {" "}· {plan.decisions.ready_to_execute ? "ready to execute" : "not ready"}
            </p>
          )}
          <table className="data">
            <thead><tr><th>Where</th><th>Operation</th><th>Risk</th><th>Status</th><th /></tr></thead>
            <tbody>
              {plan.actions.map((a) => (
                <tr key={a.id}>
                  <td>{a.source}/{a.table}</td>
                  <td><span className="pill">{a.operation}</span></td>
                  <td><span className={`pill pill-${a.risk === "high" ? "bad" : a.risk === "medium" ? "warn" : "ok"}`}>{a.risk}</span></td>
                  <td>
                    <span className={`pill pill-${a.status === "executed" ? "ok" : a.status === "blocked" || a.status === "failed" ? "bad" : "muted"}`}>
                      {a.status}
                    </span>
                    {a.blocked_reason && <div className="small muted"><strong>Internal:</strong> {a.blocked_reason}</div>}
                    {a.requester_explanation && <div className="small requester-text"><strong>Requester sees:</strong> {a.requester_explanation}</div>}
                  </td>
                  <td>
                    {a.status === "proposed" && a.requires_approval && (
                      <>
                        <button disabled={busy} onClick={() => decide(a, "approved")}>Approve</button>
                        <button disabled={busy} onClick={() => decide(a, "rejected")}>Reject</button>
                      </>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          <div className="dsr-actions">
            <button
              disabled={busy || !kase?.allowed_transitions.includes("executing")}
              aria-describedby={!kase?.allowed_transitions.includes("executing") ? "dsr-exec-why" : undefined}
              onClick={execute}
            >
              Execute approved actions
            </button>
            <button disabled={busy} onClick={() => kase && refresh(kase.id)}>Refresh</button>
          </div>
          {!kase?.allowed_transitions.includes("executing") && (
            <p id="dsr-exec-why" className="small muted">
              Execution stays off until every action has been approved or rejected.
            </p>
          )}
        </section>
      )}

      {/* ── 8/9. Execution + verification + result ───────────────────────── */}
      {step === "result" && (
        <>
          <section className="card">
            <h2>Execution and verification</h2>
            <p className="small muted">
              "The write ran" and "a read-back confirmed it" are separate claims, shown
              separately.
            </p>
            <table className="data">
              <thead><tr><th>Status</th><th>Rows</th><th>Verified</th><th>Detail</th></tr></thead>
              <tbody>
                {executions.map((x) => (
                  <tr key={x.id}>
                    <td><span className={`pill pill-${x.status === "verified" ? "ok" : x.status === "failed" ? "bad" : "warn"}`}>{x.status}</span></td>
                    <td>{x.rows_affected ?? "—"}</td>
                    <td><span className={`pill pill-${x.verification_status === "passed" ? "ok" : "bad"}`}>{x.verification_status ?? "—"}</span></td>
                    <td className="mono small">
                      {x.error_code ? `${x.error_code}: ${x.error_detail ?? ""}` : JSON.stringify(x.verification_detail ?? {})}
                    </td>
                  </tr>
                ))}
                {executions.length === 0 && (
                  <tr><td colSpan={4} className="muted">Nothing was executed — every action was kept, blocked, or left for review.</td></tr>
                )}
              </tbody>
            </table>
          </section>

          <section className="card">
            <h2>Response</h2>
            {response
              ? <pre className="response-body">{response.body_text}</pre>
              : <p className="muted">No response drafted yet.</p>}
            <div className="dsr-actions">
              <button
                disabled={busy || !drafting}
                aria-describedby={!drafting ? "dsr-draft-why" : undefined}
                onClick={generateResponse}
              >
                Generate response
              </button>
              <button disabled={busy} onClick={loadAudit}>View audit</button>
            </div>
            {!drafting && (
              <p id="dsr-draft-why" className="small muted">
                A response can only be drafted once the requester is verified and a search has finished —
                until then there is nothing true to say about what was found.
              </p>
            )}
            {showAudit && (
              <ol className="timeline">
                {audit.map((a) => (
                  <li key={a.id}>
                    <span className="mono small">{a.created_at?.slice(0, 19).replace("T", " ")}</span>{" "}
                    <strong>{a.action}</strong>
                  </li>
                ))}
              </ol>
            )}
          </section>
        </>
      )}
    </div>
  );
}
