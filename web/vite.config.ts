import { fileURLToPath, URL } from "node:url";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
// Use vitest/config so the `test` block is typed (vitest re-exports Vite config).
import { defineConfig } from "vitest/config";
import { spaRouteStubs } from "./vite-plugins/spa-route-stubs";

const alias = {
  "@": fileURLToPath(new URL("./src", import.meta.url)),
};

// https://vite.dev/config/
export default defineConfig({
  // `spaRouteStubs` makes client-side routes resolvable on the static host so
  // deep links and the post-Checkout redirect don't 404. See the plugin file.
  plugins: [react(), tailwindcss(), spaRouteStubs()],
  resolve: { alias },
  build: {
    rollupOptions: {
      output: {
        // Split the framework and the animation runtime out of the entry chunk.
        // Without this every shared dependency collapsed into one ~539 kB
        // (164 kB gzip) `index` bundle that had to be re-downloaded whenever any
        // app code changed. Only these two are pinned by name — deliberately no
        // catch-all `vendor` chunk, because `@phosphor-icons/react` ships its
        // icons as individual modules and a catch-all would merge them back into
        // one big chunk, undoing that per-icon splitting.
        manualChunks: {
          "vendor-react": ["react", "react-dom", "react-router-dom"],
          "vendor-motion": ["motion"],
        },
      },
    },
  },
  server: {
    proxy: {
      // In production the edge gateway splits these paths: identity owns
      // authentication, profile, API keys and the MCP consent surface, while
      // transform owns files/conversions/billing. The dev server must perform
      // the same split, otherwise `POST /api/users/token` is proxied to the
      // transform API — which has no `/api/users` routes — and every login
      // fails with a 404.
      //
      // More specific prefixes must precede "/api": Vite matches these in
      // insertion order and the first hit wins.
      "/api/users": {
        target: "http://localhost:8100",
        changeOrigin: true,
      },
      "/api/v1/api-keys": {
        target: "http://localhost:8100",
        changeOrigin: true,
      },
      "/api/v1/user/profile": {
        target: "http://localhost:8100",
        changeOrigin: true,
      },
      "/api/v1/oauth": {
        target: "http://localhost:8100",
        changeOrigin: true,
      },
      "/api/v1/mcp/connected-apps": {
        target: "http://localhost:8100",
        changeOrigin: true,
      },
      "/api/v1/mcp/authorize": {
        target: "http://localhost:8100",
        changeOrigin: true,
      },
      // Forward the remaining API calls to the FastAPI backend.
      "/api": {
        target: "http://localhost:8000",
        changeOrigin: true,
      },
      // The API also serves its OpenAPI docs and health probes at its *root*
      // (`/docs`, `/health`), which the Support page links to. Forward those too,
      // otherwise they would be served by the SPA router (an empty page).
      "/docs": { target: "http://localhost:8000", changeOrigin: true },
      // Swagger UI at /docs fetches this absolute URL, so it must be proxied
      // too or the page renders with an empty schema.
      "/openapi.json": { target: "http://localhost:8000", changeOrigin: true },
      "/redoc": { target: "http://localhost:8000", changeOrigin: true },
      "/health": { target: "http://localhost:8000", changeOrigin: true },
      // Readiness and metrics are operational surfaces. They are proxied in
      // development so both can be checked through the one forwarded port.
      "/ready": { target: "http://localhost:8000", changeOrigin: true },
      "/metrics": { target: "http://localhost:8000", changeOrigin: true },
    },
  },
  test: {
    // The FENCR golden-vector test only needs WebCrypto (Node has it natively),
    // but keep a DOM-ish environment so `Blob`/`btoa` behave as in the browser.
    environment: "node",
    globals: true,
  },
});
