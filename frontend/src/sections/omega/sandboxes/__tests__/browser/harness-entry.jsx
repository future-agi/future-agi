/* eslint-disable react-refresh/only-export-components -- this is a browser entry point */
// Browser harness driven by run-sandboxes-browser.mjs. The sandbox transport
// is synthetic; the routes, guards, shells and page components are production.
import React, { Suspense } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter, Outlet, useNavigate, useRoutes } from "react-router-dom";

import "src/assets/fonts/fonts.css";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { AuthGuard } from "src/auth/guard";
import SnackbarProvider from "src/components/snackbar/snackbar-provider";
import ThemeProvider from "src/theme";
import { SettingsContext } from "src/components/settings/context/settings-context";
import SettingsLayout from "src/pages/dashboard/settings/SettingsLayout";
import {
  DEFAULT_MEMBER_LIST_SORT,
  getUserQueryKey,
} from "src/pages/dashboard/settings/UserManagementV2/getUserQueryOptions";
import ProductGate from "src/sections/omega/shell/ProductGate";
import { OMEGA_PRODUCT } from "src/sections/omega/shell/rollout";
import { createOmegaClient, OmegaError } from "src/sections/omega/shared";

import CreateSandboxDrawer from "../../create/CreateSandboxDrawer";
import SandboxesListPage from "../../SandboxesListPage";
import SandboxDetailPage from "../../SandboxDetailPage";
import SandboxSettingsPage from "../../settings/SandboxSettingsPage";
import { createSandboxesApi } from "../../api/sandboxesApi";
import { sandboxKeys } from "../../api/queries";
import { SandboxesApiProvider } from "../../api/SandboxesApiContext";
import { CAPS_V2, fakeApi, sandboxView, settingsView } from "../helpers";
import { at2A, SCENES } from "./scenes";
import { readHarnessViewer, useHarnessAuth } from "./stubs/auth";

const DashboardLayout = React.lazy(() => import("src/layouts/dashboard"));

const HostUpdatesPage = React.lazy(
  () => import("src/sections/settings/Updates/HostUpdatesPage"),
);
let mounted;
let mountedClient;
async function mountHarness() {
  const params = new URLSearchParams(window.location.search);
  const mode = params.get("mode") === "dark" ? "dark" : "light";
  const sceneName = params.get("scene") ?? "s2a";
  const scene = SCENES[sceneName] ?? SCENES.s2a;
  const gate2A = params.get("gate") === "2A";
  const initialRole = params.get("role") ?? scene.role ?? "admin";
  const data = gate2A
    ? at2A(sceneName, CAPS_V2, initialRole, params)
    : scene.data(CAPS_V2, initialRole);
  const offList =
    scene.page === "list" &&
    (data.error ||
      data.wire ||
      data.caps?.createRefusal?.field === "deployment");
  const recordId = scene.recordId;
  const sandboxPath = "/dashboard/sandboxes";
  const route =
    scene.page === "settings"
      ? "/dashboard/settings/sandboxes"
      : recordId
        ? `${sandboxPath}/${recordId}`
        : sandboxPath;
  const useDashboardShell =
    gate2A ||
    params.get("shell") === "dashboard" ||
    scene.shell === "dashboard" ||
    ["settings", "detail"].includes(scene.page);

  if (gate2A)
    window.__sbxSetWorkspace({
      currentWorkspaceId: "ws-a",
      currentWorkspaceDisplayName: "Acme Labs",
      currentWorkspaceName: "acme-labs",
    });
  window.__sbxSetViewer({
    role: initialRole,
    canEdit: undefined,
    canOpenUpdates: undefined,
  });
  const noop = () => {};

  const SCHEMA = "omega-workspace-sandboxes/v1";
  const slow = Number(params.get("slow")) || 0;
  const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const counts = { list: 0, get: 0, settings: 0, saveSettings: 0, create: 0 };
  const endpoints = {};
  window.__sbxCounts = counts;
  window.__sbxEndpointCounts = endpoints;
  const sequences = new Map();
  const gates = new Map();
  window.__sbxRelease = (key) => gates.get(key)?.resolve();
  window.__sbxHold = (key) => {
    let resolve;
    const pending = new Promise((done) => {
      resolve = done;
    });
    gates.set(key, { pending, resolve });
  };
  if (params.has("holdInitial")) window.__sbxHold("initial");
  window.__sbxStage2A = ({
    next = false,
    hold = "manual",
    settings = false,
  } = {}) => {
    if (hold) window.__sbxHold(hold);
    window.__sbxSetReplies("list", [
      next ? { ...data.transition, hold } : { defaultAnswer: true, hold },
    ]);
    if (settings) {
      window.__sbxHold("settings");
      window.__sbxSetReplies("settings", [
        { defaultAnswer: true, hold: "settings" },
      ]);
    }
  };
  window.__sbxSetReplies = (endpoint, replies) => {
    sequences.set(endpoint, { replies, index: 0 });
  };
  for (const [endpoint, replies] of Object.entries(data.replies ?? {})) {
    window.__sbxSetReplies(endpoint, replies);
  }

  // A canEdit override affects new transport answers only. A live role flip
  // alone leaves cached evidence intact, so later revocation walks can test it.
  function withCanEdit(answer, canEdit) {
    if (typeof canEdit !== "boolean" || !answer?.caps) return answer;
    return {
      ...answer,
      ...(Object.hasOwn(answer, "canEdit") && { canEdit }),
      caps: { ...answer.caps, settings: { ...answer.caps.settings, canEdit } },
    };
  }

  function counted(method, fallback) {
    return async (...args) => {
      const endpoint = method === "get" ? `get:${args[0]}` : method;
      counts[method] += 1;
      endpoints[endpoint] = (endpoints[endpoint] ?? 0) + 1;
      const sequence = sequences.get(endpoint) ?? sequences.get(method);
      const reply =
        sequence?.replies[
          Math.min(sequence.index++, sequence.replies.length - 1)
        ];
      const delay =
        reply?.delayMs ??
        (slow &&
        counts[method] > 1 &&
        ["list", "settings", "get"].includes(method)
          ? slow
          : 0);
      const { canEdit } = readHarnessViewer();
      if (counts[method] === 1 && method === "list" && gates.has("initial")) {
        await gates.get("initial").pending;
      }
      if (reply?.hold) await gates.get(reply.hold)?.pending;
      if (delay) await wait(delay);
      const fixture =
        reply && !reply.defaultAnswer ? reply : await fallback(...args);
      const answer = withCanEdit(fixture.data, canEdit);
      // The migrated list off panel needs verified wire facts in every
      // mode. Only 2A scenarios also exercise the staged Settings wire leg.
      if (
        (method === "list" && (offList || gate2A)) ||
        (method === "settings" && gate2A)
      ) {
        return readFixture(method, fixture, answer, ...args);
      }
      if (fixture.error) throw new OmegaError(fixture.error);
      return answer;
    };
  }

  function readFixture(method, fixture, answer, options) {
    const exception = fixture.wire ?? fixture.error;
    const status = exception?.status ?? 200;
    const body = exception
      ? {
          code: exception.code ?? "sandboxes_unavailable",
          ...(exception.reason && { reason: exception.reason }),
          ...(exception.message && { message: exception.message }),
        }
      : answer;
    const { omegaFetch, omegaJson } = createOmegaClient({
      basePath: "/omega/api",
      mintAssertion: async () => ({
        token: "omega_delegate_harness.a.b",
        expiresAt: Date.now() + 45_000,
      }),
      fetchImpl: async () =>
        new Response(JSON.stringify(body), {
          status,
          headers: { "content-type": "application/json" },
        }),
    });
    return createSandboxesApi({ omegaFetch, omegaJson })[method](options);
  }

  const { caps, settings, error, settingsError, rows, wire } = data;
  const view = settingsView({
    caps,
    ...(caps?.settings && { canEdit: caps.settings.canEdit }),
    ...(settings && { settings }),
  });
  const sandboxes = (rows ?? []).map((row) => sandboxView(row));
  const api = fakeApi();
  api.list = counted("list", () => ({
    ...(wire
      ? { wire }
      : error
        ? { error }
        : { data: { schemaVersion: SCHEMA, sandboxes, caps } }),
  }));
  api.settings = counted("settings", () =>
    error || settingsError
      ? { error: error ?? settingsError }
      : {
          data: data.repairSettings ? settingsView(data.repairSettings) : view,
        },
  );
  api.get = counted("get", (id) => {
    const sandbox = sandboxes.find((row) => row.id === id);
    if (!sandbox)
      throw new OmegaError({
        state: "not_found",
        status: 404,
        code: "not_found",
      });
    return { data: sandbox };
  });
  api.saveSettings = counted("saveSettings", (input) => ({
    data: { ...view, settings: input },
  }));
  const makeSandbox = api.create;
  api.create = counted("create", async (...args) => ({
    data: await makeSandbox(...args),
  }));

  const themeSettings = {
    themeMode: mode,
    themeDirection: "ltr",
    themeContrast: "default",
    themeLayout: "vertical",
    themeColorPresets: "purple",
    themeStretch: false,
    onUpdate: noop,
  };

  const queryClient = new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
        refetchInterval: false,
        refetchOnWindowFocus: false,
        ...(gate2A && { refetchOnReconnect: false }),
      },
      mutations: { retry: false },
    },
  });

  if (gate2A) {
    const listKey = sandboxKeys.list("ws-a");
    if (data.previousList) {
      const previous = await readFixture(
        "list",
        {},
        {
          ...data.previousList,
          sandboxes,
        },
      );
      queryClient.setQueryData(listKey, previous, { updatedAt: 1 });
    }
    window.__sbxListCache2A = () => {
      const cached = queryClient.getQueryData(listKey);
      return {
        rowCount: cached?.sandboxes?.length ?? 0,
        canEdit: cached?.caps?.settings?.canEdit,
      };
    };
    window.__sbxListStatus = (workspace) =>
      queryClient.getQueryState(sandboxKeys.list(workspace))?.status;
    window.__sbxPassiveList = (workspace = "ws-a") =>
      queryClient.refetchQueries({
        queryKey: sandboxKeys.list(workspace),
        exact: true,
      });
    if (window.__sbxWantsStaleRoster) {
      queryClient.setQueryData(
        getUserQueryKey(
          0,
          DEFAULT_MEMBER_LIST_SORT,
          "",
          [],
          [],
          "ws-a",
          "/accounts/workspace/ws-a/members/",
        ),
        {
          data: {
            result: {
              results: [
                {
                  id: "harness-roster-admin",
                  name: "Riley Admin",
                  email: "roster-admin@example.invalid",
                  role: "workspace_admin",
                },
              ],
              total: 1,
            },
          },
        },
      );
    }
  }

  // Preserve the original refusal-only drawer walks against the unchanged
  // product. The Phase 0 valid-open variant uses the production list entry.
  const drawer =
    scene.page === "drawer" ? (
      <ProductGate product={OMEGA_PRODUCT.SANDBOXES}>
        <CreateSandboxDrawer
          open
          caps={caps}
          onClose={noop}
          onCreated={noop}
          onCheckAgain={async () => {
            const [list, settingsResult] = await Promise.all([
              api.list(),
              api.settings().then(
                (answer) => ({ isSuccess: true, data: answer }),
                (failure) => ({ isError: true, error: failure }),
              ),
            ]);
            return { isSuccess: true, data: list, settingsResult };
          }}
        />
      </ProductGate>
    ) : null;

  const sandboxRoutes = {
    path: "sandboxes",
    element: (
      <ProductGate product={OMEGA_PRODUCT.SANDBOXES}>
        <Outlet />
      </ProductGate>
    ),
    children: [
      { index: true, element: <SandboxesListPage /> },
      { path: ":id", element: <SandboxDetailPage /> },
    ],
  };
  const routes = [
    {
      path: "/dashboard",
      element: (
        <AuthGuard>
          {useDashboardShell ? (
            <DashboardLayout>
              <Outlet />
            </DashboardLayout>
          ) : (
            <Outlet />
          )}
        </AuthGuard>
      ),
      children: [
        scene.page === "drawer"
          ? {
              ...sandboxRoutes,
              children: [
                { index: true, element: drawer },
                ...sandboxRoutes.children.filter(({ index }) => !index),
              ],
            }
          : sandboxRoutes,
        {
          path: "settings",
          element: <SettingsLayout />,
          children: [
            {
              path: "sandboxes",
              element: (
                <ProductGate product={OMEGA_PRODUCT.SANDBOXES}>
                  <SandboxSettingsPage />
                </ProductGate>
              ),
            },
            ...(gate2A
              ? [{ path: "updates", element: <HostUpdatesPage /> }]
              : []),
          ],
        },
      ],
    },
    { path: "*", element: <h1>Page not found</h1> },
  ];

  function HarnessRoutes() {
    const navigate = useNavigate();
    React.useEffect(() => {
      if (gate2A) window.__sbxBack = () => navigate(-1);
    }, [navigate]);
    return useRoutes(routes);
  }

  function Harness() {
    const auth = useHarnessAuth();
    return (
      <AuthContext.Provider value={auth}>
        <MemoryRouter
          initialEntries={[route]}
          future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
        >
          <Suspense fallback={null}>
            <HarnessRoutes />
          </Suspense>
        </MemoryRouter>
      </AuthContext.Provider>
    );
  }

  mountedClient = queryClient;
  mounted = createRoot(document.getElementById("root"));
  // Match the production entry: development-only StrictMode aborts and
  // reissues these signal-consuming reads, skewing transport counts.
  mounted.render(
    <HelmetProvider>
      <QueryClientProvider client={queryClient}>
        <SettingsContext.Provider value={themeSettings}>
          <ThemeProvider>
            <SnackbarProvider>
              <SandboxesApiProvider api={api}>
                <Harness />
              </SandboxesApiProvider>
            </SnackbarProvider>
          </ThemeProvider>
        </SettingsContext.Provider>
      </QueryClientProvider>
    </HelmetProvider>,
  );
  window.sandboxesHarnessReady = true;
}

// Reuse the loaded shell modules, not their React tree, query client, scope,
// browser history or fixture state. 2A has many isolated matrix cells.
window.__sbxMount2A = (query, fault, staleCache) => {
  mounted?.unmount();
  mountedClient?.clear();
  window.__sbxRecoveryFault = fault;
  window.__sbxRecoveryModels = [];
  window.__sbxLeaks = [];
  window.__sbxWantsStaleRoster = staleCache;
  window.__sbxBack = undefined;
  localStorage.clear();
  sessionStorage.clear();
  window.scrollTo(0, 0);
  window.history.replaceState(null, "", `?${query}`);
  return mountHarness();
};
mountHarness();
