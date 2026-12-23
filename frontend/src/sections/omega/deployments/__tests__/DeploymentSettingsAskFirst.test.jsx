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
  url: "https://greeter.example.com",
  urlReach: "network",
  previousTokenExpiresAt: new Date(Date.now() + 3_600_000).toISOString(),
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
    { id: "cron-2", schedule: "0 3 * * *", method: "POST", path: "/night" },
  ],
  listCronRuns: async () => [],
  listDeployHooks: async () => [{ id: "hook-1", name: "release" }],
  listRunNotices: async () => ({ notices: [], nextCursor: null }),
  listNotifications: async () => ({
    rules: [
      { id: "notif-1", kind: "slack", events: ["failed"] },
      { id: "notif-2", events: ["live", "rolled_back"] },
    ],
    targetKinds: {},
  }),
  listDomains: async () => [
    { hostname: "bot.example.com", state: "attached", certificate: "active" },
    { hostname: "new.example.com", state: "pending", certificate: "none" },
  ],
  getGithubSource: async () => ({
    connected: true,
    mode: "public-webhook",
    repo: "acme/agent",
    branch: "main",
  }),
  getPreviewSettings: async () => ({ enabled: true, secrets: "none" }),
  listPreviews: async () => [],
  listAlerts: async () => [
    { id: "al-1", metric: "error_rate", threshold: 0.05, windowMinutes: 5 },
    { id: "al-2", kind: "event", events: ["failed"] },
  ],
  listAlertNotificationTargets: async () => [],
};

/** Open a section of the settings; `api` answers besides the reads. */
const openSection = (section, api) =>
  renderDeployments(<DeploymentEnvSecretsPane deployment={deployment} />, {
    api: fakeApi({ ...reads, ...api }),
    route: `/dashboard/deployments/${ID}/settings?section=${section}`,
  });

/** An answer that takes a moment, so the page has not moved on yet. */
const slowly = () =>
  new Promise((done) => {
    setTimeout(() => done({}), 100);
  });

const BUTTONS = [
  // [section, button, request, what the question says is lost]
  [
    "access",
    "access-key-revoke-key-1",
    "revokeAccessKey",
    "Programs that use it can no longer call greeter.",
  ],
  [
    "access",
    "earlier-token-stop",
    "stopPreviousToken",
    "Programs that still use it can no longer call greeter. The current token goes on working.",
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
];

describe("what the settings take away", () => {
  it.each(BUTTONS)(
    "in %s, %s asks first and says what is lost",
    async (...row) => {
      const [section, button, request, lost] = row;
      const send = vi.fn(async () => ({}));
      openSection(section, { [request]: send });

      await userEvent.click(await screen.findByTestId(button));
      const question = await screen.findByRole("dialog");
      expect(question).toHaveTextContent(lost);
      // A screen reader reads it out with the title.
      expect(question).toHaveAccessibleDescription(
        expect.stringContaining(lost),
      );
      await userEvent.click(
        within(question).getByRole("button", { name: "Cancel" }),
      );
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      expect(send).not.toHaveBeenCalled();

      await userEvent.click(screen.getByTestId(button));
      await userEvent.click(
        await screen.findByTestId(`${button}-dialog-submit`),
      );
      await waitFor(() => expect(send).toHaveBeenCalledTimes(1));
      expect(send.mock.calls[0][0]).toBe(ID);
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    },
  );

  // The page behind is dark, and two rows ask the same question otherwise.
  it.each([
    ["access", "access-key-revoke-key-1", "Revoke the access key backend?"],
    ["automation", "cron-delete-cron-1", "0 * * * * · POST /tick runs no more"],
    [
      "automation",
      "cron-delete-cron-2",
      "0 3 * * * · POST /night runs no more",
    ],
    [
      "automation",
      "deploy-hook-revoke-hook-1",
      "Revoke the deploy hook release?",
    ],
    ["automation", "notification-delete-notif-1", "slack: failed."],
    [
      "automation",
      "notification-delete-notif-2",
      "webhook: live, rolled_back.",
    ],
    ["domains", "domain-remove-bot.example.com", "Remove bot.example.com?"],
    ["general", "github-disconnect-btn", "Disconnect acme/agent?"],
    ["health", "waiver-delete-vw-1", "Remove the waiver for GHSA-1?"],
    ["health", "alert-delete-al-1", "error_rate > 0.05 (5m)."],
    ["health", "alert-delete-al-2", "Lifecycle: failed."],
  ])("in %s, %s says which one goes", async (section, button, which) => {
    openSection(section, {});
    await userEvent.click(await screen.findByTestId(button));
    expect(await screen.findByRole("dialog")).toHaveTextContent(which);
  });

  it("does not say that calls stop for an address that is not verified yet", async () => {
    openSection("domains", {});
    await userEvent.click(
      await screen.findByTestId("domain-remove-new.example.com"),
    );
    const question = await screen.findByRole("dialog");
    expect(question).toHaveTextContent(
      "This address is not verified yet, so no calls reach greeter through it.",
    );
    expect(question).not.toHaveTextContent("no longer reach");
  });

  // The answer to a second request is "not found": an error next to the success.
  it.each(BUTTONS)(
    "in %s, a double click on the last button of %s sends one request",
    async (section, button, request) => {
      const send = vi.fn(slowly);
      openSection(section, { [request]: send });
      await userEvent.click(await screen.findByTestId(button));
      await userEvent.dblClick(
        await screen.findByTestId(`${button}-dialog-submit`),
      );
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      expect(send).toHaveBeenCalledTimes(1);
    },
  );

  it("sends nothing when the last button is pressed while a cancelled question fades out", async () => {
    const send = vi.fn(async () => ({}));
    openSection("access", { revokeAccessKey: send });
    await userEvent.click(await screen.findByTestId("access-key-revoke-key-1"));
    const question = within(await screen.findByRole("dialog"));
    const last = question.getByRole("button", { name: "Revoke" });
    await userEvent.click(question.getByRole("button", { name: "Cancel" }));
    expect(last).toBeInTheDocument();
    await userEvent.click(last);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(send).not.toHaveBeenCalled();
  });

  // The server leaves these previews up, so the question does not promise it.
  it("says nothing about previews for a repository connected through the GitHub App", async () => {
    openSection("general", {
      getGithubSource: async () => ({
        connected: true,
        mode: "app",
        repo: "acme/agent",
        branch: "main",
      }),
    });
    await userEvent.click(await screen.findByTestId("github-disconnect-btn"));
    const question = await screen.findByRole("dialog");
    expect(question).toHaveTextContent(
      "A push no longer deploys. What runs now stays.",
    );
    expect(question).not.toHaveTextContent(/preview/);
  });
});
