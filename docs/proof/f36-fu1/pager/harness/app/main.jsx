// O28 harness entry: mounts the REAL SpanGrid / TraceGrid from the frontend
// checkout under the app's real ThemeProvider + SettingsProvider, a real
// react-router MemoryRouter (observe/:observeId) and the real AuthContext.
// Network is mocked by Playwright (page.route) at the API host below.
import React, { useMemo, useRef, useState } from "react";
import ReactDOM from "react-dom/client";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import "src/assets/fonts/fonts.css";
import ThemeProvider from "src/theme";
import { SettingsProvider } from "src/components/settings";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import * as defaults from "src/sections/projects/LLMTracing/defaultColumns";

const PROJECT_ID = "11111111-2222-4333-8444-555555555555";
const params = new URLSearchParams(window.location.search);
const GRID = params.get("grid") === "traces" ? "traces" : "spans";

window.__O28 = { grid: GRID, errors: [] };
window.addEventListener("error", (e) =>
  window.__O28.errors.push(String(e?.error?.stack || e.message)),
);
window.addEventListener("unhandledrejection", (e) =>
  window.__O28.errors.push(String(e?.reason?.stack || e.reason)),
);

const initialColumns = () => {
  const make = defaults.createInitialTracingColumns;
  if (typeof make !== "function") return [];
  return make()[GRID === "traces" ? "primary-trace" : "primary-spans"];
};

const noop = () => {};

function Harness({ Grid }) {
  const [columns, setColumns] = useState(initialColumns);
  const gridRef = useRef(null);
  const pendingRef = useRef([]);
  const orderRef = useRef(null);
  const canonicalRef = useRef(null);
  const filters = useMemo(() => [], []);
  window.__O28.columns = columns;
  window.__O28.gridRef = gridRef;
  return (
    <>
      {/* Dashboard content with the real fixed Falcon launcher footprint. */}
      <div
        data-o28-content
        style={{ padding: "16px 16px 0", width: "100%", boxSizing: "border-box" }}
      >
        <Grid
          ref={gridRef}
          columns={columns}
          setColumns={setColumns}
          filters={filters}
          extraFilters={[]}
          setFilters={noop}
          setExtraFilters={noop}
          setFilterOpen={noop}
          setLoading={noop}
          projectId={PROJECT_ID}
          pendingCustomColumnsRef={pendingRef}
          canonicalOrderRef={orderRef}
          canonicalColumnsRef={canonicalRef}
          compareType="primary"
          hideDetailDrawer
          enabled
          rangeLabel="Past 30 days"
        />
      </div>
      <button
        aria-label="Ask the AI assistant"
        style={{
          position: "fixed",
          bottom: "16px",
          right: "12px",
          zIndex: 1200,
          width: "40px",
          height: "40px",
          minHeight: "40px",
          padding: 0,
          border: 0,
          borderRadius: "50%",
          background: "#7857fc",
        }}
      />
    </>
  );
}

const queryClient = new QueryClient({
  defaultOptions: { queries: { retry: false } },
});
const auth = {
  user: { id: "u-1", email: "walk@example.com", organization_role: "Owner" },
  role: "Owner",
  authenticated: true,
  unauthenticated: false,
  loading: false,
  method: "jwt",
};

async function boot() {
  const mod =
    GRID === "traces"
      ? await import("src/sections/projects/LLMTracing/TraceGrid")
      : await import("src/sections/projects/LLMTracing/SpanGrid");
  const Grid = mod.default;
  ReactDOM.createRoot(document.getElementById("root")).render(
    <QueryClientProvider client={queryClient}>
      <AuthContext.Provider value={auth}>
        <SettingsProvider
          defaultSettings={{
            themeMode: "light",
            themeDirection: "ltr",
            themeContrast: "default",
            themeLayout: "vertical",
            themeColorPresets: "purple",
            themeStretch: false,
          }}
        >
          <ThemeProvider>
            <MemoryRouter
              initialEntries={[`/dashboard/observe/${PROJECT_ID}`]}
            >
              <Routes>
                <Route
                  path="/dashboard/observe/:observeId"
                  element={<Harness Grid={Grid} />}
                />
              </Routes>
            </MemoryRouter>
          </ThemeProvider>
        </SettingsProvider>
      </AuthContext.Provider>
    </QueryClientProvider>,
  );
  window.__O28.mounted = true;
}

boot().catch((error) => {
  window.__O28.errors.push(String(error?.stack || error));
  window.__O28.bootFailed = true;
});
