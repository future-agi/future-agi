import { fireEvent, screen } from "@testing-library/react";
import { Route, Routes } from "react-router-dom";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import DeploymentNewPage from "../DeploymentNewPage";
import { ID, detailView, fakeApi, renderDeployments } from "./helpers";
import { session, workspace } from "./session-mock";

const auth = vi.hoisted(() => ({ role: "Owner" }));
const planState = vi.hoisted(() => ({ current: "developer" }));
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
  useDeploymentPlan: () => planState.current,
}));

beforeEach(() => {
  auth.role = "Owner";
  planState.current = "developer";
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

    const maxReplicas = screen.getByTestId("scaling-max-replicas");
    expect(maxReplicas).toHaveValue(2);
    expect(screen.queryByText(/Exceeds plan cap/)).toBeNull();
    expect(screen.queryByText(/Grandfathered at/)).toBeNull();

    fireEvent.change(maxReplicas, { target: { value: "3" } });
    expect(
      screen.getByText("Exceeds plan cap of 2 replicas."),
    ).toBeInTheDocument();
    fireEvent.change(maxReplicas, { target: { value: "2" } });
    expect(screen.queryByText(/Exceeds plan cap/)).toBeNull();
  });

  it.each([
    ["https://greeter.agents.example.com", "network", true],
    ["http://127.0.0.1:4111", "deployment-host", false],
  ])(
    "says at %s which calls several replicas help: only where calls are spread",
    async (url, urlReach, isSaid) => {
      await openRedeploySettings(detailView({ url, urlReach }));
      expect(screen.getByTestId("scaling-max-replicas")).toBeVisible();
      expect(
        screen.queryAllByTestId("scaling-first-replica-note"),
      ).toHaveLength(isSaid ? 1 : 0);
    },
  );

  it("grandfathers a real saved scale.max above the plan cap", async () => {
    await openRedeploySettings(
      detailView({
        scaling: undefined,
        scale: { min: 0, max: 8, generation: 3 },
      }),
    );

    expect(screen.getByTestId("scaling-max-replicas")).toHaveValue(8);
    expect(
      screen.getByText(/Grandfathered at 8 replicas \(plan cap: 2\)/),
    ).toBeInTheDocument();
  });

  it("clamps to the plan cap and does not grandfather when the detail has no saved scaling at all", async () => {
    await openRedeploySettings(
      detailView({ scaling: undefined, scale: undefined }),
    );

    const maxReplicas = screen.getByTestId("scaling-max-replicas");
    expect(maxReplicas).toHaveValue(2);
    expect(screen.queryByText(/Exceeds plan cap/)).toBeNull();
    expect(screen.queryByText(/Grandfathered at/)).toBeNull();

    fireEvent.change(maxReplicas, { target: { value: "3" } });
    expect(
      screen.getByText("Exceeds plan cap of 2 replicas."),
    ).toBeInTheDocument();
  });
});

describe("Wizard scaling preservation across SessionGate remounts", () => {
  it("keeps a user-lowered max replica count on Team plan after SessionGate flips checking -> ready", async () => {
    planState.current = "team";
    const { rerender } = renderDeployments(<DeploymentNewPage />, {
      api: fakeApi(),
      route: "/dashboard/deployments/new",
    });

    await userEvent.click(await screen.findByTestId("sample-use"));
    await screen.findByTestId("bundle-summary");
    await userEvent.click(screen.getByTestId("wizard-continue"));

    const maxReplicas = screen.getByTestId("scaling-max-replicas");
    expect(maxReplicas).toHaveValue(5);

    fireEvent.change(maxReplicas, { target: { value: "1" } });
    expect(screen.getByTestId("scaling-max-replicas")).toHaveValue(1);

    const renderRoute = () => (
      <Routes>
        <Route path="/dashboard/deployments/new" element={<DeploymentNewPage />} />
      </Routes>
    );

    session.state = "checking";
    rerender(renderRoute());
    expect(screen.queryByTestId("scaling-max-replicas")).toBeNull();

    session.state = "ready";
    rerender(renderRoute());
    expect(screen.getByTestId("scaling-max-replicas")).toHaveValue(1);
  });
});
