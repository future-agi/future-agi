import React from "react";
import { screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { resetAccessTokensForTests } from "../lib/accessTokens";
import { ID, detailView, fakeApi, renderDeployments } from "./helpers";
import { session, workspace } from "./session-mock";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const { default: DeploymentDetailPage } = await import(
  "../DeploymentDetailPage"
);
const { AgentsApiProvider } = await import(
  "src/sections/omega/agents/api/AgentsApiContext"
);

const STOPPED = {
  at: "2026-11-30T03:00:00.000Z",
  by: "acc_1",
  reason: "Stopped from the console.",
};

function renderHeader(overrides) {
  const api = fakeApi({ get: vi.fn(async () => detailView(overrides)) });
  return renderDeployments(
    <AgentsApiProvider hosted={{ list: async () => [] }}>
      <DeploymentDetailPage />
    </AgentsApiProvider>,
    { api, route: `/dashboard/deployments/${ID}` },
  );
}

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
  resetAccessTokensForTests();
});

describe("the deployment header status", () => {
  it("reads Stopped for a live deployment that has been stopped", async () => {
    renderHeader({ status: "live", stopped: STOPPED });
    const chip = await screen.findByTestId("deployment-status");
    expect(within(chip).getByText("Stopped")).toBeInTheDocument();
  });

  it("does not say Revision 3 live beside the Stopped chip", async () => {
    renderHeader({
      status: "live",
      liveRevision: 3,
      urlReach: "network",
      stopped: STOPPED,
    });
    const tag = await screen.findByTestId("live-revision");
    expect(tag).toHaveTextContent(/^Revision 3 stopped$/);
    expect(screen.queryByText("Revision 3 live")).toBeNull();
  });

  it("does not say Revision 3 running beside the Stopped chip on a host-only deployment", async () => {
    renderHeader({ status: "live", liveRevision: 3, stopped: STOPPED });
    const tag = await screen.findByTestId("live-revision");
    expect(tag).toHaveTextContent(/^Revision 3 stopped$/);
    expect(screen.queryByText("Revision 3 running")).toBeNull();
  });

  it("still says Revision 3 live for a deployment that is not stopped", async () => {
    renderHeader({
      status: "live",
      liveRevision: 3,
      urlReach: "network",
      stopped: null,
    });
    expect(await screen.findByTestId("live-revision")).toHaveTextContent(
      /^Revision 3 live$/,
    );
  });

  it("reads Failed for a failed deployment that is not stopped", async () => {
    renderHeader({ status: "failed", stopped: null });
    const chip = await screen.findByTestId("deployment-status");
    expect(within(chip).getByText("Failed")).toBeInTheDocument();
  });
});
