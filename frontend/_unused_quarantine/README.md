# _unused_quarantine

Files moved here are confirmed dead (zero imports/references anywhere in the repo, verified
by tracing every real entry point — `main.tsx` → `App.tsx` → every static and `React.lazy`
route). Nothing is deleted — this is a quarantine, not a trash can. If one of these turns out
to still be needed, `git mv` it back to its original path under `src/`.

## components/EnterpriseConsole.tsx (+ EnterpriseConsole.test.tsx)

An earlier, pre-scoring Enterprise console. Its own doc comment said scoring/legal assessment
weren't built yet. Superseded by `src/enterprise/EnterpriseWorkspace.tsx` (the live Enterprise
UI, Method 3 / 96-param scoring). `App.tsx`'s routing only ever opens `EnterpriseWorkspace` for
the `dpdp` route — this file was never reachable from it.

## components/RecentScans.tsx

A "recent scans" list component never rendered by the live app (`ConsentAgentView.tsx` has no
recent-scans section and never imported it). It was only exercised by a test harness
(`src/hooks/openScan.test.tsx`), which has been edited to drop its `RecentScans`-specific
`describe` block and now-unused imports — that test file's other coverage (reopening an
earlier scan, the policy-reading-finishes-late cases) is untouched and still runs.
