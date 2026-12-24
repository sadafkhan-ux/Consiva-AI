/**
 * Where the app is, kept in the URL hash so a reload lands on the same screen.
 *
 * The app has no router (the active agent was only React state, so a reload always went back to
 * Consent). The hash is the smallest thing consistent with that: no library, no server
 * configuration, and nothing in it but a screen name -- never a token or any personal data.
 */

const AGENTS = ["consent", "regwatch", "enterprise", "dpdp", "system", "mlfivepage"] as const;
export type AgentId = (typeof AGENTS)[number];

/** The agent named by `#/<agent>...`, or null for no/unknown hash. */
export function agentFromHash(hash: string): AgentId | null {
  const m = /^#\/([a-z]+)(?:\/|$)/.exec(hash);
  return m && (AGENTS as readonly string[]).includes(m[1]) ? (m[1] as AgentId) : null;
}

/** Update the address without adding a history entry or firing hashchange. Never throws: a
 *  sandboxed frame that forbids it simply loses reload-restore. */
export function writeHash(hash: string): void {
  try {
    if (window.location.hash !== hash) window.history.replaceState(null, "", hash);
  } catch {
    /* reload-restore is a convenience, not a requirement */
  }
}
