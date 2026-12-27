import React from "react";
import { screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import { DeploymentEnvSecretsPane } from "../detail/DeploymentLiveWorkspace";
import { ID, detailView, fakeApi, renderDeployments } from "./helpers";
import { session, workspace } from "./session-mock";

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

it("names the page that takes a secret where a deployment has none to pick", async () => {
  renderDeployments(<DeploymentEnvSecretsPane deployment={detailView()} />, {
    api: fakeApi(),
    route: `/dashboard/deployments/${ID}/settings?section=environment`,
  });
  const card = await screen.findByTestId("settings-secret-refs-editor");
  expect(card).toHaveTextContent(
    "This workspace has no secrets yet. Owners and admins add them under Secrets on the Deployments page.",
  );
});
