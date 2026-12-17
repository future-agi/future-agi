import { cleanup, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CAPABILITIES_QUERY_KEY } from "src/hooks/useCapabilities";

import { useNavData } from "../config-navigation";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { organization_role: "Owner" } }),
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: null }),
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
});

function navFor(capabilities) {
  queryClient = new QueryClient({
    defaultOptions: { queries: { retryDelay: 0 } },
  });
  queryClient.setQueryData(CAPABILITIES_QUERY_KEY, { data: capabilities });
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
});
