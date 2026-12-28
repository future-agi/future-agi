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
  realApi,
  renderDeployments,
} from "./helpers";
import { session, workspace } from "./session-mock";

const auth = vi.hoisted(() => ({ role: "Admin" }));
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

function opsFakeApi(overrides = {}) {
  const detail = detailView({ metadataVersion: 4, liveRevision: 2 });
  return fakeApi({
    listSizes: vi.fn(async () => [
      { id: "small", cpus: "0.5", memoryMiB: 512, available: true },
      { id: "medium", cpus: "1", memoryMiB: 2048, available: true },
    ]),
    changeSize: vi.fn(async () => detail),
    listVolumes: vi.fn(async () => [
      {
        id: "vol-0123456789abcdef",
        mountPath: "/data",
        sizeBytes: 10 * 1024 ** 3,
        usedBytes: 2 * 1024 ** 3,
        state: "ready",
        createdAt: "2026-12-20T00:00:00Z",
      },
    ]),
    attachVolume: vi.fn(async () => ({ id: "vol-abcdef0123456789" })),
    growVolume: vi.fn(async () => ({ id: "vol-0123456789abcdef" })),
    updateRunLimits: vi.fn(async () => ({ runLimits: { perReplica: 10, queueDepth: 50 } })),
    updateLogRetention: vi.fn(async () => ({ logRetentionDays: 30 })),
    getModelSpendLimit: vi.fn(async () => ({
      monthlyLimitMicros: 100_000_000,
      spentThisMonthMicros: 25_000_000,
      state: "ok",
    })),
    setModelSpendLimit: vi.fn(async (_id, { monthlyLimitMicros }) => ({
      monthlyLimitMicros,
      spentThisMonthMicros: 25_000_000,
      state: monthlyLimitMicros ? "ok" : "none",
    })),
    updatePreDeploy: vi.fn(async () => detail),
    clearBuildCache: vi.fn(async () => ({
      cleared: true,
      replayed: false,
      dependencyImages: 2,
      fetchCacheEntries: 5,
    })),
    updatePrivateRegistry: vi.fn(async () => detail),
    runCommand: vi.fn(async () => ({ raw: "v20.11.0\n", status: 200 })),
    listScalingEvents: vi.fn(async () => [
      {
        at: "2026-12-23T10:00:00Z",
        kind: "start",
        index: 1,
        outcome: "applied",
        reason: { trigger: "load_high", inFlightPerReplica: 8, target: 2, min: 1, max: 5, clamped: null },
      },
    ]),
    updateHealthCheck: vi.fn(async () => ({ healthCheck: { path: "/ready", intervalSeconds: 10, timeoutSeconds: 5 } })),
    updateAutoRollback: vi.fn(async () => detail),
    updateVerifiedImages: vi.fn(async () => detail),
    updateVulnerabilityPolicy: vi.fn(async () => detail),
    createVulnerabilityWaiver: vi.fn(async () => detail),
    deleteVulnerabilityWaiver: vi.fn(async () => detail),
    listAlerts: vi.fn(async () => [
      { id: "al-1", metric: "error_rate", threshold: 0.05, windowMinutes: 5, minCalls: 20, state: "ok" },
    ]),
    listAlertNotificationTargets: vi.fn(async () => [
      { id: "sub-1", name: "PagerDuty", channel: "webhook" },
    ]),
    createAlert: vi.fn(async () => ({ id: "al-2" })),
    deleteAlert: vi.fn(async () => ({ deleted: "al-1" })),
    listCronJobs: vi.fn(async () => [
      {
        id: "cron-1",
        schedule: "0 * * * *",
        method: "POST",
        path: "/tick",
        timeoutMs: 30000,
        enabled: true,
        lastStatus: "ok",
      },
    ]),
    createCronJob: vi.fn(async () => ({ id: "cron-2" })),
    updateCronJob: vi.fn(async () => ({ id: "cron-1", enabled: false })),
    deleteCronJob: vi.fn(async () => ({ deleted: "cron-1" })),
    runCronJob: vi.fn(async () => ({ accepted: true })),
    listCronRuns: vi.fn(async () => [
      {
        id: "run-1",
        jobId: "cron-1",
        trigger: "manual",
        status: "ok",
        startedAt: "2026-12-23T12:00:00Z",
        durationMs: 142,
        httpStatus: 200,
      },
    ]),
    listDeployHooks: vi.fn(async () => [
      { id: "abcdefghijklmnop", name: "release-hook", createdAt: "2026-12-20T00:00:00Z", lastTriggeredAt: null },
    ]),
    createDeployHook: vi.fn(async () => ({
      id: "qrstuvwxyz234567",
      name: "nightly",
      createdAt: "2026-12-23T00:00:00Z",
      url: "https://api.example.com/hooks/nightly",
      token: "hook-tok-123",
    })),
    rotateDeployHook: vi.fn(async () => ({
      id: "abcdefghijklmnop",
      name: "release-hook",
      url: "https://api.example.com/hooks/release",
      token: "hook-tok-rotated",
    })),
    revokeDeployHook: vi.fn(async () => ({})),
    updateRevisionEnv: vi.fn(async () => detail),
    listRunNotices: vi.fn(async () => ({
      notices: [{ at: "2026-12-23T11:00:00Z", event: "run.completed", outcome: "forwarded", status: 200 }],
      nextCursor: null,
    })),
    listNotifications: vi.fn(async () => ({
      rules: [
        { id: "notif-1", kind: "slack", events: ["failed"], slackChannelId: "C123" },
      ],
      targetKinds: [
        { kind: "webhook", state: "ready" },
        { kind: "slack", state: "ready", channels: [{ id: "C123", name: "deploys" }] },
        { kind: "email", state: "unavailable" },
      ],
    })),
    createNotification: vi.fn(async () => ({ id: "notif-2" })),
    deleteNotification: vi.fn(async () => ({ deleted: "notif-1" })),
    getActivityEvents: vi.fn(async () => ({
      events: [{ id: "ev-1", at: "2026-12-23T09:00:00Z", action: "deployment.updated", actorDisplayName: "Alice", revision: 2 }],
      verified: true,
    })),
    getUsage: vi.fn(async () => ({
      runs: { total: 42, succeeded: 40, failed: 2 },
      reported: { totalTokens: 12000 },
      modelSpend: { state: "ok", spentMicros: 3_500_000 },
    })),
    getMetrics: vi.fn(async () => ({ minutes: [{ at: 1, calls: 5 }] })),
    rebuildRevision: vi.fn(async () => detail),
    getRevisionSbom: vi.fn(async () => ({ bomFormat: "CycloneDX" })),
    ...overrides,
  });
}

beforeEach(() => {
  auth.role = "Admin";
  Object.assign(session, { state: "ready", code: null, message: null });
});

afterEach(() => {
  vi.clearAllMocks();
  vi.useRealTimers();
});

describe("Deployment settings ops sections (Resources, Health & Alerts, Automation & Hooks, Activity & Usage)", () => {
  it("configures resources: volumes, run limits, log retention, model spend limit, build cache, and exec", async () => {
    const dep = detailView({
      metadataVersion: 4,
      size: "small",
      exec: { available: true },
    });
    const api = opsFakeApi();

    renderDeployments(<DeploymentEnvSecretsPane deployment={dep} />, {
      api,
      route: `/dashboard/deployments/${ID}/settings?section=resources`,
    });

    expect(await screen.findByTestId("volume-row-vol-0123456789abcdef")).toBeInTheDocument();
    await userEvent.click(screen.getByTestId("run-limits-toggle"));
    await userEvent.click(screen.getByTestId("run-limits-save"));
    await waitFor(() => expect(api.updateRunLimits).toHaveBeenCalledTimes(1));

    await userEvent.click(screen.getByTestId("log-retention-save"));
    await waitFor(() => expect(api.updateLogRetention).toHaveBeenCalledTimes(1));

    const capInput = screen.getByTestId("model-spend-limit-input");
    await userEvent.clear(capInput);
    await userEvent.type(capInput, "250");
    await userEvent.click(screen.getByTestId("model-spend-limit-save"));
    await waitFor(() =>
      expect(api.setModelSpendLimit).toHaveBeenCalledWith(ID, {
        monthlyLimitMicros: 250_000_000,
      }),
    );

    await userEvent.click(screen.getByTestId("build-cache-clear-btn"));
    await waitFor(() => expect(api.clearBuildCache).toHaveBeenCalledTimes(1));

    await userEvent.type(screen.getByTestId("exec-cmd-input"), "node -v");
    await userEvent.click(screen.getByTestId("exec-run-btn"));
    expect(await screen.findByTestId("exec-output")).toHaveTextContent("v20.11.0");
  });

  const openResources = (more, overrides = {}) =>
    renderDeployments(
      <DeploymentEnvSecretsPane
        deployment={detailView({ liveRevision: 2, ...more })}
      />,
      {
        api: opsFakeApi(overrides),
        route: `/dashboard/deployments/${ID}/settings?section=resources`,
      },
    );

  it("says how many runs a replica takes until its next restart, and only while that is fewer than what was saved", async () => {
    const said = /takes 32 runs at once until the next restart or new version/;
    const { unmount } = openResources({
      runLimits: { perReplica: 60, queueDepth: 100 },
      callsPerCopy: 32,
    });
    expect(await screen.findByText(said)).toBeInTheDocument();
    unmount();
    // Enough already, and a server that does not say it.
    for (const callsPerCopy of [60, undefined]) {
      const { unmount: close } = openResources({
        runLimits: { perReplica: 60, queueDepth: 100 },
        callsPerCopy,
      });
      expect(await screen.findByTestId("run-limits-save")).toBeInTheDocument();
      expect(screen.queryByText(/runs at once until/)).not.toBeInTheDocument();
      close();
    }
  });

  it("says that the running app has no model access, also when raising the limit made room again", async () => {
    openResources(
      {},
      {
        getModelSpendLimit: vi.fn(async () => ({
          monthlyLimitMicros: 5_000_000,
          spentThisMonthMicros: 5_000_000,
          state: "reached",
          restartNeeded: true,
        })),
        setModelSpendLimit: vi.fn(async (_id, { monthlyLimitMicros }) => ({
          monthlyLimitMicros,
          spentThisMonthMicros: 5_000_000,
          state: "ok",
          restartNeeded: true,
        })),
      },
    );
    const card = await screen.findByTestId("settings-model-spend-limit");
    expect(await within(card).findByRole("status")).toHaveTextContent(
      /The running app has no model access.*restart the app to give it model access again/,
    );
    expect(card).toHaveTextContent(
      /no model access until next month \(UTC\) or until the limit is raised/,
    );

    const input = within(card).getByTestId("model-spend-limit-input");
    await userEvent.clear(input);
    await userEvent.type(input, "50");
    await userEvent.click(within(card).getByTestId("model-spend-limit-save"));
    expect(await within(card).findByText("Status: ok")).toBeInTheDocument();
    expect(card).not.toHaveTextContent(/limit is reached/);
    expect(
      within(card).getByTestId("model-spend-limit-restart"),
    ).toHaveTextContent(/restart the app/);
  });

  it("offers no model spend limit where the server gives apps no model access, and says what the app needs", async () => {
    openResources(
      {},
      {
        getModelSpendLimit: vi.fn(async () => ({
          monthlyLimitMicros: null,
          spentThisMonthMicros: null,
          state: "none",
          restartNeeded: false,
          modelAccess: false,
        })),
      },
    );
    const card = await screen.findByTestId("settings-model-spend-limit");
    expect(
      await within(card).findByTestId("model-spend-limit-no-access"),
    ).toHaveTextContent(
      /gives apps no model access.*needs a model key of its own.*OPENAI_API_KEY/,
    );
    expect(within(card).queryByRole("button")).not.toBeInTheDocument();
    expect(within(card).queryByRole("spinbutton")).not.toBeInTheDocument();
  });

  it("still removes a limit that is stored on such a server, after asking once", async () => {
    const setModelSpendLimit = vi.fn(async () => ({
      monthlyLimitMicros: null,
      spentThisMonthMicros: null,
      state: "none",
      restartNeeded: false,
      modelAccess: false,
    }));
    openResources(
      {},
      {
        getModelSpendLimit: vi.fn(async () => ({
          monthlyLimitMicros: 5_000_000,
          spentThisMonthMicros: null,
          state: "unavailable",
          restartNeeded: false,
          modelAccess: false,
        })),
        setModelSpendLimit,
      },
    );
    const card = await screen.findByTestId("settings-model-spend-limit");
    await within(card).findByText(/is\s+stored\. It limits nothing here/);
    expect(card).not.toHaveTextContent(/could not be read/);
    await userEvent.click(within(card).getByTestId("model-spend-limit-clear"));
    const question = await screen.findByRole("dialog");
    expect(question).toHaveTextContent(
      /It limits nothing while this server gives apps no model access/,
    );
    expect(setModelSpendLimit).not.toHaveBeenCalled();
    // A question takes no answer in its first moment: that can be the second half of a double click.
    questionIsRead();
    await userEvent.click(
      within(question).getByRole("button", { name: "Remove limit" }),
    );
    await waitFor(() =>
      expect(setModelSpendLimit).toHaveBeenCalledWith(ID, {
        monthlyLimitMicros: null,
      }),
    );
    await waitFor(() =>
      expect(card).not.toHaveTextContent(/It limits nothing here/),
    );
  });

  it.each([
    ["ok", 1_000_000, null],
    [
      "near",
      4_500_000,
      /has used 80% or more of its monthly model spend limit/,
    ],
    [
      "unavailable",
      null,
      /model spend could not be read.*a new start of the app gets no model access/,
    ],
  ])(
    "says what the state of the model spend limit means for the app: %s",
    async (state, spentThisMonthMicros, words) => {
      openResources(
        {},
        {
          getModelSpendLimit: vi.fn(async () => ({
            monthlyLimitMicros: 5_000_000,
            spentThisMonthMicros,
            state,
            restartNeeded: false,
          })),
        },
      );
      const card = await screen.findByTestId("settings-model-spend-limit");
      expect(
        await within(card).findByText(`Status: ${state}`),
      ).toBeInTheDocument();
      if (words) expect(card).toHaveTextContent(words);
      else
        expect(card).not.toHaveTextContent(/new start|80%|could not be read/);
      expect(
        within(card).queryByTestId("model-spend-limit-restart"),
      ).not.toBeInTheDocument();
    },
  );

  it("shows no form for a command when the server does not offer one", async () => {
    openResources({});
    const card = await screen.findByTestId("settings-build-exec");
    expect(within(card).getByText("Build & private registry")).toBeInTheDocument();
    expect(card).not.toHaveTextContent(/command to run|one-off|diagnostic/i);
    expect(screen.queryByTestId("exec-cmd-input")).not.toBeInTheDocument();
    // The rest of the card is there as before.
    expect(screen.getByTestId("build-cache-clear-btn")).toBeInTheDocument();
  });

  it("says that a command needs a sign-in to the server itself, and does not send an owner to an owner", async () => {
    openResources(
      { exec: { available: true } },
      {
        runCommand: vi.fn(async () => {
          throw Object.assign(new Error("Ask a workspace owner or admin."), {
            status: 403,
            code: "reauth_required",
          });
        }),
      },
    );
    await userEvent.type(await screen.findByTestId("exec-cmd-input"), "ls");
    await userEvent.click(screen.getByTestId("exec-run-btn"));
    expect(
      await screen.findByText(/only for somebody who signed in to it directly/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Ask a workspace owner/)).not.toBeInTheDocument();
  });

  const openHealth = (healthCheck, overrides = {}) => {
    const api = opsFakeApi(overrides);
    renderDeployments(
      <DeploymentEnvSecretsPane
        deployment={detailView({ liveRevision: 2, healthCheck })}
      />,
      { api, route: `/dashboard/deployments/${ID}/settings?section=health` },
    );
    return api;
  };
  const values = async () =>
    [
      await screen.findByTestId("health-check-path"),
      screen.getByTestId("health-check-interval"),
      screen.getByTestId("health-check-timeout"),
    ].map((field) => field.value);

  it("fills in the health check that holds without a setting, and saving it changes nothing", async () => {
    const api = openHealth(null);
    // An older server does not say what it does; the usual values are shown.
    expect(await values()).toEqual(["/health", "1", "120"]);
    await userEvent.click(screen.getByTestId("health-check-save"));
    expect(
      await screen.findByText("These are the usual values; nothing was saved."),
    ).toBeInTheDocument();
    expect(api.updateHealthCheck).not.toHaveBeenCalled();
  });

  /** A server that says what it does without a setting, and with it its own limit. */
  const saying = (timeoutSeconds) => ({
    limits: vi.fn(async () => ({
      healthCheck: { path: "/health", intervalSeconds: 1, timeoutSeconds },
    })),
  });
  const type = async (field, value) => {
    const box = screen.getByTestId(`health-check-${field}`);
    await userEvent.clear(box);
    await userEvent.type(box, value);
  };
  const save = () => userEvent.click(screen.getByTestId("health-check-save"));

  it("takes the server's own word for it", async () => {
    const api = openHealth(null, saying(600));
    await waitFor(async () =>
      expect(await values()).toEqual(["/health", "1", "600"]),
    );
    await save();
    expect(
      await screen.findByText("Nothing to save: these values hold already."),
    ).toBeInTheDocument();
    expect(api.updateHealthCheck).not.toHaveBeenCalled();
  });

  it("keeps what somebody typed when the server's word arrives later", async () => {
    let arrive;
    const api = openHealth(null, {
      limits: vi.fn(
        () =>
          new Promise((resolve) => {
            arrive = () =>
              resolve({
                healthCheck: {
                  path: "/health",
                  intervalSeconds: 1,
                  timeoutSeconds: 600,
                },
              });
          }),
      ),
    });
    await values();
    await type("path", "/typed");
    await type("timeout", "90");
    arrive();
    await screen.findByLabelText("Longest wait for a start (60–600s)");
    expect(await values()).toEqual(["/typed", "1", "90"]);
    await save();
    await waitFor(() =>
      expect(api.updateHealthCheck).toHaveBeenCalledWith(
        ID,
        {
          healthCheck: {
            path: "/typed",
            intervalSeconds: 1,
            timeoutSeconds: 90,
          },
        },
        expect.anything(),
      ),
    );
  });

  it("takes no longer wait than the server keeps to, and takes back an earlier word when it refuses", async () => {
    const api = openHealth(null, saying(120));
    await screen.findByLabelText("Longest wait for a start (60–120s)");
    await save();
    expect(await screen.findByText(/^Nothing to save/)).toBeInTheDocument();
    await type("timeout", "600");
    await save();
    expect(await screen.findByTestId("health-check-error")).toHaveTextContent(
      "The longest wait for a start is 120 seconds on this server.",
    );
    expect(screen.queryByText(/^Nothing to save/)).toBeNull();
    expect(api.updateHealthCheck).not.toHaveBeenCalled();
  });

  it("says what a longer wait that is saved comes to, and lets the rest be changed beside it", async () => {
    const api = openHealth(
      { path: "/health", intervalSeconds: 5, timeoutSeconds: 600 },
      saying(120),
    );
    expect(await screen.findByTestId("health-check-long")).toHaveTextContent(
      "This server waits 120 seconds at most, also with the saved 600.",
    );
    await type("path", "/ready");
    await save();
    await waitFor(() => expect(api.updateHealthCheck).toHaveBeenCalled());
    expect(api.updateHealthCheck.mock.calls[0][1].healthCheck).toEqual({
      path: "/ready",
      intervalSeconds: 5,
      timeoutSeconds: 600,
    });
  });

  it.each([
    [
      "a server that gives every start a minute",
      saying(120),
      "The saved wait of 5 seconds is too short for a start. This server waits 60 seconds all the same. Raise it, or reset to the defaults.",
    ],
    [
      "an older one, which keeps to it",
      {},
      "The saved wait of 5 seconds is too short for a start. A new version, and an agent that wakes up, may fail with it. Raise it, or reset to the defaults.",
    ],
  ])("does not promise more than is true on %s", async (_name, server, said) => {
    openHealth(
      { path: "/health", intervalSeconds: 15, timeoutSeconds: 5 },
      server,
    );
    await waitFor(() =>
      expect(screen.getByTestId("health-check-short")).toHaveTextContent(said),
    );
  });

  it("does not save a wait in which no agent can start, and says what a saved one does", async () => {
    const api = openHealth({
      path: "/health",
      intervalSeconds: 15,
      timeoutSeconds: 5,
    });
    expect(await screen.findByTestId("health-check-short")).toHaveTextContent(
      "The saved wait of 5 seconds is too short for a start.",
    );
    await userEvent.click(screen.getByTestId("health-check-save"));
    expect(
      await screen.findByText(/never comes up/),
    ).toBeInTheDocument();
    expect(api.updateHealthCheck).not.toHaveBeenCalled();
    const wait = screen.getByTestId("health-check-timeout");
    await userEvent.clear(wait);
    await userEvent.type(wait, "90");
    await userEvent.click(screen.getByTestId("health-check-save"));
    await waitFor(() =>
      expect(api.updateHealthCheck).toHaveBeenCalledWith(
        ID,
        {
          healthCheck: {
            path: "/health",
            intervalSeconds: 15,
            timeoutSeconds: 90,
          },
        },
        expect.anything(),
      ),
    );
  });

  it("configures health checks, auto-rollback, verified images, vulnerability gate, and alerts", async () => {
    const dep = detailView({ metadataVersion: 4 });
    const api = opsFakeApi();

    renderDeployments(<DeploymentEnvSecretsPane deployment={dep} />, {
      api,
      route: `/dashboard/deployments/${ID}/settings?section=health`,
    });

    expect(await screen.findByTestId("alert-row-al-1")).toBeInTheDocument();

    // Negative health path validation
    const pathInput = screen.getByTestId("health-check-path");
    await userEvent.clear(pathInput);
    await userEvent.type(pathInput, "invalid-path");
    await userEvent.click(screen.getByTestId("health-check-save"));
    expect(await screen.findByTestId("health-check-error")).toBeInTheDocument();
    expect(api.updateHealthCheck).not.toHaveBeenCalled();

    // Valid health path
    await userEvent.clear(pathInput);
    await userEvent.type(pathInput, "/ready");
    await userEvent.click(screen.getByTestId("health-check-save"));
    await waitFor(() => expect(api.updateHealthCheck).toHaveBeenCalledTimes(1));

    // Auto-rollback
    await userEvent.click(screen.getByTestId("auto-rollback-toggle"));
    expect(screen.getByTestId("settings-auto-rollback")).toHaveTextContent(
      "Counts while no copy of the version answers. Without a public address the first copy alone counts.",
    );
    await userEvent.click(screen.getByTestId("auto-rollback-save"));
    await waitFor(() => expect(api.updateAutoRollback).toHaveBeenCalledTimes(1));

    // Verified images rejects non-PEM key
    await userEvent.type(screen.getByTestId("verified-images-pem"), "not-a-pem");
    await userEvent.click(screen.getByTestId("verified-images-save"));
    expect(await screen.findByTestId("supply-chain-error")).toBeInTheDocument();
    expect(api.updateVerifiedImages).not.toHaveBeenCalled();

    // Create and delete alert
    await userEvent.click(screen.getByTestId("alert-create-btn"));
    await waitFor(() => expect(api.createAlert).toHaveBeenCalledTimes(1));

    await userEvent.click(screen.getByTestId("alert-delete-al-1"));
    const deleteAlert = await screen.findByTestId("alert-delete-al-1-dialog-submit");
    questionIsRead();
    await userEvent.click(deleteAlert);
    await waitFor(() => expect(api.deleteAlert).toHaveBeenCalledWith(ID, "al-1"));
  });

  describe("whom an alert tells", () => {
    const RULE = { id: "al-1", kind: "event", events: ["deploy_failed"] };
    const show = async (over) => {
      const api = { ...opsFakeApi(), ...over };
      renderDeployments(
        <DeploymentEnvSecretsPane deployment={detailView({ liveRevision: 2 })} />,
        {
          api,
          route: `/dashboard/deployments/${ID}/settings?section=health`,
        },
      );
      return screen.findByTestId("settings-alerts");
    };
    const NOBODY = "No message, only shown in the app";
    const NONE_TO_CHOOSE =
      "you have no webhook subscription that is active and has a signing secret.";
    const TARGETS = [{ id: "sub-1", name: "PagerDuty", channel: "webhook" }];
    const field = (name) => screen.findByRole("combobox", { name });
    const choose = async (name, option) => {
      await userEvent.click(await field(name));
      await userEvent.click(await screen.findByRole("option", { name: option }));
    };

    it("says that an alert without a target sends no message", async () => {
      const card = await show({
        listAlerts: async () => [
          RULE,
          { ...RULE, id: "al-2", notificationSubscriptionId: "sub-1" },
          { ...RULE, id: "al-3", notificationSubscriptionId: "sub-9" },
        ],
        listAlertNotificationTargets: async () => TARGETS,
      });
      expect(await screen.findByTestId("alert-row-al-1")).toHaveTextContent(
        "Lifecycle: deploy_failedsends no message",
      );
      expect(screen.getByTestId("alert-row-al-2")).toHaveTextContent(
        "to PagerDuty",
      );
      // Somebody else's, or switched off: this list cannot tell.
      expect(screen.getByTestId("alert-row-al-3")).toHaveTextContent(
        "to a webhook subscription that is not in your list: a colleague's, or one that is switched off",
      );
      const target = await within(card).findByRole("combobox", {
        name: "Notification target",
      });
      expect(target).toHaveTextContent(NOBODY);
      await userEvent.click(target);
      expect(
        screen.getAllByRole("option").map((option) => option.textContent),
      ).toEqual([NOBODY, "PagerDuty (webhook)"]);
    });

    it.each([
      [
        "there is none",
        async () => [],
        `A new alert sends no message, it is only shown in the app: ${NONE_TO_CHOOSE}`,
      ],
      [
        "they could not be read",
        async () => {
          throw new Error("Try again.");
        },
        "Your webhook subscriptions could not be read, so a new alert would send no message. Reload the page to choose one.",
      ],
    ])("says why nobody can be chosen: %s", async (_, targets, words) => {
      await show({ listAlertNotificationTargets: targets });
      expect(await screen.findByTestId("alert-no-target")).toHaveTextContent(
        words,
      );
    });

    it("does not promise a mark in the app for an event, which leaves none", async () => {
      await show({ listAlertNotificationTargets: async () => [] });
      await choose("Rule type", "Lifecycle event");
      expect(screen.getByTestId("alert-no-target")).toHaveTextContent(
        `A new alert sends no message: ${NONE_TO_CHOOSE}`,
      );
    });

    it("offers an event no message in the app either", async () => {
      await show({ listAlertNotificationTargets: async () => TARGETS });
      await choose("Rule type", "Lifecycle event");
      expect((await field("Notification target")).textContent).toBe(
        "No message",
      );
    });

    it("says only what it knows of a target while its list is unread", async () => {
      await show({
        listAlerts: async () => [
          { ...RULE, notificationSubscriptionId: "sub-9" },
        ],
        listAlertNotificationTargets: async () => {
          throw new Error("Try again.");
        },
      });
      const row = await screen.findByTestId("alert-row-al-1");
      expect(row).toHaveTextContent("to a webhook subscription");
      expect(row).not.toHaveTextContent("your list");
    });

    it.each([
      [
        "keeps the choice and the field when a later reading fails",
        () => Promise.reject(new Error("Try again.")),
        "PagerDuty (webhook)",
        "sub-1",
      ],
      [
        "drops a choice that is no longer offered",
        async () => [{ id: "sub-2", name: "Ops", channel: "webhook" }],
        NOBODY,
        undefined,
      ],
      [
        "drops a choice when nobody is offered any more",
        async () => [],
        null,
        undefined,
      ],
    ])("%s", async (_, later, shown, sent) => {
      const createAlert = vi.fn(async () => ({ id: "al-2" }));
      const targets = vi.fn(later).mockResolvedValueOnce(TARGETS);
      await show({ createAlert, listAlertNotificationTargets: targets });
      await choose("Notification target", "PagerDuty (webhook)");
      const add = screen.getByTestId("alert-create-btn");
      await userEvent.click(add);
      await waitFor(() => expect(targets).toHaveBeenCalledTimes(2));
      await waitFor(() => expect(add).toBeEnabled());
      if (shown)
        expect(await field("Notification target")).toHaveTextContent(shown);
      else
        expect(screen.getByTestId("alert-no-target")).toHaveTextContent(
          "A new alert sends no message",
        );
      await userEvent.click(add);
      await waitFor(() => expect(createAlert).toHaveBeenCalledTimes(2));
      const [first, second] = createAlert.mock.calls.map(([, input]) => input);
      expect(first.notificationSubscriptionId).toBe("sub-1");
      expect(second.notificationSubscriptionId).toBe(sent);
    });

    it("does not say that there are no rules before it knows", async () => {
      let answer;
      const card = await show({
        listAlerts: () => new Promise((_, reject) => (answer = reject)),
      });
      expect(card).toHaveTextContent("Loading alert rules…");
      expect(card).not.toHaveTextContent("No alert rules configured.");
      answer(Object.assign(new Error("Try again."), { status: 500 }));
      expect(await screen.findByTestId("alerts-error")).toHaveTextContent(
        "Try again.",
      );
      expect(card).not.toHaveTextContent(/No alert rules|Loading alert/);
    });
  });

  it.each([
    [{ integrity: { verified: true } }, "Chain verified"],
    [{ integrity: { verified: false } }, "Chain unverified"],
  ])("says whether the activity verifies, from the answer as the server sends it: %j", async (sent, words) => {
    const { api } = realApi((route) =>
      route.endsWith("/events")
        ? [200, { events: [], ...sent }]
        : [404, { error: { code: "not_found", message: "Not found." } }],
    );
    renderDeployments(
      <DeploymentEnvSecretsPane deployment={detailView({ liveRevision: 2 })} />,
      { api, route: `/dashboard/deployments/${ID}/settings?section=activity` },
    );
    expect(await screen.findByText(words)).toBeInTheDocument();
  });

  it.each([
    [0, 0, 40, "Tokens: not reported"],
    [1500, 1, 3, "Tokens: 1,500 (not reported by 3 of 4 runs)"],
    [1500, 4, 0, "Tokens: 1,500"],
    // No run at all used none.
    [0, 0, 0, "Tokens: 0"],
  ])(
    "shows %i tokens of %i runs that reported theirs and %i that did not as %s",
    async (totalTokens, runsReporting, runsReportingNone, words) => {
      const total = runsReporting + runsReportingNone;
      const api = opsFakeApi({
        getUsage: vi.fn(async () => ({
          runs: { total, succeeded: total, failed: 0 },
          reported: { totalTokens, runsReporting, runsReportingNone },
        })),
      });
      renderDeployments(
        <DeploymentEnvSecretsPane
          deployment={detailView({ liveRevision: 2 })}
        />,
        {
          api,
          route: `/dashboard/deployments/${ID}/settings?section=activity`,
        },
      );
      expect(await screen.findByText(words)).toBeInTheDocument();
    },
  );

  it("manages cron jobs (create, run now, history), deploy hooks, run webhooks, and notifications", async () => {
    const dep = detailView({ liveRevision: 2 });
    const api = opsFakeApi();

    renderDeployments(<DeploymentEnvSecretsPane deployment={dep} />, {
      api,
      route: `/dashboard/deployments/${ID}/settings?section=automation`,
    });

    expect(await screen.findByTestId("cron-row-cron-1")).toBeInTheDocument();
    await userEvent.click(screen.getByTestId("cron-run-now-cron-1"));
    await waitFor(() => expect(api.runCronJob).toHaveBeenCalledWith(ID, "cron-1"));

    await userEvent.click(screen.getByTestId("cron-runs-btn-cron-1"));
    expect(
      await screen.findByText(/manual · ok \(HTTP 200\) · 142 ms/),
    ).toBeInTheDocument();

    await userEvent.click(screen.getByTestId("cron-create-btn"));
    await waitFor(() => expect(api.createCronJob).toHaveBeenCalledTimes(1));

    // Deploy hooks
    await userEvent.type(screen.getByTestId("deploy-hook-name-input"), "nightly");
    await userEvent.click(screen.getByTestId("deploy-hook-create-btn"));
    expect(await screen.findByTestId("deploy-hook-token-reveal")).toHaveTextContent(
      "hook-tok-123",
    );

    // Run webhooks validation: requires signing secret when origins are set
    await userEvent.type(
      screen.getByTestId("run-webhooks-origins-input"),
      "https://hooks.example.com",
    );
    await userEvent.click(screen.getByTestId("run-webhooks-save"));
    expect(await screen.findByTestId("run-webhooks-error")).toBeInTheDocument();
    expect(api.updateRevisionEnv).not.toHaveBeenCalled();

    await userEvent.type(
      screen.getByTestId("run-webhooks-secret-input"),
      "WEBHOOK_SECRET",
    );
    await userEvent.click(screen.getByTestId("run-webhooks-save"));
    await waitFor(() => expect(api.updateRevisionEnv).toHaveBeenCalledTimes(1));

    // Notifications
    expect(await screen.findByTestId("notification-row-notif-1")).toHaveTextContent(
      "Slack #deploys: failed",
    );
    await userEvent.click(
      screen.getByRole("combobox", { name: "Webhook subscription" }),
    );
    await userEvent.click(
      screen.getByRole("option", { name: "PagerDuty (webhook)" }),
    );
    await userEvent.click(screen.getByTestId("notification-create-btn"));
    await waitFor(() => expect(api.createNotification).toHaveBeenCalledTimes(1));
  });

  it("loads activity events, usage summary, and triggers revision rebuild", async () => {
    const dep = detailView({ liveRevision: 2 });
    const api = opsFakeApi();

    renderDeployments(<DeploymentEnvSecretsPane deployment={dep} />, {
      api,
      route: `/dashboard/deployments/${ID}/settings?section=activity`,
    });

    expect(await screen.findByText("deployment.updated")).toBeInTheDocument();
    expect(screen.getByText("Runs: 42")).toBeInTheDocument();
    expect(screen.getByText("Model spend: $3.50")).toBeInTheDocument();

    await userEvent.click(screen.getByTestId("revision-rebuild-btn"));
    await waitFor(() => expect(api.rebuildRevision).toHaveBeenCalledTimes(1));
  });
});
