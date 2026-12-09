import React from "react";
import { screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { resetAccessTokensForTests } from "../lib/accessTokens";
import { deploymentPath } from "../lib/links";
import { ID, renderDeployments } from "./helpers";
import { session, workspace } from "./session-mock";

// Hygiene, not behaviour: the shared render helper answers the agent registry
// itself, so a test of the deployment page never sends a real request for it.

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));
// The Observe traces grid is its own surface and heavy to load.
vi.mock("src/sections/projects/LLMTracing/TraceGrid", () => ({
  default: () => null,
}));

const { default: DeploymentDetailPage } = await import(
  "../DeploymentDetailPage"
);

let fetchSpy;

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
  resetAccessTokensForTests();
  fetchSpy = vi
    .spyOn(globalThis, "fetch")
    .mockRejectedValue(new Error("No network in this test."));
});

afterEach(() => {
  fetchSpy.mockRestore();
});

describe("the deployment page under the shared render helper", () => {
  it("asks the stub registry for the agent link and sends no request to /workspace/agents", async () => {
    const { hosted } = renderDeployments(<DeploymentDetailPage />, {
      route: deploymentPath(ID),
    });
    await screen.findByTestId("deployment-status");
    await waitFor(() => expect(hosted.list).toHaveBeenCalledTimes(1));
    const urls = fetchSpy.mock.calls.map(([url]) => String(url));
    expect(urls.filter((url) => url.includes("/workspace/agents"))).toEqual([]);
    expect(screen.queryByRole("link", { name: /^Agent: / })).toBeNull();
  });
});
