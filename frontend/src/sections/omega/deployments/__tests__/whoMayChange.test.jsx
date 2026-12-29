import React from "react";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import DeploymentDetailPage from "../DeploymentDetailPage";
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

beforeEach(() => {
  auth.role = "Owner";
  Object.assign(session, { state: "ready", code: null, message: null });
});

/** The page of an agent on revision 2, with revision 1 to go back to. */
async function openPage(tab = "revisions", overrides = {}) {
  const detail = detailView();
  const api = fakeApi({ get: vi.fn(async () => detail), ...overrides });
  renderDeployments(<DeploymentDetailPage />, {
    api,
    route: `/dashboard/deployments/${ID}/${tab}`,
  });
  await screen.findByTestId(`panel-${tab}`);
  return api;
}

const WRITES = ["deployment-redeploy-btn", "deployment-rollback-btn"];

describe("Who may change a deployment", () => {
  // The server refuses all three to anybody else, at the very last step.
  it.each(["Member", "Viewer", undefined])(
    "offers no Redeploy and no Roll back to the role %s",
    async (role) => {
      auth.role = role;
      await openPage();
      expect(screen.getAllByTestId("revision-row")).toHaveLength(2);
      for (const id of WRITES) expect(screen.queryByTestId(id)).toBeNull();
      expect(screen.queryByTestId("rollback")).toBeNull();
      // Reading stays.
      expect(screen.getByTestId("revision-diff-toggle")).toBeEnabled();
    },
  );

  it.each(["Owner", "Admin"])("offers them to the role %s", async (role) => {
    auth.role = role;
    await openPage();
    for (const id of WRITES) expect(screen.getByTestId(id)).toBeEnabled();
    expect(screen.getByTestId("rollback")).toBeEnabled();
  });
});

describe("What a question says to a screen reader", () => {
  const fromMenu = (kind) => async () => {
    await userEvent.click(screen.getByTestId("manage-menu"));
    await userEvent.click(await screen.findByTestId(`manage-${kind}`));
  };
  it.each([
    [
      "Redeploy",
      () => userEvent.click(screen.getByTestId("deployment-redeploy-btn")),
      "starts again with the same files and settings",
    ],
    [
      "Rollback",
      () => userEvent.click(screen.getByTestId("deployment-rollback-btn")),
      "Revision 2 is live now.",
    ],
    ["Pause", fromMenu("pause"), "answers no calls until you start it again"],
    ["Restart", fromMenu("restart"), "may not answer for a short time"],
    ["New access token", fromMenu("token"), "restarts with the new token"],
    ["Delete", fromMenu("delete"), "deletes its revisions, settings"],
  ])("reads out what %s does, not only its title", async (_, ask, words) => {
    await openPage();
    await ask();
    expect(await screen.findByRole("dialog")).toHaveAccessibleDescription(
      expect.stringContaining(words),
    );
  });
});
