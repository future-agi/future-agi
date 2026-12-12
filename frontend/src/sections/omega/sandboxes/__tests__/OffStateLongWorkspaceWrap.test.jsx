import React from "react";
import { screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import { CAPS, fakeApi, renderSandboxes } from "./helpers";
import { c1 } from "./recoveryFixtures";
import { session } from "./session-mock";

const WORKSPACE =
  "NorthAmericaWorkspaceRevenueObservabilityPlatformEngineeringTeam";

vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useSafeAuthContext: () => ({ authenticated: false, role: "Member" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceId: "ws-a",
    currentWorkspaceDisplayName: WORKSPACE,
    currentWorkspaceName: "acme-labs",
  }),
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const { default: SandboxesListPage } = await import("../SandboxesListPage");

it("lets the member handoff wrap a long unbroken workspace name", async () => {
  const api = fakeApi({
    list: vi.fn(async () => ({
      schemaVersion: "omega-workspace-sandboxes/v1",
      sandboxes: [],
      facts: c1.wire,
      caps: {
        ...CAPS,
        sizes: [],
        templates: [],
        settings: { canEdit: false },
        createRefusal: {
          field: "deployment",
          code: "sandboxes_unavailable",
          reason: "Sandboxes are not enabled on this deployment.",
        },
      },
    })),
  });
  renderSandboxes(<SandboxesListPage />, { api });

  const handoff = await screen.findByText(
    `Send the copied request to your workspace admin (an Owner or Admin of ${WORKSPACE}) so they can ask the person who runs Future AGI for your organization to connect a sandbox host to this deployment.`,
  );
  expect(getComputedStyle(handoff).overflowWrap).toBe("anywhere");
});
