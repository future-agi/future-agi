import { fireEvent, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import DeploymentNewPage from "../DeploymentNewPage";
import { ID, detailView, fakeApi, renderDeployments } from "./helpers";
import { session, workspace } from "./session-mock";

const auth = vi.hoisted(() => ({ role: "Owner" }));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => auth,
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));
vi.mock("../lib/useDeploymentPlan", async (importOriginal) => ({
  ...(await importOriginal()),
  useDeploymentPlan: () => "developer",
}));

beforeEach(() => {
  auth.role = "Owner";
  Object.assign(session, { state: "ready", code: null, message: null });
});

afterEach(() => {
  vi.restoreAllMocks();
});

async function openRedeploySettings(detail) {
  renderDeployments(<DeploymentNewPage />, {
    api: fakeApi({ get: vi.fn(async () => detail) }),
    route: `/dashboard/deployments/new?deployment=${ID}`,
  });
  await userEvent.click(await screen.findByTestId("sample-use"));
  await screen.findByTestId("bundle-summary");
  await userEvent.click(screen.getByTestId("wizard-continue"));
}

describe("Redeploy wizard replica cap on the Developer plan", () => {
  it("enforces the cap for a detail that carries only scale, never grandfathering the default 5", async () => {
    await openRedeploySettings(
      detailView({
        scaling: undefined,
        scale: { min: 0, max: 2, generation: 3 },
      }),
    );

    expect(
      screen.getByText("Exceeds plan cap of 2 replicas."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Grandfathered at/)).toBeNull();

    const maxReplicas = screen.getByTestId("scaling-max-replicas");
    fireEvent.change(maxReplicas, { target: { value: "2" } });
    expect(screen.queryByText(/Exceeds plan cap/)).toBeNull();
    fireEvent.change(maxReplicas, { target: { value: "3" } });
    expect(
      screen.getByText("Exceeds plan cap of 2 replicas."),
    ).toBeInTheDocument();
  });

  it("grandfathers a real saved scale.max above the plan cap", async () => {
    await openRedeploySettings(
      detailView({
        scaling: undefined,
        scale: { min: 0, max: 8, generation: 3 },
      }),
    );

    expect(
      screen.getByText(/Grandfathered at 8 replicas \(plan cap: 2\)/),
    ).toBeInTheDocument();
  });

  it("does not grandfather when the detail has no saved scaling at all", async () => {
    await openRedeploySettings(
      detailView({ scaling: undefined, scale: undefined }),
    );

    expect(
      screen.getByText("Exceeds plan cap of 2 replicas."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Grandfathered at/)).toBeNull();
  });
});
