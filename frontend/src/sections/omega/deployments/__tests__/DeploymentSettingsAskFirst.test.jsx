import React from "react";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { DeploymentEnvSecretsPane } from "../detail/DeploymentLiveWorkspace";
import {
  ID,
  detailView,
  fakeApi,
  questionIsRead,
  renderDeployments,
  revisionView,
} from "./helpers";
import { workspace } from "./session-mock";

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));

afterEach(() => {
  vi.useRealTimers();
});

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
  preDeploy: { command: ["npm", "run", "migrate"], timeoutSeconds: 600 },
  revisions: [
    revisionView(2, { status: "live", envGroupIds: ["grp-1"] }),
    revisionView(1),
  ],
  vulnerabilityWaivers: [
    {
      id: "vw-1",
      advisory: "GHSA-1",
      package: "left-pad",
      expiresAt: "2027-01-01T00:00:00Z",
    },
    {
      id: "vw-2",
      advisory: "GHSA-1",
      package: "right-pad",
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
      {
        id: "notif-1",
        kind: "slack",
        events: ["failed"],
        slackChannelId: "C1",
      },
      {
        id: "notif-2",
        events: ["failed"],
        notificationSubscriptionId: "sub-7",
      },
      {
        id: "notif-3",
        kind: "slack",
        events: ["failed"],
        slackChannelId: "C2",
      },
      {
        id: "notif-4",
        kind: "email",
        events: ["failed", "rolled_back"],
        memberAccountIds: ["acc-1", "acc-2"],
      },
    ],
    targetKinds: [
      { kind: "webhook", state: "ready" },
      { kind: "slack", state: "ready", channels: [{ id: "C1", name: "ops" }] },
      {
        kind: "email",
        state: "ready",
        recipients: [{ accountId: "acc-1", email: "ada@example.com" }],
      },
    ],
  }),
  listEnvGroups: async () => [
    { id: "grp-1", name: "shared", revision: 1, names: ["REGION", "TIER"] },
    { id: "grp-2", name: "spare", revision: 1, names: ["COLOR"] },
  ],
  getModelSpendLimit: async () => ({
    monthlyLimitMicros: 250_000_000,
    spentThisMonthMicros: 0,
    state: "ok",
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
    {
      id: "al-1",
      metric: "error_rate",
      threshold: 0.05,
      windowMinutes: 5,
      notificationSubscriptionId: "sub-1",
    },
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
    "access",
    "access-key-rotate-key-1",
    "rotateAccessKey",
    "Programs that use the current secret can call greeter for 24 more hours.",
  ],
  [
    "automation",
    "deploy-hook-rotate-hook-1",
    "rotateDeployHook",
    "The current token stops at once.",
  ],
  [
    "general",
    "github-webhook-secret-rotate",
    "rotateGithubWebhookSecret",
    "A push deploys nothing until you enter the new one",
  ],
  [
    "environment",
    "env-group-toggle-grp-1",
    "unlinkEnvGroup",
    "deployed without what it has from this group: REGION, TIER.",
  ],
  [
    "resources",
    "model-spend-limit-clear",
    "setModelSpendLimit",
    "What greeter spends on models is no longer stopped at $250.00 a month.",
  ],
  [
    "resources",
    "pre-deploy-clear",
    "updatePreDeploy",
    "The next deploys go live without running it first.",
  ],
  [
    "health",
    "alert-delete-al-1",
    "deleteAlert",
    "This alert tells nobody any more when it happens.",
  ],
  [
    "health",
    "alert-delete-al-2",
    "deleteAlert",
    "This alert sends no message. After this the page does not show it any more.",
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
      const last = await screen.findByTestId(`${button}-dialog-submit`);
      questionIsRead();
      await userEvent.click(last);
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
    ["automation", "notification-delete-notif-1", "Slack #ops: failed."],
    ["automation", "notification-delete-notif-2", "Webhook sub-7: failed."],
    // A channel the server no longer lists, and somebody who has left.
    ["automation", "notification-delete-notif-3", "Slack C2: failed."],
    [
      "automation",
      "notification-delete-notif-4",
      "Email to ada@example.com, a member who cannot get email: failed, rolled back.",
    ],
    ["access", "access-key-rotate-key-1", "a new secret for backend?"],
    ["automation", "deploy-hook-rotate-hook-1", "the deploy hook release?"],
    ["general", "github-webhook-secret-rotate", "for acme/agent?"],
    ["environment", "env-group-toggle-grp-1", "Unlink shared?"],
    ["domains", "domain-remove-bot.example.com", "Remove bot.example.com?"],
    ["general", "github-disconnect-btn", "Disconnect acme/agent?"],
    ["health", "waiver-delete-vw-1", "the waiver for GHSA-1 in left-pad?"],
    ["health", "waiver-delete-vw-2", "the waiver for GHSA-1 in right-pad?"],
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
      const last = await screen.findByTestId(`${button}-dialog-submit`);
      questionIsRead();
      await userEvent.dblClick(last);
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
    questionIsRead();
    await userEvent.click(question.getByRole("button", { name: "Cancel" }));
    expect(last).toBeInTheDocument();
    await userEvent.click(last);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(send).not.toHaveBeenCalled();
  });

  // On a phone the last button of the question lies over the button in the row,
  // on a wide screen the dark page beside the question does.
  it("takes the second half of a double click neither for a yes nor for a no", async () => {
    const send = vi.fn(async () => ({}));
    openSection("health", { deleteVulnerabilityWaiver: send });
    await userEvent.click(await screen.findByTestId("waiver-delete-vw-1"));
    const last = await screen.findByTestId("waiver-delete-vw-1-dialog-submit");
    const beside = document.querySelector(".MuiDialog-container");
    vi.setSystemTime(Date.now());
    await userEvent.click(last);
    await userEvent.click(beside);
    // Long enough for a question that was closed to fade out.
    await act(() => new Promise((done) => setTimeout(done, 400)));
    expect(send).not.toHaveBeenCalled();
    expect(screen.getByRole("dialog")).toBeInTheDocument();

    questionIsRead();
    await userEvent.click(beside);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(send).not.toHaveBeenCalled();
  });

  it("says that a new secret also ends the one before, while that still works", async () => {
    openSection("access", {
      listAccessKeys: async () => ({
        keys: [
          {
            id: "key-1",
            name: "backend",
            previousSecretExpiresAt: "2999-01-01T00:00:00Z",
          },
          {
            id: "key-2",
            name: "worker",
            previousSecretExpiresAt: "2020-01-01T00:00:00Z",
          },
        ],
      }),
    });
    const ENDS =
      "The secret from before, which still works now, stops at once.";
    await userEvent.click(await screen.findByTestId("access-key-rotate-key-1"));
    const question = await screen.findByRole("dialog");
    expect(question).toHaveTextContent(ENDS);
    await userEvent.click(
      within(question).getByRole("button", { name: "Cancel" }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await userEvent.click(screen.getByTestId("access-key-rotate-key-2"));
    expect(await screen.findByRole("dialog")).not.toHaveTextContent(ENDS);
  });

  it("links a group and clears the build cache at once: neither takes anything away", async () => {
    const linkEnvGroup = vi.fn(async () => ({}));
    const view = openSection("environment", { linkEnvGroup });
    await userEvent.click(await screen.findByTestId("env-group-toggle-grp-2"));
    await waitFor(() => expect(linkEnvGroup).toHaveBeenCalledTimes(1));
    view.unmount();

    const clearBuildCache = vi.fn(async () => ({}));
    openSection("resources", { clearBuildCache });
    await userEvent.click(await screen.findByTestId("build-cache-clear-btn"));
    await waitFor(() => expect(clearBuildCache).toHaveBeenCalledTimes(1));
  });

  // It has no such secret, and the server answers "not found".
  it("offers no new webhook secret for a repository connected through the GitHub App", async () => {
    openSection("general", {
      getGithubSource: async () => ({
        connected: true,
        mode: "app",
        repo: "acme/agent",
        branch: "main",
      }),
    });
    expect(
      await screen.findByTestId("github-disconnect-btn"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Rotate webhook secret")).toBeNull();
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
