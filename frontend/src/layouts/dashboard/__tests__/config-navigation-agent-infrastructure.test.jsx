import { cleanup, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CAPABILITIES_QUERY_KEY } from "src/hooks/useCapabilities";
import { OmegaError } from "src/sections/omega/shared/omegaStates";

import { useNavData } from "../config-navigation";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { organization_role: "Owner" } }),
}));

let activeWorkspaceId = "ws-1";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: activeWorkspaceId,
    currentWorkspaceRole: null,
  }),
}));

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn() },
}));

// The deployment runs Omega (VITE_OMEGA_CONSOLE=1).
vi.mock("src/sections/omega/shell/flags", async (importOriginal) => ({
  ...(await importOriginal()),
  isOmegaConsoleEnabled: () => true,
}));

let queryClient;
afterEach(() => {
  cleanup();
  queryClient?.clear();
  activeWorkspaceId = "ws-1";
});

function navFor(capabilities, seedQueries) {
  queryClient = new QueryClient({
    defaultOptions: { queries: { retryDelay: 0 } },
  });
  queryClient.setQueryData(CAPABILITIES_QUERY_KEY, { data: capabilities });
  seedQueries?.(queryClient);
  const { result } = renderHook(() => useNavData(), {
    wrapper: ({ children }) => (
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>{children}</MemoryRouter>
      </QueryClientProvider>
    ),
  });
  return result.current;
}

const admitted = { allowed: true, reason_code: null };
const notAdmitted = { allowed: false, reason_code: "PRODUCT_NOT_ADMITTED" };

describe("Agent infrastructure sidebar group", () => {
  it("lists Studio, Deployments, Sandboxes and Hub for an admitted self-hosted org", () => {
    const sections = navFor({
      display_mode: "oss",
      metrics_enabled: true,
      features: {
        omega_studio_tab: admitted,
        omega_deployments: admitted,
        omega_sandboxes: admitted,
        omega_hub: admitted,
      },
    });

    const subheaders = sections.map((s) => s.subheader);
    const group = sections.find((s) => s.subheader === "Agent infrastructure");
    expect(group?.items.map((item) => [item.title, item.path])).toEqual([
      ["Studio", "/dashboard/studio"],
      ["Deployments", "/dashboard/deployments"],
      ["Sandboxes", "/dashboard/sandboxes"],
      ["Hub", "/dashboard/hub"],
    ]);
    expect(subheaders.indexOf("Agent infrastructure")).toBe(
      subheaders.indexOf("BUILD") + 1,
    );
  });

  it("leaves the group out when no Omega product is admitted", () => {
    const sections = navFor({
      display_mode: "oss",
      metrics_enabled: true,
      features: {
        omega_studio_tab: notAdmitted,
        omega_deployments: notAdmitted,
        omega_sandboxes: notAdmitted,
        omega_hub: notAdmitted,
      },
    });

    expect(sections.map((s) => s.subheader)).not.toContain(
      "Agent infrastructure",
    );
  });

  it("labels Deployments Set up on self-hosted when no deployment engine is configured", () => {
    const sections = navFor(
      {
        display_mode: "oss",
        metrics_enabled: true,
        features: {
          omega_studio_tab: admitted,
          omega_deployments: admitted,
          omega_sandboxes: admitted,
          omega_hub: admitted,
        },
      },
      (qc) => {
        const query = qc
          .getQueryCache()
          .build(qc, { queryKey: ["omega-deployments", "ws-1", "list"] });
        query.setState({
          status: "error",
          error: new OmegaError({
            state: "unavailable",
            status: 503,
            code: "deployments_unavailable",
            reason: "dedicated_engine_required",
          }),
        });
      },
    );

    const group = sections.find((s) => s.subheader === "Agent infrastructure");
    const deployments = group?.items.find(
      (item) => item.title === "Deployments",
    );
    expect(deployments?.path).toBe("/dashboard/deployments");
    expect(deployments?.info?.props?.children).toBe("Set up");
    const studio = group?.items.find((item) => item.title === "Studio");
    expect(studio?.info).toBeUndefined();
  });

  it("clears the Deployments Set up nav badge when a deployments list succeeds", () => {
    const sections = navFor(
      {
        display_mode: "oss",
        metrics_enabled: true,
        features: {
          omega_studio_tab: admitted,
          omega_deployments: admitted,
          omega_sandboxes: admitted,
          omega_hub: admitted,
        },
      },
      (qc) => {
        qc.setQueryData(["omega-deployments", "ws-1", "list"], []);
      },
    );

    const group = sections.find((s) => s.subheader === "Agent infrastructure");
    const deployments = group?.items.find(
      (item) => item.title === "Deployments",
    );
    expect(deployments?.info).toBeUndefined();
  });

  it("scopes Deployments Set up badge strictly to the active workspace", () => {
    const capabilities = {
      display_mode: "oss",
      metrics_enabled: true,
      features: {
        omega_studio_tab: admitted,
        omega_deployments: admitted,
        omega_sandboxes: admitted,
        omega_hub: admitted,
      },
    };
    const seedTwoWorkspaces = (qc) => {
      const wsA = qc
        .getQueryCache()
        .build(qc, { queryKey: ["omega-deployments", "ws-a", "list"] });
      wsA.setState({
        status: "error",
        error: new OmegaError({
          state: "unavailable",
          status: 503,
          code: "deployments_unavailable",
          reason: "dedicated_engine_required",
        }),
      });
      qc.setQueryData(["omega-deployments", "ws-b", "list"], []);
    };

    // Active workspace A still shows Set up despite workspace B having a cached success.
    activeWorkspaceId = "ws-a";
    const sectionsA = navFor(capabilities, seedTwoWorkspaces);
    const deploymentsA = sectionsA
      .find((s) => s.subheader === "Agent infrastructure")
      ?.items.find((item) => item.title === "Deployments");
    expect(deploymentsA?.info?.props?.children).toBe("Set up");

    // Switching to workspace B clears the Set up badge using B's own cached list.
    cleanup();
    queryClient?.clear();
    activeWorkspaceId = "ws-b";
    const sectionsB = navFor(capabilities, seedTwoWorkspaces);
    const deploymentsB = sectionsB
      .find((s) => s.subheader === "Agent infrastructure")
      ?.items.find((item) => item.title === "Deployments");
    expect(deploymentsB?.info).toBeUndefined();

    // Switching to an uncached/loading workspace C does not inherit A's error.
    cleanup();
    queryClient?.clear();
    activeWorkspaceId = "ws-c";
    const sectionsC = navFor(capabilities, seedTwoWorkspaces);
    const deploymentsC = sectionsC
      .find((s) => s.subheader === "Agent infrastructure")
      ?.items.find((item) => item.title === "Deployments");
    expect(deploymentsC?.info).toBeUndefined();

    // Absent workspace ID fails safe (no stale Set up badge).
    cleanup();
    queryClient?.clear();
    activeWorkspaceId = null;
    const sectionsNull = navFor(capabilities, seedTwoWorkspaces);
    const deploymentsNull = sectionsNull
      .find((s) => s.subheader === "Agent infrastructure")
      ?.items.find((item) => item.title === "Deployments");
    expect(deploymentsNull?.info).toBeUndefined();
  });
});
