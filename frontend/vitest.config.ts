import react from "@vitejs/plugin-react";
import { configDefaults, defineConfig } from "vitest/config";

export default defineConfig({
  plugins: [react()],
  test: {
    environment: "jsdom",
    globals: true,
    // Quarantined dead code (moved, not deleted) -- its relative imports no longer
    // resolve from this location, and it is not part of the live app or its coverage.
    exclude: [...configDefaults.exclude, "**/_unused_quarantine/**"],
    // CSS is not applied in tests, except the two-page report's own stylesheet: its black header and the disclaimer's place are asserted from the computed styles.
    css: { include: [/print\/summary\.css$/] },
    setupFiles: ["./src/test/setup.ts"],
    // The tests assert requests against the default API address. A developer's own .env (VITE_API_BASE_URL) must not change what they check, so it is pinned here, for tests only.
    env: { VITE_API_BASE_URL: "http://127.0.0.1:8000" },
  },
});
