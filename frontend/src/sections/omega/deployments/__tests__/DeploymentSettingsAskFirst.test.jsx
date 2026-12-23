import React from "react";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { DeploymentEnvSecretsPane } from "../detail/DeploymentLiveWorkspace";
import { ID, detailView, fakeApi, renderDeployments } from "./helpers";
import { workspace } from "./session-mock";

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));

const deployment = detailView({
  name: "greeter",
  liveRevision: 2,
  privateRegistry: {
    scope: "@acme",
    host: "npm.example.com",
    credentialName: "NPM",
  },
  vulnerabilityWaivers: [
    {
      id: "vw-1",
      advisory: "GHSA-1",
      package: "left-pad",
      expiresAt: "2027-01-01T00:00:00Z",
    },
  ],
});

/** The reads the sections make, with one row for everything that can go. */
const reads = {
  listAccessKeys: async () => ({ keys: [{ id: "key-1", name: "backend" }] }),
  getMetricsPush: async () => ({
    enabled: true,
    url: "https://metrics.example.com",
  }),
  listCronJobs: async () => [
    { id: "cron-1", schedule: "0 * * * *", method: "POST", path: "/tick" },
  ],
  listCronRuns: async () => [],
  listDeployHooks: async () => [{ id: "hook-1", name: "release" }],
  listRunNotices: async () => ({ notices: [], nextCursor: null }),
  listNotifications: async () => ({
    rules: [{ id: "notif-1", kind: "slack", events: ["failed"] }],
    targetKinds: {},
  }),
  listDomains: async () => [
    { hostname: "bot.example.com", state: "attached", certificate: "active" },
  ],
  getGithubSource: async () => ({
    connected: true,
    repo: "acme/agent",
    branch: "main",
  }),
  getPreviewSettings: async () => ({ enabled: true, secrets: "none" }),
  listPreviews: async () => [],
  listAlerts: async () => [
    { id: "al-1", metric: "error_rate", threshold: 0.05, windowMinutes: 5 },
  ],
  listAlertNotificationTargets: async () => [],
};

describe("what the settings take away", () => {
  it.each([
    // [section, button, request, what the question says is lost]
    [
      "access",
      "access-key-revoke-key-1",
      "revokeAccessKey",
      "Programs that use it can no longer call greeter.",
    ],
    [
      "access",
      "metrics-push-disable",
      "deleteMetricsPush",
      "The collector gets no more metrics",
    ],
    [
      "automation",
      "cron-delete-cron-1",
      "deleteCronJob",
      "the list of its past runs is deleted with it",
    ],
    [
      "automation",
      "deploy-hook-revoke-hook-1",
      "revokeDeployHook",
      "Whatever calls its address can no longer start a deploy.",
    ],
    [
      "automation",
      "notification-delete-notif-1",
      "deleteNotification",
      "Nobody is told about these events through it any more.",
    ],
    [
      "domains",
      "domain-remove-bot.example.com",
      "removeDomain",
      "Calls to this address no longer reach greeter.",
    ],
    [
      "general",
      "github-disconnect-btn",
      "disconnectGithubSource",
      "the open previews are taken down",
    ],
    [
      "health",
      "waiver-delete-vw-1",
      "deleteVulnerabilityWaiver",
      "The next deploy can be stopped by this advisory again.",
    ],
    [
      "health",
      "alert-delete-al-1",
      "deleteAlert",
      "Nobody is told any more when this happens.",
    ],
    [
      "resources",
      "private-registry-clear",
      "updatePrivateRegistry",
      "The next build no longer looks there for packages",
    ],
  ])("in %s, %s asks first and says what is lost", async (...row) => {
    const [section, button, request, lost] = row;
    const send = vi.fn(async () => ({}));
    renderDeployments(<DeploymentEnvSecretsPane deployment={deployment} />, {
      api: fakeApi({ ...reads, [request]: send }),
      route: `/dashboard/deployments/${ID}/settings?section=${section}`,
    });

    await userEvent.click(await screen.findByTestId(button));
    const question = await screen.findByRole("dialog");
    expect(question).toHaveTextContent(lost);
    await userEvent.click(
      within(question).getByRole("button", { name: "Cancel" }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(send).not.toHaveBeenCalled();

    await userEvent.click(screen.getByTestId(button));
    await userEvent.click(await screen.findByTestId(`${button}-dialog-submit`));
    await waitFor(() => expect(send).toHaveBeenCalledTimes(1));
    expect(send.mock.calls[0][0]).toBe(ID);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });
});
