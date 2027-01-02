/* eslint-disable react-refresh/only-export-components */
import React from "react";
import PropTypes from "prop-types";
import { render } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { SnackbarProvider } from "notistack";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { vi } from "vitest";

import { CAPABILITIES_QUERY_KEY } from "src/hooks/useCapabilities";
import {
  DEFAULT_OMEGA_API_BASE,
  createOmegaClient,
} from "src/sections/omega/shared/omegaClient";
import { AgentsApiProvider } from "src/sections/omega/agents/api/AgentsApiContext";
import { capabilitiesAnswer } from "src/sections/omega/shell/__tests__/rollout-answer";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import { DeploymentsApiProvider } from "../api/DeploymentsApiContext";
import { createDeploymentsApi } from "../api/deploymentsApi";

/** The error state's sentence for a failure with no words of its own. */
export const LAST_RESORT =
  "Try again. If it keeps happening, contact Future AGI support.";

// Shapes follow EE's omega-workspace-deployments/v1 replies
// (packages/server/src/workspace/project-deployments/views.ts at 2128123a).
export const ID = "dep-0123456789abcdef";

/**
 * The moment after which a press in a question is an answer, no longer the
 * second half of the double click that opened it. Undo: `vi.useRealTimers()`.
 */
export const questionIsRead = () => vi.setSystemTime(Date.now() + 1000);

/** Who made an access token: the person and organization it is held for. */
export const TOKEN_OWNER = Object.freeze({
  userId: "user-1",
  organizationId: "org-1",
});

/** Leaves in the browser what signing in as `owner` leaves there. */
export function signInAs(owner = TOKEN_OWNER) {
  localStorage.setItem("accessToken", `session-of-${owner.userId}`);
  localStorage.setItem("fai_auth_account_id", owner.userId);
  sessionStorage.setItem("organizationId", owner.organizationId);
}

export function clearSignIn() {
  localStorage.removeItem("accessToken");
  localStorage.removeItem("fai_auth_account_id");
  sessionStorage.removeItem("organizationId");
}

const at = (minutesAgo) =>
  new Date(Date.now() - minutesAgo * 60_000).toISOString();

export function revisionView(revision, overrides = {}) {
  return {
    revision,
    status: "superseded",
    message: null,
    createdAt: at(60 - revision),
    builtAt: at(59 - revision),
    liveAt: at(58 - revision),
    bundle: {
      sha256: `${revision}`.repeat(64).slice(0, 64),
      contentSha256: "c".repeat(64),
      size: 2535,
      files: 4,
    },
    env: { SERVE_FIXTURE_GREETING: `hello-v${revision}` },
    secretRefs: [],
    studio: true,
    image: `deptab-ws-${ID}:r${revision}`,
    ...overrides,
  };
}

export function detailView(overrides = {}) {
  return {
    schemaVersion: "omega-workspace-deployments/v1",
    id: ID,
    name: "greeter",
    revision: 2,
    status: "live",
    url: "http://127.0.0.1:55408",
    studioUrl: "http://127.0.0.1:55408/",
    message: "Revision 2 is live.",
    // EE DEP-02 (views.ts): every deployment today is published on the
    // deployment host's loopback address only.
    urlReach: "deployment-host",
    urlNote: "Reachable from the deployment host only.",
    kind: "project",
    liveRevision: 2,
    revisionCount: 2,
    createdAt: at(60),
    updatedAt: at(2),
    operation: {
      seq: 2,
      action: "deploy",
      revision: 2,
      by: "acc_1",
      startedAt: at(3),
      status: "live",
      message: "Revision 2 is live.",
      endedAt: at(2),
    },
    revisions: [revisionView(2, { status: "live" }), revisionView(1)],
    history: [
      {
        seq: 1,
        at: at(50),
        action: "deploy",
        revision: 1,
        previousRevision: null,
        outcome: "live",
        by: "acc_1",
      },
      {
        seq: 2,
        at: at(2),
        action: "deploy",
        revision: 2,
        previousRevision: 1,
        outcome: "live",
        by: "acc_1",
      },
    ],
    health: { status: "ok", httpStatus: 200, revision: 2, checkedAt: at(0) },
    ...overrides,
  };
}

export const summaryOf = (detail) => {
  const {
    id,
    name,
    revision,
    status,
    url,
    studioUrl,
    message,
    urlReach,
    urlNote,
    kind,
    liveRevision,
    revisionCount,
    createdAt,
    updatedAt,
  } = detail;
  return {
    id,
    name,
    revision,
    status,
    url,
    studioUrl,
    message,
    urlReach,
    urlNote,
    kind,
    liveRevision,
    revisionCount,
    createdAt,
    updatedAt,
  };
};

/** A fake client with the real client's method names; every call is a vi.fn. */
export function fakeApi(overrides = {}) {
  const detail = detailView();
  return {
    list: vi.fn(async () => [summaryOf(detail)]),
    limits: vi.fn(async () => ({})),
    get: vi.fn(async () => detail),
    create: vi.fn(async () => detail),
    rollback: vi.fn(async () => detail),
    redeploy: vi.fn(async () => detail),
    revisionsList: vi.fn(async () => detail.revisions),
    updateScaling: vi.fn(async () => detail),
    updateTracing: vi.fn(async () => detail),
    rotateToken: vi.fn(async () => detail),
    remove: vi.fn(async () => ({
      id: ID,
      name: "greeter",
      containers: 1,
      images: 2,
      volume: true,
    })),
    health: vi.fn(async () => ({ health: detail.health, liveRevision: 2 })),
    credentials: vi.fn(async () => []),
    logs: vi.fn(() => ({ close: vi.fn(), done: new Promise(() => {}) })),
    ...overrides,
  };
}

/**
 * The real client over a fake network: each request goes through the shared
 * Omega client (fetch, then the answer's body, then OmegaError) as it does in
 * the browser, so a page shows what a customer reads for that answer.
 * `answer(route, init)` returns `[status, body]`; the body is sent as JSON.
 * `mintAssertion` is the sign-in step before each request; it can fail.
 */
export function realApi(
  answer,
  { mintAssertion = async () => ({ token: "t" }) } = {},
) {
  const fetchImpl = vi.fn(async (url, init) => {
    const route = String(url).slice(DEFAULT_OMEGA_API_BASE.length);
    const [status, body] = await answer(route, init);
    return new Response(JSON.stringify(body), {
      status,
      headers: { "content-type": "application/json" },
    });
  });
  const { omegaJson } = createOmegaClient({
    basePath: DEFAULT_OMEGA_API_BASE,
    fetchImpl,
    mintAssertion,
  });
  return { api: createDeploymentsApi({ omegaJson }), fetchImpl };
}

function LocationProbe() {
  const location = useLocation();
  return (
    <div data-testid="location">{`${location.pathname}${location.search}`}</div>
  );
}

const theme = createTheme({ palette: palette("light"), typography });

/**
 * A hosted agent registry that answers with no agents. The deployment page
 * reads the registry for its agent link, so a page rendered without a stub of
 * its own would send a real request.
 */
export function emptyHosted(overrides = {}) {
  return {
    list: vi.fn(async () => []),
    get: vi.fn(async () => {
      throw new Error("The empty registry has no agent records.");
    }),
    ...overrides,
  };
}

/**
 * Render a page under the shell's route shapes with a fake Omega client.
 * `parts` lists the product parts the server says work today
 * (omega_rollout/readiness.py): none by default, as on every deployment until
 * a part ships; every product is admitted. `displayMode` is the installation's
 * mode: self-hosted by default, "cloud" where plan limits apply.
 */
export function renderDeployments(
  element,
  {
    api = fakeApi(),
    route = "/dashboard/deployments",
    parts = [],
    hosted = emptyHosted(),
    displayMode = "oss",
  } = {},
) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false, refetchInterval: false },
      mutations: { retry: false },
    },
  });
  // An own server has no plans, and then nobody asks for them.
  queryClient.setQueryData(["deployment-info"], {
    data: { result: { mode: "cloud" } },
  });
  queryClient.setQueryData(CAPABILITIES_QUERY_KEY, {
    data: capabilitiesAnswer({ parts, displayMode }),
  });
  function Wrapper({ children }) {
    return (
      <HelmetProvider>
        <QueryClientProvider client={queryClient}>
          <ThemeProvider theme={theme}>
            <SnackbarProvider>
              <DeploymentsApiProvider api={api}>
                <AgentsApiProvider hosted={hosted}>
                  <MemoryRouter initialEntries={[route]}>
                    {children}
                    <LocationProbe />
                  </MemoryRouter>
                </AgentsApiProvider>
              </DeploymentsApiProvider>
            </SnackbarProvider>
          </ThemeProvider>
        </QueryClientProvider>
      </HelmetProvider>
    );
  }
  Wrapper.propTypes = { children: PropTypes.node };
  const result = render(
    <Routes>
      <Route path="/dashboard/deployments" element={element} />
      <Route path="/dashboard/deployments/new" element={element} />
      <Route path="/dashboard/deployments/:id/:tab?" element={element} />
    </Routes>,
    { wrapper: Wrapper },
  );
  return { ...result, api, hosted, queryClient };
}
