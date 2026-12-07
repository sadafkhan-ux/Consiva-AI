import { lazy, Suspense, useEffect, useState } from "react";
import { AUTH_BYPASSED, OPEN_ACCESS, autoLogin, getProfile, logout, type Profile } from "./api/auth";
import { setUnauthorizedHandler } from "./api/client";
import { ConsentAgentView } from "./ConsentAgentView";
import { monitoringApi } from "./api/monitoring";
import { LoginScreen } from "./components/LoginScreen";
import { agentFromHash, writeHash } from "./components/dsrRoute";
import { ReportPage } from "./report/print/ReportPage";

// Each of the other five consoles is its own chunk: the sign-in screen and the Consent console (the one everybody opens first) no longer carry their code. The
// report page stays in the main chunk on purpose: the server prints it, and a separate chunk to fetch added about 0.3 s to every PDF (measured).
const BreachConsole = lazy(() => import("./components/BreachConsole").then((m) => ({ default: m.BreachConsole })));
const DsrConsole = lazy(() => import("./components/DsrConsole").then((m) => ({ default: m.DsrConsole })));
const RegWatchConsole = lazy(() => import("./components/RegWatchConsole").then((m) => ({ default: m.RegWatchConsole })));
const RopaDashboard = lazy(() => import("./components/RopaDashboard").then((m) => ({ default: m.RopaDashboard })));
const SystemHealth = lazy(() => import("./components/SystemHealth").then((m) => ({ default: m.SystemHealth })));

const EnterpriseWorkspace = lazy(() => import("./enterprise/EnterpriseWorkspace").then((m) => ({ default: m.EnterpriseWorkspace })));
// ML Five-Page Scan: a separate copy of the 5-page console and its report (src/mlFivePage), for ML work. Its own chunk, so the original console carries none of it.
const MlFivePageView = lazy(() => import("./mlFivePage/ConsentAgentView").then((m) => ({ default: m.ConsentAgentView })));
const MlFivePageReport = lazy(() => import("./mlFivePage/report/print/ReportPage").then((m) => ({ default: m.ReportPage })));

type Agent = "consent" | "ropa" | "dsr" | "breach" | "regwatch" | "enterprise" | "dpdp" | "system" | "mlfivepage";

/**
 * Shell around the five agents. Agent 1's UI is unchanged -- it moved verbatim
 * into ConsentAgentView; this file only adds the sign-in gate and the switcher.
 */
export default function App() {
  // The report for one scan has its own address (/?report=<scanId>); the server prints it (&print=1) to make the PDF. It shows only the report,
  // with no console around it, and works from the session already in this tab.
  const reportParams = new URLSearchParams(window.location.search);
  const reportScanId = reportParams.get("report");
  if (reportScanId) {
    const variant = reportParams.get("variant");
    const part = reportParams.get("part");
    return (
      <ReportPage
        scanId={reportScanId} print={reportParams.get("print") === "1"}
        variant={variant === "free" || variant === "full" || variant === "summary" ? variant : undefined} part={part === "pages" || part === "appendix" || part === "cover" || part === "body" ? part : undefined}
      />
    );
  }
  // The ML Five-Page Scan's report: the same page, its own address (/?ml5report=<scanId>), read from the ML agent's API.
  const ml5ScanId = reportParams.get("ml5report");
  if (ml5ScanId) {
    const variant = reportParams.get("variant");
    const part = reportParams.get("part");
    return (
      <Suspense fallback={null}>
        <MlFivePageReport
          scanId={ml5ScanId} print={reportParams.get("print") === "1"}
          variant={variant === "free" || variant === "full" || variant === "summary" ? variant : undefined} part={part === "pages" || part === "appendix" || part === "cover" || part === "body" ? part : undefined}
        />
      </Suspense>
    );
  }
  return <Console />;
}

function Console() {
  const [profile, setProfile] = useState<Profile | null>(() => getProfile());
  // The active agent lives in the address (#/dsr/...), so a reload returns to it instead of to Consent.
  // An old #/enterprise address opens the Enterprise item, which is now the Enterprise DPDP agent.
  const [agent, setAgentState] = useState<Agent>(() => {
    const a = agentFromHash(window.location.hash) ?? "consent";
    return a === "enterprise" ? "dpdp" : a;
  });
  function setAgent(next: Agent) {
    setAgentState(next);
    writeHash(`#/${next}`);
  }
  // Only meaningful while AUTH_BYPASSED is true. `null` means "not tried yet", which
  // is different from "tried and failed" -- without that distinction the login screen
  // flashes on every load before the token arrives.
  const [autoLoginError, setAutoLoginError] = useState<string | null>(null);
  const [autoLoginTried, setAutoLoginTried] = useState(false);
  // How many system alerts are open, for the badge on the System health item. Only administrators can read it; for anyone else it stays null and the item is not shown.
  const [openAlerts, setOpenAlerts] = useState<number | null>(null);

  useEffect(() => {
    // A 401 from any request means the token died mid-session; drop straight
    // back to the login screen instead of leaving a broken console on screen.
    // With auto-login on, clearing the attempt makes the effect below sign in again,
    // so an expired token renews itself instead of showing a form.
    setUnauthorizedHandler(() => {
      logout();
      setProfile(null);
      setAutoLoginTried(false);
    });
    return () => setUnauthorizedHandler(null);
  }, []);

  useEffect(() => {
    // Development, or a build made with VITE_OPEN_ACCESS=true. Vite replaces
    // `AUTH_BYPASSED` with a literal, so in any other production build this whole
    // effect is removed from the bundle rather than merely never running.
    if (!AUTH_BYPASSED || profile || autoLoginTried) return;
    setAutoLoginTried(true);
    autoLogin()
      .then(setProfile)
      .catch((e) => setAutoLoginError(e instanceof Error ? e.message : String(e)));
  }, [profile, autoLoginTried]);

  useEffect(() => {
    if (!profile || profile.role !== "admin") return;
    let alive = true;
    const poll = () => monitoringApi.overview().then((o) => { if (alive) setOpenAlerts(o.open_count); }).catch(() => { /* the badge is a convenience */ });
    void poll();
    const t = window.setInterval(poll, 60_000);
    return () => { alive = false; window.clearInterval(t); };
  }, [profile]);

  if (!profile) {
    // Still waiting on the dev token: show nothing rather than a login form that is
    // about to be replaced.
    if (AUTH_BYPASSED && !autoLoginError) {
      return <div className="login-wrap"><span className="muted">Signing in…</span></div>;
    }
    // Auto-login failed (or this is a production build): the real form is the
    // fallback, not something that was deleted.
    return <LoginScreen onSignedIn={setProfile} signInHint={autoLoginError} />;
  }

  function handleSignOut() {
    logout();
    setProfile(null);
  }

  const AGENTS: { id: Agent; label: string }[] = [
    { id: "consent", label: "Privacy Policy" },
    { id: "ropa", label: "ROPA" },
    { id: "dsr", label: "DSR" },
    { id: "breach", label: "Data Breach" },
    { id: "regwatch", label: "Regulatory Watch" },
    // One Enterprise item (owner's decision, 20 Nov 2026): it opens the Enterprise DPDP agent (96 parameters, method 3). The whole-site 5-page screen is no longer
    // in the menu; the 5-page agent itself (Privacy Policy) is unchanged.
    { id: "dpdp", label: "Enterprise" },
    { id: "mlfivepage", label: "ML Five-Page Scan" },
    ...(profile.role === "admin" ? [{ id: "system" as const, label: "System health" }] : []),
  ];

  return (
    <div className="shell">
      <aside className="shell-sidebar">
        <div className="shell-brand">
          <span className="brand">Consiva</span>
          <span className="tagline">DPDP compliance registry</span>
        </div>

        <nav className="shell-nav">
          {AGENTS.map(({ id, label }) => (
            <button
              key={id}
              className={agent === id ? "active" : ""}
              onClick={() => setAgent(id)}
            >
              <span className="dot" />
              {label}
              {id === "system" && openAlerts ? <span className="pill pill-bad" data-testid="alert-badge" style={{ marginLeft: "auto" }}>{openAlerts}</span> : null}
            </button>
          ))}
        </nav>

        <div className="shell-session">
          <span className="session-user">
            {profile.email}
            {profile.role === "admin" && <span className="pill pill-admin">admin</span>}
          </span>
          {/* Hidden under auto-login: signing out would only sign straight back in. */}
          {!AUTH_BYPASSED && (
            <button className="secondary small" onClick={handleSignOut}>Sign out</button>
          )}
        </div>
      </aside>

      <div className="shell-main">
        {AUTH_BYPASSED && (
          // Loud and permanent. A console that silently skips authentication looks
          // exactly like one that authenticated, and the difference matters the moment
          // anybody screenshots it or points it at something real.
          <div className="banner banner-warn" style={{ margin: "12px 16px 0" }}>
            {OPEN_ACCESS ? (
              <>
                <strong>Login bypassed — open access.</strong> Everyone who opens this
                site is signed in as <span className="mono">{profile.email}</span> with no
                password (<span className="mono">OPEN_ACCESS=true</span>).
              </>
            ) : (
              <>
                <strong>Login bypassed — development build.</strong> Signed in as{" "}
                <span className="mono">{profile.email}</span> with no password. The
                backend only offers this when{" "}
                <span className="mono">APP_ENV=development</span> or{" "}
                <span className="mono">OPEN_ACCESS=true</span>.
              </>
            )}
          </div>
        )}

        <div className="shell-content">
          {agent === "consent" && <ConsentAgentView />}
          {agent === "system" && <Suspense fallback={<div className="muted" style={{ padding: 16 }}>Loading…</div>}><SystemHealth /></Suspense>}
          <Suspense fallback={<div className="muted" style={{ padding: 16 }}>Loading…</div>}>
            {agent === "ropa" && <RopaDashboard />}
            {agent === "dsr" && <DsrConsole onOpenRopa={() => setAgent("ropa")} />}
            {agent === "breach" && <BreachConsole />}
            {agent === "regwatch" && <RegWatchConsole />}
            {agent === "dpdp" && <EnterpriseWorkspace />}
            {agent === "mlfivepage" && <MlFivePageView />}
          </Suspense>
        </div>
      </div>
    </div>
  );
}
