import React from "react";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import DeploymentDetailPage from "../DeploymentDetailPage";
import DeploymentsListPage from "../DeploymentsListPage";
import {
  deriveDeploymentStatus,
  formatReplicaSummary,
  listStatusOf,
  normalizeReplicaCounts,
} from "../lib/deploymentStatus";
import { TRACING, tracingStateOf } from "../lib/observeState";
// Answers recorded from a real server: ids, hosts and digests replaced, and
// the blocks no page reads (build facts, vulnerability policy) left out.
import answers from "./fixtures/engineAnswers.json";
// The same for a stop, a start that failed, and cancelled deploys: answers of
// the server's own routes, with a stand-in for the containers.
import states from "./fixtures/engineStates.json";
import { fakeApi, renderDeployments } from "./helpers";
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

const { live, updateFailed, firstDeployFailed, asleep } = answers;
const { cancelledFirst, cancelledUpdate, startAgainFailed, asleepBuilding } =
  states;
// A stop adds this record and changes nothing else in the answer.
const stoppedAfterFailure = { ...updateFailed, stopped: states.stopped };
/** The list sends no operation, revisions or history. */
const listRow = ({ operation, revisions, history, ...detail }) => detail;
const healthOf = ({ health, liveRevision }) => ({ health, liveRevision });

async function openPage(detail, { tab, health = answers.health, ...api } = {}) {
  const view = renderDeployments(<DeploymentDetailPage />, {
    api: fakeApi({
      get: vi.fn(async () => detail),
      health: typeof health === "function" ? health : vi.fn(async () => health),
      ...api,
    }),
    route: `/dashboard/deployments/${detail.id}${tab ? `/${tab}` : ""}`,
  });
  await screen.findByTestId("deployment-live-status");
  return view;
}

const header = () => screen.getByTestId("deployment-live-status");

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("Deployment page read from a real server's answers", () => {
  it("calls a serving replica ready and the deployment healthy", async () => {
    await openPage(live);
    await waitFor(() => expect(header()).toHaveTextContent("Live · Healthy"));
    expect(screen.getByTestId("deployment-replicas")).toHaveTextContent(
      "1/1 ready",
    );
    expect(screen.getByTestId("live-revision")).toHaveTextContent("Revision 1");
  });

  it("shows no price, capacity or traffic figure the server never sent", async () => {
    await openPage(live);
    const panel = screen.getByTestId("panel-overview");
    expect(panel).not.toHaveTextContent(/\$\s?\d/);
    expect(panel).not.toHaveTextContent(/conc\/replica|Throughput|req\/min/);
    expect(panel).not.toHaveTextContent(/Tracing off|zero-retention/);
    expect(
      screen.getByTestId("deployment-overview-scaling-card"),
    ).toHaveTextContent("1 replica.");
  });

  it("keeps saying Live after a failed update, with the server's reason and that build's log", async () => {
    const logs = vi.fn(() => ({ close: vi.fn(), done: new Promise(() => {}) }));
    await openPage(updateFailed, { logs });
    expect(header()).toHaveTextContent("Live, last deploy failed");
    expect(header()).toHaveAttribute("data-status-role", "warning");
    const notice = screen.getByTestId("deployment-last-failure");
    expect(notice).toHaveTextContent(/The last deploy \(revision 2\) failed/);
    expect(notice).toHaveTextContent("Revision 1 keeps serving.");
    expect(notice).toHaveTextContent("2 of 2 entries failed to load");

    await userEvent.click(within(notice).getByTestId("failure-log-toggle"));
    expect(screen.getByTestId("failure-build-log")).toBeInTheDocument();
    expect(logs).toHaveBeenCalledWith(
      updateFailed.id,
      expect.objectContaining({ source: "build", revision: 2 }),
    );
  });

  it("never says Live or Serving when no revision is live", async () => {
    await openPage(firstDeployFailed, { tab: "revisions" });
    expect(header()).toHaveTextContent("Failed");
    expect(screen.getByTestId("live-revision")).toHaveTextContent(
      "No live revision",
    );
    const row = screen.getByTestId("revision-row");
    expect(within(row).getByTestId("revision-status")).toHaveTextContent(
      "Failed",
    );
    expect(screen.getByTestId("panel-revisions")).not.toHaveTextContent(
      /Live|Serving|100%/,
    );
  });

  it("asks for call figures only while a revision is live", async () => {
    const metrics = vi.fn(async () => answers.metrics);
    const { unmount } = await openPage(firstDeployFailed, { metrics });
    expect(screen.getByTestId("panel-overview")).toBeInTheDocument();
    expect(metrics).not.toHaveBeenCalled();
    unmount();
    await openPage(live, { metrics });
    await waitFor(() => expect(metrics).toHaveBeenCalledWith(live.id));
  });

  it("offers a rollback only to a revision that once served", async () => {
    await openPage(updateFailed, { tab: "revisions" });
    // Revision 2 never came up and revision 1 serves: nothing to go back to.
    expect(screen.getAllByTestId("revision-row")).toHaveLength(2);
    expect(screen.queryByTestId("rollback")).toBeNull();
    expect(screen.queryByTestId("deployment-rollback-btn")).toBeNull();
  });

  it("calls a deployment that scaled to zero asleep, not broken", async () => {
    await openPage(asleep, { health: answers.asleepHealth });
    expect(answers.asleepHealth.health.status).toBe("unreachable");
    await waitFor(() => expect(header()).toHaveTextContent("Asleep"));
    expect(header()).toHaveAttribute("data-status-role", "neutral");
    expect(screen.getByTestId("deployment-replicas")).toHaveTextContent(
      "Asleep",
    );
    expect(screen.queryByTestId("deployment-last-failure")).toBeNull();
  });

  it("shows the calls the server counted", async () => {
    await openPage(live, { metrics: vi.fn(async () => answers.metrics) });
    const grid = screen.getByTestId("deployment-metrics-grid");
    await waitFor(() => expect(grid).toHaveTextContent("Calls (last hour)31"));
    expect(grid).toHaveTextContent("313 ms / 612 ms");
    expect(grid).toHaveTextContent("11 (35.5%)");
    // The server counted no restart here, and leaves out a full one.
    expect(grid).not.toHaveTextContent(/restart/i);
  });

  const hour = {
    from: "2026-12-25T09:00:00.000Z",
    to: "2026-12-25T10:00:00.000Z",
  };
  const runs = { coveredFrom: hour.from, total: 56, succeeded: 22, failed: 34 };
  const openWithRuns = async (usage) => {
    const getUsage = vi.fn(async () => ({ ...hour, ...usage }));
    // Each run was answered, so no call failed.
    const requests = { ...answers.metrics.requests, calls: 56, errorRate: 0 };
    Object.assign(requests, { client4xx: 0, server5xx: 0, cut: 0 });
    await openPage(live, {
      metrics: vi.fn(async () => ({ ...answers.metrics, requests })),
      getUsage,
    });
    const grid = screen.getByTestId("deployment-metrics-grid");
    await waitFor(() => expect(grid).toHaveTextContent("Calls (last hour)56"));
    await waitFor(() => expect(getUsage).toHaveBeenCalled());
    return { grid, getUsage };
  };

  it("shows the runs that failed, whose calls were answered without an error code", async () => {
    const { grid, getUsage } = await openWithRuns({ runs });
    await waitFor(() =>
      expect(grid).toHaveTextContent(
        "Failed runs (last hour)34 (60.7%)Of 56 runs",
      ),
    );
    expect(grid).toHaveTextContent(
      "Failed calls (last hour)0 (0%)Error code or cut off",
    );
    const [id, { from, to }] = getUsage.mock.calls[0];
    expect(id).toBe(live.id);
    expect(Math.abs(Date.now() - 3_600_000 - Date.parse(from))).toBeLessThan(
      60_000,
    );
    // The server ends the hour, not the browser's clock.
    expect(to).toBeUndefined();
  });

  it.each([
    ["no run ended", { total: 0, failed: 0 }, "—No runs in the last hour"],
    ["one did", { total: 1, failed: 0 }, "0 (0%)Of 1 run"],
    [
      "the server kept the newest ones only",
      { total: 9999, failed: 3, coveredFrom: "2026-12-25T09:40:00.001Z" },
      "3 (0%)Of the newest 9,999 runs",
    ],
  ])("says so when %s", async (_name, counts, words) => {
    const { grid } = await openWithRuns({ runs: { ...runs, ...counts } });
    await waitFor(() =>
      expect(grid).toHaveTextContent(`Failed runs (last hour)${words}`),
    );
  });

  it("claims nothing about runs on a server that does not count them", async () => {
    const { grid } = await openWithRuns({ runs: null, reported: null });
    expect(grid).toHaveTextContent("Error code or cut off");
    expect(grid).not.toHaveTextContent(/runs/i);
  });

  it("shows the restarts the server counted", async () => {
    const restarts = { count: 2, lastAt: live.updatedAt, lastReason: "exit" };
    await openPage(live, {
      metrics: vi.fn(async () => ({ ...answers.metrics, restarts })),
    });
    expect(await screen.findByText("Restarted 2 times")).toBeInTheDocument();
  });

  it("says that calls are not counted instead of claiming there were none", async () => {
    await openPage(live, {
      metrics: vi.fn(async () => answers.metricsNotCounted),
    });
    expect(await screen.findByTestId("calls-not-counted")).toBeInTheDocument();
    expect(screen.getByTestId("deployment-metrics-grid")).not.toHaveTextContent(
      /Calls|Response time|Failed calls/,
    );
  });

  it("shows no call figures when the server has no metrics route", async () => {
    await openPage(live, {
      metrics: vi.fn(async () => {
        throw Object.assign(new Error("off"), { status: 404 });
      }),
    });
    expect(screen.getByTestId("deployment-metrics-grid")).not.toHaveTextContent(
      /Calls|No restarts/,
    );
    expect(screen.queryByTestId("calls-not-counted")).toBeNull();
  });

  it("offers Test only when the server says it can pass a call on", async () => {
    const { unmount } = await openPage(live);
    expect(screen.queryByTestId("deployment-test-endpoint-btn")).toBeNull();
    expect(screen.queryByTestId("deployment-invoke-submit")).toBeNull();
    expect(screen.getByTestId("no-test-reason")).toHaveTextContent(
      "This server cannot run a test from this page.",
    );
    unmount();
    await openPage({ ...live, test: { available: true, needsToken: false } });
    expect(screen.getByTestId("deployment-test-endpoint-btn")).toBeEnabled();
    expect(
      screen.getByTestId("deployment-test-endpoint-panel"),
    ).toBeInTheDocument();
  });

  it("says so for an agent that no page can test, and nothing for a held one", async () => {
    const test = { available: false, needsToken: false, followsRuns: true };
    const { unmount } = await openPage({ ...live, test });
    expect(screen.getByTestId("no-test-reason")).toHaveTextContent(
      "This agent cannot be tested from this page.",
    );
    unmount();
    await openPage({ ...live, test, suspended: { at: live.updatedAt } });
    expect(screen.queryByTestId("deployment-test-endpoint-panel")).toBeNull();
  });
});

describe("What the page says serves after a stop, a pause or a cancel", () => {
  const notice = () => screen.getByTestId("deployment-last-failure");
  const revisionWords = () =>
    screen
      .getAllByTestId("revision-status")
      .map((chip) => chip.textContent.trim());
  const outcomes = () =>
    screen.getAllByTestId("history-outcome").map((item) => item.textContent);

  it.each([
    ["stopped", "Stopped", { ...stoppedAfterFailure, urlReach: "network" }],
    ["paused", "Paused", startAgainFailed],
  ])(
    "says that nothing serves while the deployment is %s",
    async (word, label, detail) => {
      expect(detail.liveRevision).toBe(1);
      await openPage(detail, { health: healthOf(detail) });
      expect(header()).toHaveTextContent(label);
      expect(notice()).toHaveTextContent(
        `Nothing is serving: this deployment is ${word}.`,
      );
      expect(notice()).not.toHaveTextContent(/keeps serving|still the live/);
      expect(screen.getByTestId("live-revision")).toHaveTextContent(
        "No live revision",
      );
    },
  );

  it.each([
    ["Stopped", stoppedAfterFailure, ["Failed", "Stopped"]],
    ["Paused", startAgainFailed, ["Paused"]],
  ])("calls no revision live while it is %s", async (_, detail, words) => {
    await openPage(detail, { tab: "revisions" });
    expect(revisionWords()).toEqual(words);
  });

  it("marks the reason of a failed version as an old one, whatever serves now", async () => {
    const [failed, first] = updateFailed.revisions;
    expect(failed.message).toMatch(/Revision 1 is still live/);
    await openPage(
      {
        ...updateFailed,
        status: "live",
        revision: 3,
        liveRevision: 3,
        revisions: [{ ...first, revision: 3 }, failed, first],
      },
      { tab: "revisions" },
    );
    expect(screen.getByTestId("revisions-list")).toHaveTextContent(
      `Reason at that time: ${failed.message}`,
    );
  });

  it("does not call the only version superseded once nothing is live", async () => {
    await openPage(
      { ...live, status: "failed", liveRevision: null },
      { tab: "revisions" },
    );
    expect(revisionWords()).toEqual(["Not running"]);
  });

  it("nor the last one that served, when the server calls it superseded", async () => {
    // What the server writes when a restart fails and leaves nothing live.
    const [last] = live.revisions;
    const ended = { ...last, status: "superseded" };
    const before = {
      ...ended,
      revision: 1,
      liveAt: new Date(Date.parse(last.liveAt) - 60_000).toISOString(),
    };
    const neverLive = { ...ended, revision: 3, liveAt: null };
    await openPage(
      {
        ...live,
        status: "failed",
        liveRevision: null,
        revision: 2,
        revisions: [neverLive, { ...ended, revision: 2 }, before],
      },
      { tab: "revisions" },
    );
    expect(revisionWords()).toEqual([
      "Superseded",
      "Not running",
      "Superseded",
    ]);
  });

  it("says Stopping until nothing of a stopped deployment answers", async () => {
    const closing = {
      ...stoppedAfterFailure,
      stopped: { ...stoppedAfterFailure.stopped, closing: true },
    };
    const { unmount } = await openPage(closing);
    expect(header()).toHaveTextContent("Stopping");
    expect(notice()).toHaveTextContent("It may still answer for a moment.");
    expect(notice()).not.toHaveTextContent("Nothing is serving");
    unmount();
    expect(listStatusOf(listRow(closing))).toEqual({
      label: "Stopping",
      role: "info",
    });
    await openPage(closing, { tab: "revisions" });
    expect(revisionWords()).toEqual(["Failed", "Stopping"]);
  });

  it("does not say that nothing serves when a stop holds no call back", async () => {
    // Without a public address only programs on its machine reach the agent, and
    // a stop does not keep them out.
    await openPage({ ...stoppedAfterFailure, urlReach: "deployment-host" });
    expect(notice()).toHaveTextContent("This deployment is stopped.");
    expect(notice()).not.toHaveTextContent("Nothing is serving");
  });

  it("says so when a stop also shut the agent down", async () => {
    await openPage({
      ...stoppedAfterFailure,
      urlReach: "deployment-host",
      health: { status: "unreachable", httpStatus: null },
    });
    expect(notice()).toHaveTextContent(
      "Nothing is serving: this deployment is stopped.",
    );
  });

  it.each([
    ["suspend", "Pausing"],
    ["unsuspend", "Starting again"],
  ])(
    "names a running %s in the header and in Revisions",
    async (action, word) => {
      const changing = {
        ...startAgainFailed,
        status: "deploying",
        operation: { ...startAgainFailed.operation, action, status: "running" },
      };
      await openPage(changing, { tab: "revisions" });
      expect(header()).toHaveTextContent(word);
      expect(revisionWords()).toEqual([word]);
    },
  );

  it("names a start again that failed", async () => {
    await openPage(startAgainFailed);
    expect(notice()).toHaveTextContent(
      /The last start again \(revision 1\) failed/,
    );
    // The note above the tabs has the reason; once is enough.
    const reason = startAgainFailed.operation.message;
    expect(screen.getByTestId("hold-notice")).toHaveTextContent(reason);
    expect(notice()).not.toHaveTextContent(reason);
  });

  it("does not say that a pause went live", async () => {
    await openPage(startAgainFailed, { tab: "revisions" });
    expect(startAgainFailed.history[1]).toMatchObject({
      action: "suspend",
      outcome: "live",
    });
    // Newest first: the start that failed, the pause, the deploy.
    expect(outcomes()).toEqual(["failed", "done", "live"]);
    const [start, pause] = screen.getAllByTestId("history-entry");
    expect(start).toHaveTextContent("Start again: revision 1");
    // Not "(from 1)": the revision stayed the same.
    expect(pause).toHaveTextContent("Pause: revision 1 done");
  });

  it("calls a cancelled first deploy cancelled, never live or failed", async () => {
    const { unmount } = await openPage(cancelledFirst, { tab: "revisions" });
    expect(header()).toHaveTextContent("Cancelled");
    expect(revisionWords()).toEqual(["Cancelled"]);
    expect(outcomes()).toEqual(["cancelled"]);
    expect(screen.getByTestId("panel-revisions")).not.toHaveTextContent(
      /live|failed|unknown/i,
    );
    unmount();
    await openPage(cancelledFirst);
    expect(notice()).toHaveTextContent(
      /The last deploy \(revision 1\) was cancelled .*Nothing is serving\./,
    );
  });

  it("says that the older revision keeps serving after a cancelled update", async () => {
    const { unmount } = await openPage(cancelledUpdate, {
      health: healthOf(cancelledUpdate),
    });
    expect(header()).toHaveTextContent("Live, last deploy cancelled");
    expect(notice()).toHaveTextContent(
      /\(revision 2\) was cancelled .*Revision 1 keeps serving\./,
    );
    unmount();
    await openPage(cancelledUpdate, { tab: "revisions" });
    expect(revisionWords()).toEqual(["Cancelled", "Live"]);
    expect(outcomes()).toEqual(["cancelled", "live"]);
  });

  it("prints an outcome it does not know as the server sends it", async () => {
    const [first] = live.history;
    await openPage(
      { ...live, history: [{ ...first, outcome: "staged" }] },
      { tab: "revisions" },
    );
    expect(outcomes()).toEqual(["staged"]);
  });

  it("does not repeat an old live word of a revision that no longer serves", async () => {
    const [newer, older] = updateFailed.revisions;
    await openPage(
      {
        ...updateFailed,
        liveRevision: 2,
        revisions: [newer, { ...older, status: "live" }],
      },
      { tab: "revisions" },
    );
    expect(revisionWords()).toEqual(["Live", "Superseded"]);
  });

  it("does not say that a revision keeps serving when it does not answer", async () => {
    await openPage(updateFailed, {
      health: { health: { status: "unreachable" }, liveRevision: 1 },
    });
    await waitFor(() =>
      expect(header()).toHaveTextContent(
        "Live · Unreachable, last deploy failed",
      ),
    );
    expect(notice()).toHaveTextContent(
      "Revision 1 is still the live one, but it does not answer.",
    );
  });

  it("asks for the health again when a change ends", async () => {
    const restarting = {
      ...live,
      status: "deploying",
      operation: { ...live.operation, action: "restart", status: "deploying" },
    };
    const get = vi.fn(async () => restarting);
    const health = vi.fn(async () => ({ health: { status: "unreachable" } }));
    const { queryClient } = await openPage(restarting, { get, health });
    await waitFor(() => expect(health).toHaveBeenCalledTimes(1));

    get.mockImplementation(async () => live);
    health.mockImplementation(async () => answers.health);
    await queryClient.refetchQueries({
      predicate: ({ queryKey }) => queryKey.at(-1) === live.id,
    });
    await waitFor(() => expect(header()).toHaveTextContent("Live · Healthy"));
    expect(health).toHaveBeenCalledTimes(2);
  });

  it("asks for the health again when a replica wakes", async () => {
    const [slot] = updateFailed.replicas;
    const sleeping = {
      ...updateFailed,
      health: undefined,
      scale: { min: 0, max: 1 },
      replicas: [{ ...slot, state: "stopped" }],
    };
    const get = vi.fn(async () => sleeping);
    const health = vi.fn(async () => ({ health: { status: "unreachable" } }));
    const { queryClient } = await openPage(sleeping, { get, health });
    await waitFor(() => expect(health).toHaveBeenCalledTimes(1));

    get.mockImplementation(async () => ({ ...sleeping, replicas: [slot] }));
    health.mockImplementation(async () => answers.health);
    await queryClient.refetchQueries({
      predicate: ({ queryKey }) => queryKey.at(-1) === updateFailed.id,
    });
    await waitFor(() =>
      expect(notice()).toHaveTextContent("Revision 1 keeps serving."),
    );
  });

  it("says that the live version does not answer also while a new one builds", async () => {
    const building = {
      ...live,
      health: undefined,
      status: "building",
      operation: { ...live.operation, action: "deploy", status: "building" },
    };
    await openPage(building, { health: { health: { status: "unreachable" } } });
    await waitFor(() =>
      expect(header()).toHaveTextContent(
        "Live · Unreachable · Update building",
      ),
    );
  });

  it("says that a new version builds while the deployment is asleep", async () => {
    await openPage(asleepBuilding, { health: healthOf(asleepBuilding) });
    expect(header()).toHaveTextContent("Asleep · Update building");
    expect(listStatusOf(listRow(asleepBuilding)).label).toBe(
      "Asleep · Update building",
    );
  });

  // [health answer, replica states, what the notice says, its colour]
  const answering = ["Revision 1 keeps serving.", "Warning"];
  const silent = [
    "Revision 1 is still the live one, but it does not answer.",
    "Error",
  ];
  it.each([
    ["ok", ["serving"], ...answering],
    ["unavailable", ["serving"], "but it is not healthy.", "Error"],
    ["unreachable", ["serving"], ...silent],
    ["ok", ["failed"], ...silent],
    [
      "ok",
      ["stopped"],
      "Revision 1 is still the live one. It is asleep.",
      "Warning",
    ],
    [undefined, ["serving"], "Revision 1 is still the live one.", "Warning"],
  ])(
    "after a failed update, with health %s and replicas %o",
    async (status, replicas, words, colour) => {
      await openPage(
        {
          ...updateFailed,
          health: undefined,
          scale: { min: 0, max: 1 },
          replicas: replicas.map((state, index) => ({ index, state })),
        },
        { health: { health: status ? { status } : null, liveRevision: 1 } },
      );
      await waitFor(() => expect(notice()).toHaveTextContent(words));
      expect(notice().className).toContain(`MuiAlert-standard${colour}`);
      // "keeps serving" is a promise: only when a check says so.
      expect(/keeps serving/.test(notice().textContent)).toBe(
        words === answering[0],
      );
      // The server's reason can end with "Revision 1 is still live".
      expect(/Reason at that time/.test(notice().textContent)).toBe(
        colour === "Error",
      );
    },
  );

  it("does not call a cancelled update an error, and gives its reason", async () => {
    const { unmount } = await openPage(cancelledUpdate);
    expect(notice().className).toContain("MuiAlert-standardInfo");
    unmount();
    await openPage(cancelledUpdate, { tab: "revisions" });
    expect(screen.getAllByTestId("revision-row")[0]).toHaveTextContent(
      "Revision 2 was cancelled; nothing it started is running.",
    );
  });

  it("asks for no health while the deployment is stopped", async () => {
    const health = vi.fn(async () => answers.health);
    await openPage(stoppedAfterFailure, { health });
    expect(health).not.toHaveBeenCalled();
  });

  it("goes by the later check when the deployment's answer has a newer one", async () => {
    const { health } = answers.health;
    const later = new Date(Date.parse(health.checkedAt) + 5000).toISOString();
    await openPage({
      ...updateFailed,
      health: { status: "unreachable", checkedAt: later },
    });
    await waitFor(() => expect(notice()).toHaveTextContent(silent[0]));
    expect(
      deriveDeploymentStatus(
        {
          ...updateFailed,
          health: { status: "unreachable", checkedAt: "2026-12-23T13:00:00Z" },
        },
        answers.health,
      ).health.state,
    ).toBe("healthy");
  });

  it.each([
    ["stopped", { stopped: states.stopped }],
    ["paused", { suspended: startAgainFailed.suspended }],
  ])("offers no change the server refuses while %s", async (_, hold) => {
    // Revision 2 serves and revision 1 did: it can be rolled back to.
    const [newer, older] = updateFailed.revisions;
    const two = {
      ...updateFailed,
      status: "live",
      liveRevision: 2,
      revisions: [
        { ...newer, status: "live", liveAt: older.liveAt },
        { ...older, status: "superseded" },
      ],
    };
    const { unmount } = await openPage(two, { tab: "revisions" });
    expect(screen.getAllByTestId("rollback")).toHaveLength(1);
    expect(screen.getByRole("button", { name: "Redeploy" })).toBeEnabled();
    unmount();
    await openPage({ ...two, ...hold }, { tab: "revisions" });
    expect(screen.queryByTestId("rollback")).toBeNull();
    expect(screen.getByRole("button", { name: "Redeploy" })).toBeDisabled();
  });

  it("opens the revisions of an answer that leaves fields out", async () => {
    const [first] = live.revisions;
    const { unmount } = await openPage(
      {
        ...live,
        revisions: [{ ...first, bundle: undefined, secretRefs: undefined }],
      },
      { tab: "revisions" },
    );
    expect(screen.getByTestId("revision-row")).toHaveTextContent(
      /Deployed [^·]*1 variable · no secrets/,
    );
    unmount();
    await openPage({ ...live, revisions: undefined }, { tab: "revisions" });
    expect(screen.getByTestId("revisions-list")).toBeEmptyDOMElement();
  });
});

describe("What the page says of a deployment's traces", () => {
  const card = () => screen.getByTestId("observe-card");
  // The server's answer once tracing is linked, and after it was turned off
  // with revision 2.
  const linked = {
    projectName: "deploy/price-helper",
    enabled: true,
    captureContent: true,
    appliesFromRevision: 1,
    relay: "on",
    projectId: "p-1",
    link: "linked",
    linkError: null,
    alertsDeferred: null,
  };
  const offFrom2 = {
    ...linked,
    enabled: false,
    captureContent: false,
    appliesFromRevision: 2,
  };
  const rolledBack = {
    ...live,
    revision: 1,
    liveRevision: 1,
    operation: { ...live.operation, seq: 3, action: "rollback" },
  };

  it("says that every run is traced, or that none is", async () => {
    const { unmount } = await openPage({ ...live, observe: linked });
    expect(card()).toHaveTextContent(
      "Every run of this deployment lands in its own Observe project, deploy/price-helper.",
    );
    unmount();
    await openPage({ ...live, liveRevision: 2, observe: offFrom2 });
    expect(card()).toHaveTextContent(
      "Tracing is off for this deployment, so its runs send no traces. Those sent before are in its own Observe project, deploy/price-helper.",
    );
    expect(screen.getByTestId("open-in-observe")).toBeInTheDocument();
  });

  // The new version was to run without tracing. The one that serves was
  // started with it and still sends its traces.
  it.each([
    ["a new version without it failed", updateFailed],
    ["a rollback to the version before", rolledBack],
    ["it was turned off and nothing deployed since", live],
    ["a new version without it failed, then a stop", stoppedAfterFailure],
  ])("does not say that tracing is off after %s", async (_, detail) => {
    expect(detail.liveRevision).toBe(1);
    await openPage({ ...detail, observe: offFrom2 });
    expect(card()).toHaveTextContent(
      "Saved: tracing is off from revision 2. Revision 1 keeps the setting it started with.",
    );
    expect(card()).not.toHaveTextContent(/Tracing is off|send no traces/);
    expect(screen.getByTestId("open-in-observe")).toBeInTheDocument();
  });

  it("does not say that every run is traced before the version that starts it", async () => {
    await openPage({
      ...live,
      observe: { ...linked, appliesFromRevision: 2 },
    });
    expect(card()).toHaveTextContent(
      "Tracing is on for revision 2 and later. Revision 1 runs with the setting it started with.",
    );
    // Every deploy sends the setting again: that is no change to speak of.
    expect(card()).not.toHaveTextContent(
      /Every run|Saved|Deploy a new version/,
    );
  });

  it.each([
    ["nothing else goes on", {}, true],
    ["the next version is being built", { status: "building" }, false],
    ["it is stopped", { stopped: stoppedAfterFailure.stopped }, false],
    ["it is paused", { suspended: { at: live.updatedAt } }, false],
  ])(
    "advises a new version only when the server takes one: %s",
    async (_, state, advised) => {
      await openPage({ ...live, ...state, observe: offFrom2 });
      expect(/Deploy a new version/.test(card().textContent)).toBe(advised);
    },
  );

  it("speaks of the default alerts only while tracing is on", async () => {
    const observe = { ...linked, alertsDeferred: true };
    const { unmount } = await openPage({ ...live, observe });
    expect(card()).toHaveTextContent("Its two default alerts start");
    unmount();
    await openPage({
      ...live,
      liveRevision: 2,
      observe: { ...offFrom2, alertsDeferred: true },
    });
    expect(card()).not.toHaveTextContent("alerts");
  });

  it("says what is waiting also when nothing reaches Observe", async () => {
    await openPage({
      ...updateFailed,
      observe: { ...offFrom2, projectId: null, link: "off" },
    });
    expect(card()).toHaveTextContent(
      /does not send deployment traces to Observe.*Saved: tracing is off from revision 2\./,
    );
  });
});

describe("Copying the deployment's address", () => {
  const stubClipboard = (writeText) =>
    vi.stubGlobal("navigator", {
      ...window.navigator,
      clipboard: writeText ? { writeText } : undefined,
    });

  it("says Copied only after the address was copied", async () => {
    const user = userEvent.setup();
    await openPage(live);
    const writeText = vi.fn(async () => {});
    stubClipboard(writeText);
    await user.click(screen.getByTestId("deployment-copy-url"));
    expect(writeText).toHaveBeenCalledWith(live.url);
    await waitFor(() =>
      expect(screen.getByTestId("deployment-copy-url")).toHaveTextContent(
        "Copied",
      ),
    );
    expect(screen.getByTestId("deployment-copy-error")).toBeEmptyDOMElement();
  });

  it.each([
    ["the browser refuses", () => Promise.reject(new Error("denied"))],
    ["the browser has no clipboard", null],
  ])("says so when %s", async (_, writeText) => {
    const user = userEvent.setup();
    await openPage(live);
    stubClipboard(writeText);
    await user.click(screen.getByTestId("deployment-copy-url"));
    await waitFor(() =>
      expect(screen.getByTestId("deployment-copy-error")).toHaveTextContent(
        "Couldn't copy",
      ),
    );
    expect(screen.getByTestId("deployment-copy-url")).toHaveTextContent(
      /^Copy$/,
    );
  });
});

describe("Deployments list read from a real server's answers", () => {
  const rows = () => screen.queryAllByTestId("deployment-row");
  const filterBy = async (name) => {
    await userEvent.click(
      screen.getByRole("combobox", { name: "Filter by status" }),
    );
    await userEvent.click(screen.getByRole("option", { name }));
  };

  it("lists a failed update of a working deployment as live and as failed", async () => {
    renderDeployments(<DeploymentsListPage />, {
      api: fakeApi({
        list: vi.fn(async () => [
          live,
          updateFailed,
          firstDeployFailed,
          asleep,
        ]),
      }),
    });
    await screen.findAllByTestId("deployment-row");
    const chips = screen
      .getAllByTestId("deployment-status")
      .map((chip) => chip.textContent);
    expect(chips).toEqual([
      "Running on this host",
      "Live, last deploy failed",
      "Failed",
      "Asleep",
    ]);
    const strip = screen.getByTestId("deploy-instrument-strip");
    expect(strip).toHaveTextContent("3 live · 0 rolling · 0 stopped");
    expect(strip).toHaveTextContent("Last change failed2");
    expect(strip).not.toHaveTextContent(/Canar|Request rate|req\/min/);

    await filterBy("Live");
    expect(rows()).toHaveLength(3);
    await filterBy("Failed");
    expect(rows().map((row) => row.dataset.deploymentId)).toEqual([
      updateFailed.id,
      firstDeployFailed.id,
    ]);
  });

  it("does not count a cancelled deploy as failed, or a stopped one as live", async () => {
    renderDeployments(<DeploymentsListPage />, {
      api: fakeApi({
        list: vi.fn(async () =>
          [cancelledUpdate, cancelledFirst, stoppedAfterFailure].map(listRow),
        ),
      }),
    });
    await screen.findAllByTestId("deployment-row");
    const chips = screen
      .getAllByTestId("deployment-status")
      .map((chip) => chip.textContent);
    expect(chips).toEqual([
      "Live, last deploy cancelled",
      "Cancelled",
      "Stopped",
    ]);
    // Only the stopped one failed; only the first one serves.
    const strip = screen.getByTestId("deploy-instrument-strip");
    expect(strip).toHaveTextContent("1 live · 0 rolling · 1 stopped");
    expect(strip).toHaveTextContent("Last change failed1");
    expect(rows()[2]).not.toHaveTextContent("Revision 1");

    await filterBy("Cancelled");
    expect(rows().map((item) => item.dataset.deploymentId)).toEqual([
      cancelledUpdate.id,
      cancelledFirst.id,
    ]);
    // The filter lists what the strip counts, also when it was stopped later.
    await filterBy("Failed");
    expect(rows().map((item) => item.dataset.deploymentId)).toEqual([
      stoppedAfterFailure.id,
    ]);
    await filterBy("Stopped");
    expect(rows()).toHaveLength(1);
  });

  it("counts and lists a paused deployment", async () => {
    renderDeployments(<DeploymentsListPage />, {
      api: fakeApi({
        list: vi.fn(async () => [live, startAgainFailed].map(listRow)),
      }),
    });
    await screen.findAllByTestId("deployment-row");
    expect(screen.getByTestId("deploy-instrument-strip")).toHaveTextContent(
      "1 live · 0 rolling · 0 stopped · 1 paused",
    );
    await filterBy("Paused");
    expect(rows().map((item) => item.dataset.deploymentId)).toEqual([
      startAgainFailed.id,
    ]);
  });
});

describe("Status words", () => {
  const replica = (state, index = 0) => ({ index, state, revision: 1 });
  const withReplicas = (scale, ...states) => ({
    ...live,
    scale: { ...scale, generation: 1 },
    replicas: states.map(replica),
  });
  const summary = (deployment) =>
    formatReplicaSummary(normalizeReplicaCounts(deployment));

  it.each([
    [{ min: 0, max: 2 }, ["serving", "stopped"], "1/1 ready"],
    // Idle, but its container still runs and answers.
    [{ min: 0, max: 2 }, ["cold"], "1/1 ready"],
    [{ min: 0, max: 2 }, ["draining", "stopped"], "Asleep"],
    [{ min: 0, max: 2 }, ["starting"], "0/1 ready"],
    [{ min: 1, max: 1 }, ["failed"], "0/1 ready"],
    [{ min: 2, max: 3 }, ["serving", "stopped"], "1/2 ready"],
    [{ min: 1, max: 3 }, ["serving", "cold", "draining"], "2/2 ready"],
  ])("reads %o with %o as %s", (scale, states, expected) => {
    expect(summary(withReplicas(scale, ...states))).toBe(expected);
  });

  it("does not guess replicas an older server does not report", () => {
    const { scale, replicas, ...older } = live;
    expect([scale, replicas]).not.toContain(undefined);
    expect(summary(older)).toBe("Replicas unknown");
    expect(deriveDeploymentStatus(older, answers.health).label).toBe(
      "Live · Healthy",
    );
  });

  it.each([
    ["deploy", "building", "Live · Update building"],
    ["restart", "deploying", "Live · Restarting"],
    ["rollback", "deploying", "Live · Rolling back"],
    ["restart", "failed", "Live, last restart failed"],
    ["suspend", "failed", "Live, last pause failed"],
  ])("%s while %s reads as %s", (action, status, label) => {
    const deployment = {
      ...live,
      status,
      operation: { ...live.operation, action, status },
    };
    expect(deriveDeploymentStatus(deployment, answers.health).label).toBe(
      label,
    );
  });

  it("names a failed deploy in a list row, which carries no operation", () => {
    expect(listStatusOf(listRow(updateFailed)).label).toBe(
      "Live, last deploy failed",
    );
    const restarted = { ...listRow(live), status: "failed" };
    expect(listStatusOf(restarted).label).toBe("Live, last change failed");
  });

  it.each([
    [{}, ["starting"], "Waking"],
    [{}, ["failed", "stopped"], "Did not wake"],
    [{}, ["failed", "starting"], "Waking"],
    // What failed then is the change, not a wake.
    [{ status: "failed" }, ["failed"], "Live · 0/1 ready, last deploy failed"],
    // A change that runs starts containers too.
    [
      { status: "building" },
      ["starting"],
      "Live · 0/1 ready · Update building",
    ],
  ])(
    "reads an agent that sleeps when idle, %o with %o, as %s",
    (state, states, label) => {
      const deployment = {
        ...withReplicas({ min: 0, max: 2 }, ...states),
        ...state,
      };
      expect(deriveDeploymentStatus(deployment).label).toBe(label);
    },
  );

  it.each([
    ["after it ended", "02:30:00", "Did not wake, last deploy failed"],
    ["while it ran", "01:59:00", "Live · 0/1 ready, last deploy failed"],
  ])(
    "tells a wake that failed from a change that failed: a replica down %s",
    (_, time, label) => {
      const asleep = withReplicas({ min: 0, max: 2 }, "failed");
      const deployment = {
        ...asleep,
        status: "failed",
        replicas: asleep.replicas.map((replica) => ({
          ...replica,
          since: `2026-12-24T${time}.000Z`,
        })),
        operation: {
          ...live.operation,
          status: "failed",
          endedAt: "2026-12-24T02:00:00.000Z",
        },
      };
      expect(deriveDeploymentStatus(deployment).label).toBe(label);
      expect(listStatusOf(deployment).label).toBe(label);
    },
  );

  it("does not hide a failed update behind an unhealthy or missing replica", () => {
    const failed = { ...live, status: "failed" };
    const unhealthy = { health: { status: "unavailable" } };
    expect(deriveDeploymentStatus(failed, unhealthy).label).toBe(
      "Live · Unhealthy, last deploy failed",
    );
    const down = {
      ...withReplicas({ min: 1, max: 1 }, "failed"),
      status: "failed",
    };
    expect(deriveDeploymentStatus(down).label).toBe(
      "Live · 0/1 ready, last deploy failed",
    );
  });

  it("says in the list that no replica is ready", () => {
    const down = withReplicas({ min: 1, max: 1 }, "failed");
    expect(listStatusOf(listRow(down)).label).toBe("Live · 0/1 ready");
    expect(listStatusOf(listRow(live))).toBeNull();
  });

  it("says Paused for a paused deployment, whatever its last status", () => {
    const paused = { ...live, suspended: { at: live.updatedAt } };
    expect(deriveDeploymentStatus(paused).label).toBe("Paused");
    // The chip of the list says it from the same mark.
    expect(listStatusOf(paused)).toBeNull();
  });

  it("never reads a live status with no live revision as Live", () => {
    const lost = { ...live, liveRevision: null };
    expect(deriveDeploymentStatus(lost).label).toBe("Nothing is live");
    expect(listStatusOf(lost).label).toBe("Nothing is live");
  });

  it.each([
    [{ enabled: true, link: "off" }, TRACING.NOT_LINKED],
    [{ enabled: true, link: "pending" }, TRACING.LINKING],
    [{ enabled: true, link: "failing" }, TRACING.FAILING],
    [{ enabled: true, link: "linked", projectId: "p" }, TRACING.ON],
    [{ enabled: false, link: "linked", projectId: "p" }, TRACING.OFF],
    [{ link: "linked", projectId: "p" }, TRACING.ON],
    [null, TRACING.UNKNOWN],
  ])("reads observe %o as %s", (observe, state) => {
    expect(tracingStateOf({ observe }).state).toBe(state);
  });
});
