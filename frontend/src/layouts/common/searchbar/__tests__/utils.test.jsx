import React from "react";
import { cleanup, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CAPABILITIES_QUERY_KEY } from "src/hooks/useCapabilities";
import { useNavData } from "src/layouts/dashboard/config-navigation";
import { applyFilter, getAllItems } from "../utils";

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

let queryClient;
afterEach(() => {
  cleanup();
  queryClient?.clear();
});

function loadSearchItems() {
  queryClient = new QueryClient({
    defaultOptions: { queries: { retryDelay: 0 } },
  });
  queryClient.setQueryData(CAPABILITIES_QUERY_KEY, {
    data: {
      metrics_enabled: true,
      features: { fix_my_agent: { allowed: true } },
    },
  });
  const { result } = renderHook(() => useNavData(), {
    wrapper: ({ children }) => (
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>{children}</MemoryRouter>
      </QueryClientProvider>
    ),
  });
  return getAllItems({ data: result.current });
}

describe("searchbar command index for RL Environments", () => {
  it("finds Environments and Epochs when searching RL environments and never labels them Simulate", () => {
    const items = loadSearchItems();

    const rlMatches = applyFilter({
      inputData: items,
      query: "RL environments",
    });

    expect(rlMatches.map((item) => item.title)).toEqual(
      expect.arrayContaining(["Environments", "Epochs"]),
    );
    for (const item of rlMatches) {
      expect(item.group).toBe("Environments");
      expect(item.group).not.toMatch(/simulate/i);
    }

    const reinforcementMatches = applyFilter({
      inputData: items,
      query: "reinforcement learning",
    });
    expect(reinforcementMatches.map((item) => item.title)).toEqual(
      expect.arrayContaining(["Environments", "Epochs"]),
    );
  });

  it.each(["RL", "RL environment", "environment", "simulation", "Simulate"])(
    "finds the Environments page for %s",
    (query) => {
      const matches = applyFilter({ inputData: loadSearchItems(), query });
      expect(matches).toEqual(
        expect.arrayContaining([
          expect.objectContaining({
            title: "Environments",
            path: "/dashboard/simulate/environments",
          }),
        ]),
      );
    },
  );

  it("preserves standard title and path searches and returns empty for unmatched queries", () => {
    const items = loadSearchItems();

    const epochMatches = applyFilter({ inputData: items, query: "Epochs" });
    expect(epochMatches).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          title: "Epochs",
          group: "Environments",
          path: "/dashboard/simulate/improvements",
        }),
      ]),
    );

    const tracingMatches = applyFilter({ inputData: items, query: "Tracing" });
    expect(tracingMatches.map((item) => item.title)).toContain("Tracing");
    const evalMatches = applyFilter({ inputData: items, query: "/dashboard/evaluations" });
    expect(evalMatches.map((item) => item.title)).toContain("Evals");

    expect(
      applyFilter({ inputData: items, query: "nonexistent-command-xyz" }),
    ).toEqual([]);
  });
});
