import React from "react";
import { cleanup, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CAPABILITIES_QUERY_KEY } from "src/hooks/useCapabilities";
import { useNavData } from "src/layouts/dashboard/config-navigation";
import { pageCommandsOf } from "../AppPageCommands";
import { rankCommands } from "../commandRegistry";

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

const ENVIRONMENTS = "/dashboard/simulate/environments";
const EPOCHS = "/dashboard/simulate/improvements";

let queryClient;
afterEach(() => {
  cleanup();
  queryClient?.clear();
});

// The palette's Go to rows, built from the real menu as AppPageCommands
// builds them for an Owner whose org has Epochs.
function goToCommands() {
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
  return pageCommandsOf(result.current, { role: "Owner" });
}

describe("command search for RL environments", () => {
  it.each([
    "RL",
    "RL environments",
    "RL environment",
    "environment",
    "environments",
    "reinforcement learning",
    "simulation",
    "Simulate",
  ])("%s finds Go to Environments", (query) => {
    const ranked = rankCommands(goToCommands(), query);
    expect(ranked).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          label: "Go to Environments",
          href: ENVIRONMENTS,
        }),
      ]),
    );
  });

  it.each(["Epoch", "Epochs", "RL environments", "Simulate"])(
    "%s finds Go to Epochs",
    (query) => {
      const ranked = rankCommands(goToCommands(), query);
      expect(ranked).toEqual(
        expect.arrayContaining([
          expect.objectContaining({ label: "Go to Epochs", href: EPOCHS }),
        ]),
      );
    },
  );

  it("labels the rows with the sidebar names, never the retired Simulate", () => {
    const commands = goToCommands();
    const environments = commands.find((c) => c.href === ENVIRONMENTS);
    const epochs = commands.find((c) => c.href === EPOCHS);
    expect(environments.label).toBe("Go to Environments");
    expect(environments.hint).toBe("Environments");
    expect(epochs.label).toBe("Go to Epochs");
    expect(epochs.hint).toBe("Environments");
    for (const cmd of commands) {
      expect(cmd.label).not.toMatch(/\bsimulate\b/i);
      expect(cmd.hint ?? "").not.toMatch(/\bsimulate\b/i);
    }
  });
});
