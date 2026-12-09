import React, { Suspense } from "react";
import { MemoryRouter, Outlet, useRoutes } from "react-router-dom";
import { render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { paths } from "src/routes/paths";
import {
  ShellTestProviders,
  ensureWebStorage,
} from "src/sections/omega/shell/__tests__/test-providers";
import { resetHostPathForTests } from "src/sections/omega/shell/products";

// The agents pages read the registry through AgentsApiContext. Its clients are
// replaced by ones that never answer, so no request leaves the test and the
// pages stay in their loading state.
vi.mock("src/sections/omega/agents/api/AgentsApiContext", async () => {
  const React = await import("react");
  const never = () => new Promise(() => {});
  const value = {
    hosted: { list: never, get: never },
    local: { server: () => null, list: never, get: never, runs: never },
    deployments: null,
  };
  return {
    AgentsApiProvider: ({ children }) => children,
    useAgentsApi: () => React.useMemo(() => value, []),
  };
});
vi.mock("src/auth/guard", () => ({ AuthGuard: ({ children }) => children }));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "u1" }, logout: () => {} }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws-a" }),
}));

const { omegaDashboardRoutes } = await import("../omega");

const AGENT_ID = "agt_01JDX4Q8Z6M2N5P7R9S3T4V6W8";
const NOT_ENABLED = "Agents and sandboxes aren't turned on";

function Table({ enabled }) {
  return useRoutes([
    {
      path: "/dashboard",
      element: (
        <div data-testid="host-layout">
          <Suspense fallback={null}>
            <Outlet />
          </Suspense>
        </div>
      ),
      children: omegaDashboardRoutes({ enabled }),
    },
  ]);
}

function renderAt(path, enabled = true) {
  const stubbedFetch = vi.fn(() => new Promise(() => {}));
  vi.stubGlobal("fetch", stubbedFetch);
  render(
    <ShellTestProviders>
      <MemoryRouter initialEntries={[path]}>
        <Table enabled={enabled} />
      </MemoryRouter>
    </ShellTestProviders>,
  );
  return stubbedFetch;
}

describe("Agents routes", () => {
  beforeEach(() => ensureWebStorage());
  afterEach(() => {
    vi.unstubAllGlobals();
    resetHostPathForTests();
  });

  it("the path helpers point at the agents list and a record", () => {
    expect(paths.dashboard.deployments.agents.root).toBe(
      "/dashboard/deployments/agents",
    );
    expect(paths.dashboard.deployments.agents.detail("hosted", "agt_1")).toBe(
      "/dashboard/deployments/agents/hosted/agt_1",
    );
  });

  it("/dashboard/deployments/agents renders the Agents list inside the dashboard layout", async () => {
    renderAt("/dashboard/deployments/agents");
    const page = await screen.findByTestId(
      "omega-tab-agents",
      {},
      { timeout: 10_000 },
    );
    expect(screen.getByTestId("host-layout")).toContainElement(page);
    expect(within(page).getByRole("heading", { level: 1 })).toHaveTextContent(
      "Agents",
    );
  });

  it("an agent record path renders the record page inside the dashboard layout", async () => {
    renderAt(`/dashboard/deployments/agents/hosted/${AGENT_ID}`);
    const page = await screen.findByTestId(
      "omega-tab-agent-record",
      {},
      { timeout: 10_000 },
    );
    expect(screen.getByTestId("host-layout")).toContainElement(page);
    expect(within(page).getByRole("heading", { level: 1 })).toHaveTextContent(
      /^Agent$/,
    );
  });

  it("the agents routes do not shadow a deployment's detail page", async () => {
    renderAt("/dashboard/deployments/dep_42");
    expect(
      await screen.findByTestId(
        "omega-tab-deployment-detail",
        {},
        { timeout: 10_000 },
      ),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("omega-tab-agents")).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("omega-tab-agent-record"),
    ).not.toBeInTheDocument();
  });

  it.each([
    "/dashboard/deployments/agents",
    `/dashboard/deployments/agents/hosted/${AGENT_ID}`,
  ])(
    "with the console switch off, %s renders the not-enabled page",
    async (path) => {
      renderAt(path, false);
      expect(
        await screen.findByText(NOT_ENABLED, {}, { timeout: 10_000 }),
      ).toBeInTheDocument();
      expect(screen.queryByTestId("omega-tab-agents")).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("omega-tab-agent-record"),
      ).not.toBeInTheDocument();
    },
  );
});
