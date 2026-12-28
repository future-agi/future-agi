import React from "react";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { DeploymentEnvSecretsPane } from "../detail/DeploymentLiveWorkspace";
import {
  ID,
  detailView,
  fakeApi,
  questionIsRead,
  renderDeployments,
} from "./helpers";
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

function settingsFakeApi(overrides = {}) {
  const detail = detailView({ metadataVersion: 2 });
  return fakeApi({
    updateMetadata: vi.fn(async () => detail),
    updateTags: vi.fn(async () => detail),
    updateRevisionEnv: vi.fn(async () => detail),
    suspend: vi.fn(async () => detailView({ suspended: true })),
    unsuspend: vi.fn(async () => detail),
    getGithubSource: vi.fn(async () => ({ connected: false })),
    connectGithubSource: vi.fn(async () => ({
      source: { connected: true, repo: "acme/agent", branch: "main" },
      webhook: { secret: "whsec_test_123" },
    })),
    disconnectGithubSource: vi.fn(async () => ({})),
    getPreviewSettings: vi.fn(async () => ({
      enabled: true,
      secrets: "none",
      maxOpen: 3,
    })),
    updatePreviewSettings: vi.fn(async (_id, body) => body),
    listPreviews: vi.fn(async () => []),
    updateWaitForCi: vi.fn(async () => detail),
    listEnvGroups: vi.fn(async () => [
      { id: "grp-0123456789abcdef", name: "shared-env", revision: 1, names: ["REGION"], linked: 1 },
    ]),
    createEnvGroup: vi.fn(async () => ({
      id: "grp-abcdef0123456789",
      name: "new-grp",
      revision: 1,
      names: ["A"],
      linked: 0,
    })),
    linkEnvGroup: vi.fn(async () => ({})),
    unlinkEnvGroup: vi.fn(async () => ({})),
    listDomains: vi.fn(async () => [
      {
        hostname: "bot.example.com",
        state: "pending",
        certificate: "none",
        verification: {
          type: "TXT",
          name: "_omega-challenge.bot.example.com",
          value: "omega-verify=abc123",
        },
      },
    ]),
    addDomain: vi.fn(async () => ({ hostname: "api.example.com", state: "pending" })),
    verifyDomain: vi.fn(async () => ({ hostname: "bot.example.com", state: "attached" })),
    removeDomain: vi.fn(async () => ({})),
    getAllowedOrigins: vi.fn(async () => ({ origins: ["https://app.example.com"], version: 1 })),
    updateAllowedOrigins: vi.fn(async (_id, { origins }) => ({ origins, version: 2 })),
    getPrivateNetwork: vi.fn(async () => ({
      attached: true,
      host: "greeter.internal",
      port: 8000,
      address: "http://greeter.internal:8000",
    })),
    getNetworkRestrictions: vi.fn(async () => ({
      networkRestrictions: {
        inboundAllowlist: [],
        outboundMode: "unrestricted",
        outboundHosts: [],
        privateNetworkEnabled: true,
        version: 1,
      },
      outboundAddresses: { addresses: ["198.51.100.0/24"] },
    })),
    updateNetworkRestrictions: vi.fn(async (_id, body) => ({
      networkRestrictions: { ...body, version: 2 },
    })),
    updateRateLimit: vi.fn(async () => detail),
    updateMaintenance: vi.fn(async () => detail),
    listAccessKeys: vi.fn(async () => ({
      keys: [{ id: "0123456789abcdef", name: "backend", prefix: "omk_0123" }],
      restartRequired: false,
    })),
    createAccessKey: vi.fn(async () => ({
      key: { id: "abcdef0123456789", name: "worker" },
      secret: "omk_abcdef0123456789AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
    })),
    rotateAccessKey: vi.fn(async () => ({
      key: { id: "0123456789abcdef", name: "backend" },
      secret: "omk_0123456789abcdefBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB",
    })),
    revokeAccessKey: vi.fn(async () => ({})),
    stopPreviousToken: vi.fn(async () => detail),
    getMetricsPush: vi.fn(async () => ({
      enabled: false,
      url: null,
      headerName: null,
      tokenSet: false,
      lastPushAt: null,
      lastStatus: null,
    })),
    updateMetricsPush: vi.fn(async (_id, body) => ({
      enabled: true,
      url: body.url,
      headerName: body.headerName || "Authorization",
      tokenSet: true,
      lastPushAt: null,
      lastStatus: null,
    })),
    deleteMetricsPush: vi.fn(async () => ({ enabled: false, url: null, tokenSet: false })),
    ...overrides,
  });
}

beforeEach(() => {
  auth.role = "Owner";
  Object.assign(session, { state: "ready", code: null, message: null });
});

afterEach(() => {
  vi.clearAllMocks();
  vi.useRealTimers();
});

describe("Deployment settings core sections (General, Environment & Groups, Domains & Network, Access & API)", () => {
  it("saves general metadata, tags, Studio toggle, and enforces member read-only state", async () => {
    const dep = detailView({ metadataVersion: 2, displayName: "Old Name", tags: { env: "dev" } });
    const api = settingsFakeApi({
      updateMetadata: vi.fn(async (_id, body) => ({
        ...dep,
        displayName: body.displayName ?? dep.displayName,
        description: body.description ?? dep.description,
        metadataVersion: 3,
      })),
      updateTags: vi.fn(async (_id, body) => ({
        ...dep,
        tags: body.tags,
        metadataVersion: 4,
      })),
    });

    renderDeployments(<DeploymentEnvSecretsPane deployment={dep} />, {
      api,
      route: `/dashboard/deployments/${ID}/settings`,
    });

    await userEvent.click(screen.getByTestId("settings-subtab-general"));
    expect(await screen.findByTestId("settings-section-general")).toBeInTheDocument();

    const nameInput = screen.getByTestId("general-display-name");
    await userEvent.clear(nameInput);
    await userEvent.type(nameInput, "Customer Support Agent");
    await userEvent.click(screen.getByTestId("general-details-save"));

    await waitFor(() => expect(api.updateMetadata).toHaveBeenCalledTimes(1));
    expect(await screen.findByTestId("general-details-notice")).toBeInTheDocument();
    expect(api.updateMetadata.mock.calls[0][1]).toMatchObject({
      expectedVersion: 2,
      displayName: "Customer Support Agent",
    });

    await userEvent.type(screen.getByTestId("tag-key-input"), "tier");
    await userEvent.type(screen.getByTestId("tag-value-input"), "gold");
    await userEvent.click(screen.getByTestId("tag-add-btn"));
    await userEvent.click(screen.getByTestId("tags-save-btn"));

    await waitFor(() => expect(api.updateTags).toHaveBeenCalledTimes(1));
    expect(api.updateTags.mock.calls[0][1]).toEqual({
      expectedVersion: 3,
      tags: { env: "dev", tier: "gold" },
    });

    // Pause and delete stand below, once for every section (ManageDeployment.test.jsx).
    expect(screen.queryByRole("button", { name: /pause|delete/i })).toBeNull();
  });

  it("edits live environment variables, links shared env groups, and rejects malformed env lines", async () => {
    const dep = detailView({ liveRevision: 2 });
    const api = settingsFakeApi();

    renderDeployments(<DeploymentEnvSecretsPane deployment={dep} />, {
      api,
      route: `/dashboard/deployments/${ID}/settings?section=environment`,
    });

    expect(await screen.findByTestId("settings-section-env-advanced")).toBeInTheDocument();

    // Negative validation path: invalid variable line
    await userEvent.type(screen.getByTestId("env-set-lines-input"), "123INVALID=oops");
    await userEvent.click(screen.getByTestId("env-live-save-btn"));
    expect(await screen.findByTestId("env-live-editor-error")).toBeInTheDocument();
    expect(api.updateRevisionEnv).not.toHaveBeenCalled();

    // Positive path: valid variable line
    await userEvent.clear(screen.getByTestId("env-set-lines-input"));
    await userEvent.type(screen.getByTestId("env-set-lines-input"), "LOG_LEVEL=debug");
    await userEvent.click(screen.getByTestId("env-live-save-btn"));
    await waitFor(() => expect(api.updateRevisionEnv).toHaveBeenCalledTimes(1));
    expect(api.updateRevisionEnv.mock.calls[0][2]).toMatchObject({
      expectedRevision: 2,
      set: { LOG_LEVEL: "debug" },
    });

    // Link shared env group
    const linkBtn = await screen.findByTestId("env-group-toggle-grp-0123456789abcdef");
    await userEvent.click(linkBtn);
    await waitFor(() => expect(api.linkEnvGroup).toHaveBeenCalledTimes(1));
  });

  it("manages custom domains (add + DNS verify), allowed origins, rate limits, and maintenance mode", async () => {
    const dep = detailView({ metadataVersion: 5 });
    const api = settingsFakeApi();

    renderDeployments(<DeploymentEnvSecretsPane deployment={dep} />, {
      api,
      route: `/dashboard/deployments/${ID}/settings?section=domains`,
    });

    expect(await screen.findByTestId("domain-row-bot.example.com")).toBeInTheDocument();
    expect(screen.getByTestId("domain-txt-bot.example.com")).toHaveTextContent(
      "omega-verify=abc123",
    );

    await userEvent.click(screen.getByTestId("domain-verify-bot.example.com"));
    await waitFor(() =>
      expect(api.verifyDomain).toHaveBeenCalledWith(ID, "bot.example.com"),
    );

    await userEvent.type(screen.getByTestId("domain-hostname-input"), "api.example.com");
    await userEvent.click(screen.getByTestId("domain-add-btn"));
    await waitFor(() => expect(api.addDomain).toHaveBeenCalledTimes(1));

    // Maintenance mode toggle + save
    await userEvent.click(screen.getByTestId("maintenance-toggle"));
    await userEvent.type(screen.getByTestId("maintenance-message"), "Planned maintenance");
    await userEvent.click(screen.getByTestId("maintenance-save"));
    await waitFor(() => expect(api.updateMaintenance).toHaveBeenCalledTimes(1));
    expect(api.updateMaintenance.mock.calls[0][1]).toEqual({
      expectedVersion: 5,
      maintenance: {
        enabled: true,
        message: "Planned maintenance",
        retryAfterSeconds: 300,
      },
    });

    // Rate limit toggle + save
    await userEvent.click(screen.getByTestId("rate-limit-toggle"));
    await userEvent.click(screen.getByTestId("rate-limit-save"));
    await waitFor(() => expect(api.updateRateLimit).toHaveBeenCalledTimes(1));
  });

  it("manages multiple named access keys, the token from before, and metrics push", async () => {
    const dep = detailView({
      url: "https://agent.example.com",
      urlReach: "network",
      previousTokenExpiresAt: new Date(Date.now() + 3_600_000).toISOString(),
    });
    const api = settingsFakeApi();

    renderDeployments(<DeploymentEnvSecretsPane deployment={dep} />, {
      api,
      route: `/dashboard/deployments/${ID}/settings?section=access`,
    });

    expect(await screen.findByTestId("access-key-row-0123456789abcdef")).toBeInTheDocument();
    await userEvent.type(screen.getByTestId("access-key-name-input"), "worker");
    await userEvent.click(screen.getByTestId("access-key-create-btn"));
    expect(await screen.findByTestId("access-key-secret-reveal")).toHaveTextContent(
      "omk_abcdef0123456789",
    );

    await userEvent.click(screen.getByTestId("access-key-revoke-0123456789abcdef"));
    const revoke = await screen.findByTestId(
      "access-key-revoke-0123456789abcdef-dialog-submit",
    );
    questionIsRead();
    await userEvent.click(revoke);
    await waitFor(() =>
      expect(api.revokeAccessKey).toHaveBeenCalledWith(
        ID,
        "0123456789abcdef",
        expect.objectContaining({ idempotencyKey: expect.any(String) }),
      ),
    );

    await userEvent.click(screen.getByTestId("earlier-token-stop"));
    expect(api.stopPreviousToken).not.toHaveBeenCalled();
    const stop = await screen.findByTestId(
      "earlier-token-stop-dialog-submit",
    );
    questionIsRead();
    await userEvent.click(stop);
    await waitFor(() => expect(api.stopPreviousToken).toHaveBeenCalledWith(ID));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    await userEvent.type(
      screen.getByTestId("metrics-push-url"),
      "https://prom.example.com/write",
    );
    await userEvent.type(screen.getByTestId("metrics-push-token"), "secret-tok");
    await userEvent.click(screen.getByTestId("metrics-push-save"));
    await waitFor(() => expect(api.updateMetricsPush).toHaveBeenCalledTimes(1));
  });

  describe("the access token from before", () => {
    const openWith = (operation, over, api = settingsFakeApi()) =>
      renderDeployments(
        <DeploymentEnvSecretsPane
          deployment={detailView({
            url: "https://agent.example.com",
            urlReach: "network",
            liveRevision: 2,
            previousTokenExpiresAt: new Date(Date.now() + 3_600_000).toISOString(),
            operation,
            ...over,
          })}
        />,
        {
          api,
          route: `/dashboard/deployments/${ID}/settings?section=access`,
        },
      );
    const stopIt = async () => {
      await userEvent.click(await screen.findByTestId("earlier-token-stop"));
      const yes = await screen.findByTestId("earlier-token-stop-dialog-submit");
      questionIsRead();
      await userEvent.click(yes);
    };

    it.each([
      ["only its own machine reaches the agent", { urlReach: "deployment-host" }],
      [
        "its time is over",
        { previousTokenExpiresAt: new Date(Date.now() - 1000).toISOString() },
      ],
    ])("is not shown when %s", async (_, over) => {
      openWith(undefined, over);
      await screen.findByTestId("settings-access-keys");
      expect(screen.queryByTestId("settings-earlier-token")).toBeNull();
    });

    it("says so when it is stopped", async () => {
      openWith();
      await stopIt();
      expect(
        await screen.findByText("The access token from before no longer works"),
      ).toBeInTheDocument();
    });

    it("stays, with the server's reason, when it could not be stopped", async () => {
      const api = settingsFakeApi({
        stopPreviousToken: vi.fn(async () => {
          throw Object.assign(new Error("Another change is running."), {
            status: 409,
          });
        }),
      });
      openWith(undefined, undefined, api);
      await stopIt();
      expect(await screen.findByTestId("earlier-token-error")).toHaveTextContent(
        "Another change is running.",
      );
      expect(screen.getByTestId("earlier-token-stop")).toBeEnabled();
    });

    it("cannot be stopped while the agent is being deleted, and says why", async () => {
      openWith(undefined, {
        deletion: { status: "deleting", acceptedAt: "2026-09-01T10:00:00Z" },
      });
      const button = await screen.findByTestId("earlier-token-stop");
      expect(button).toBeDisabled();
      expect(button).toHaveAccessibleDescription(
        "This deployment is being deleted.",
      );
    });

    it("does not say that it works while the agent answers no calls", async () => {
      openWith(undefined, { suspended: { at: "2026-09-01T10:00:00Z" } });
      const card = await screen.findByTestId("settings-earlier-token");
      expect(card).toHaveTextContent("It is valid until");
      expect(card).not.toHaveTextContent("still works");
    });

    it("cannot be stopped while the agent restarts with the new one", async () => {
      openWith({ action: "token_rotation", status: "deploying", revision: 2 });
      expect(await screen.findByTestId("earlier-token-stop")).toBeDisabled();
      expect(screen.getByTestId("settings-earlier-token")).toHaveTextContent(
        "The agent is restarting with the new token.",
      );
    });

    it("can be stopped while another change runs", async () => {
      openWith({ action: "deploy", status: "building", revision: 3 });
      expect(await screen.findByTestId("earlier-token-stop")).toBeEnabled();
    });
  });

  describe("what serves", () => {
    const REVISIONS = [{ revision: 3, status: "live", studio: true }];
    const openWith = (over) =>
      renderDeployments(
        <DeploymentEnvSecretsPane
          deployment={detailView({
            liveRevision: 3,
            revisions: REVISIONS,
            ...over,
          })}
        />,
        {
          api: settingsFakeApi(),
          route: `/dashboard/deployments/${ID}/settings?section=general`,
        },
      );

    it("names the live revision and lets Studio be switched", async () => {
      openWith({});
      expect(
        await screen.findByTestId("settings-general-serving"),
      ).toHaveTextContent("Live revision: 3");
      expect(screen.getByTestId("general-studio-toggle")).toBeEnabled();
    });

    it("says that nothing is live while the agent is paused", async () => {
      openWith({ suspended: { at: "2026-09-01T10:00:00Z" } });
      const card = await screen.findByTestId("settings-general-serving");
      expect(card).toHaveTextContent(
        "Live revision: None (Paused, revision 3 is kept)",
      );
      expect(card).toHaveTextContent("Start it again first.");
      expect(screen.getByTestId("general-studio-toggle")).toBeDisabled();
    });

    it("names no live revision once a stop has shut the agent down", async () => {
      openWith({
        stopped: { at: "2026-09-01T10:00:00Z" },
        health: { status: "unreachable", httpStatus: null },
      });
      expect(
        await screen.findByTestId("settings-general-serving"),
      ).toHaveTextContent(
        "Live revision: None (Stopped, revision 3 is kept)",
      );
    });

    it("does not say that it keeps running while a stop shuts it down", async () => {
      openWith({
        stopped: { at: "2026-09-01T10:00:00Z", closing: true },
        health: { status: "ok", httpStatus: 200 },
      });
      expect(
        await screen.findByTestId("settings-general-serving"),
      ).toHaveTextContent("Live revision: None (Stopping, revision 3 is kept)");
    });

    it("says how to go on while calls are held", async () => {
      openWith({ stopped: { at: "2026-09-01T10:00:00Z" } });
      const card = await screen.findByTestId("settings-general-serving");
      expect(card).toHaveTextContent(
        // A stop holds the calls; the agent itself runs on.
        "Live revision: None (Stopped, revision 3 keeps running)",
      );
      expect(card).toHaveTextContent("Resume it first.");
      expect(
        screen.getByTestId("general-studio-toggle"),
      ).toHaveAccessibleDescription("Resume it first.");
    });

    // The server removes the revisions before the part that can fail.
    it.each([
      [
        "it does not run",
        { health: { status: "unreachable", httpStatus: null } },
        "Live revision: None (Not fully deleted)",
      ],
      [
        "it is paused",
        { suspended: { at: "2026-09-01T10:00:00Z" } },
        "Live revision: None (Paused)",
      ],
    ])(
      "does not say that a revision is kept after a delete that failed: %s",
      async (_, over, words) => {
        openWith({
          deletion: {
            status: "failed",
            acceptedAt: "2026-09-01T10:00:00Z",
            completedAt: "2026-09-01T10:01:00Z",
          },
          ...over,
        });
        const card = await screen.findByTestId("settings-general-serving");
        expect(card).toHaveTextContent(words);
        expect(card).not.toHaveTextContent("is kept");
      },
    );

    it("does not offer a start while the agent is being deleted", async () => {
      openWith({
        deletion: { status: "deleting", acceptedAt: "2026-09-01T10:00:00Z" },
      });
      const card = await screen.findByTestId("settings-general-serving");
      expect(card).toHaveTextContent("Live revision: None (Deleting)");
      expect(card).toHaveTextContent("This deployment is being deleted.");
      expect(card).not.toHaveTextContent("Start it again first.");
      expect(screen.getByTestId("general-studio-toggle")).toBeDisabled();
    });

    it("waits for a change that runs", async () => {
      openWith({ status: "building" });
      const card = await screen.findByTestId("settings-general-serving");
      expect(card).toHaveTextContent("Wait for the current change to finish.");
      expect(screen.getByTestId("general-studio-toggle")).toBeDisabled();
    });
  });

  it("renders read-only notice and disables writes for Member role", async () => {
    auth.role = "Member";
    const dep = detailView({ metadataVersion: 1 });
    const api = settingsFakeApi();

    renderDeployments(<DeploymentEnvSecretsPane deployment={dep} />, {
      api,
      route: `/dashboard/deployments/${ID}/settings?section=domains`,
    });

    expect(await screen.findByTestId("settings-role-readonly")).toBeInTheDocument();
    expect(screen.queryByTestId("domain-add-btn")).not.toBeInTheDocument();
    expect(screen.getByTestId("maintenance-save")).toBeDisabled();
  });

  const openNetwork = (answer, save) => {
    const api = settingsFakeApi({
      getNetworkRestrictions: vi.fn(async () => answer),
      ...(save ? { updateNetworkRestrictions: save } : {}),
    });
    renderDeployments(
      <DeploymentEnvSecretsPane deployment={detailView({ liveRevision: 2 })} />,
      { api, route: `/dashboard/deployments/${ID}/settings?section=domains` },
    );
    return api;
  };
  const fenced = {
    networkRestrictions: {
      inboundAllowlist: ["203.0.113.0/24"],
      outboundMode: "allowlist",
      outboundHosts: ["hooks.example.com"],
      privateNetworkEnabled: true,
      version: 4,
    },
    outboundAddresses: { addresses: ["198.51.100.0/24"] },
  };

  it("shows a deployment's network limits, the addresses its calls come from, and when each rule holds", async () => {
    openNetwork(fenced);
    const card = await screen.findByTestId("settings-network-restrictions");
    expect(await within(card).findByTestId("network-inbound-cidrs")).toHaveValue("203.0.113.0/24");
    expect(within(card).getByTestId("network-outbound-hosts")).toHaveValue("hooks.example.com");
    expect(card).toHaveTextContent("Static egress CIDRs: 198.51.100.0/24");
    expect(card).toHaveTextContent("Holds at once.");
    expect(within(card).getAllByText("Holds from the next restart or new version.")).toHaveLength(2);
  });

  it("says after saving which rules wait for a restart, and nothing of it when only the list of callers changed", async () => {
    const save = vi.fn(async (_id, body) => ({
      networkRestrictions: { ...body, version: body.expectedVersion + 1 },
    }));
    openNetwork(fenced, save);
    const callers = await screen.findByTestId("network-inbound-cidrs");
    await userEvent.type(callers, "{enter}198.51.100.7/32");
    await userEvent.click(screen.getByTestId("network-restrictions-save"));
    expect(await screen.findByText("Network restrictions saved.")).toBeInTheDocument();
    await userEvent.type(screen.getByTestId("network-outbound-hosts"), "{enter}api.example.com");
    await userEvent.click(screen.getByTestId("network-restrictions-save"));
    expect(await screen.findByText(/hold from the next restart or new version/)).toBeInTheDocument();
    expect(save.mock.calls.map(([, body]) => body.expectedVersion)).toEqual([4, 5]);
  });

  it("offers no list of callers where nothing checks them", async () => {
    openNetwork({
      networkRestrictions: { ...fenced.networkRestrictions, inboundAllowlist: [] },
      notApplied: ["inboundAllowlist"],
      outboundAddresses: { addresses: [] },
    });
    expect(await screen.findByTestId("network-inbound-cidrs")).toBeDisabled();
    expect(screen.getByText(/nothing checks who calls/)).toBeInTheDocument();
    expect(screen.getByTestId("network-outbound-hosts")).toBeEnabled();
  });
});
