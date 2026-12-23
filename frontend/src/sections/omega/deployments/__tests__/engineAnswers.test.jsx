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
import { fakeApi, renderDeployments } from "./helpers";
import { session, workspace } from "./session-mock";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const { live, updateFailed, firstDeployFailed, asleep } = answers;

async function openPage(detail, { tab, health = answers.health, ...api } = {}) {
  const view = renderDeployments(<DeploymentDetailPage />, {
    api: fakeApi({
      get: vi.fn(async () => detail),
      health: vi.fn(async () => health),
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
    const metrics = vi.fn();
    await openPage(firstDeployFailed, { tab: "revisions", metrics });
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
    expect(metrics).not.toHaveBeenCalled();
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
    expect(grid).toHaveTextContent("No restarts");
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
    expect(screen.queryByTestId("deployment-test-endpoint-panel")).toBeNull();
    unmount();
    await openPage({ ...live, test: { available: true, needsToken: false } });
    expect(screen.getByTestId("deployment-test-endpoint-btn")).toBeEnabled();
    expect(
      screen.getByTestId("deployment-test-endpoint-panel"),
    ).toBeInTheDocument();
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
    [{ min: 0, max: 2 }, ["cold"], "Asleep"],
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
    ["suspend", "failed", "Live, last change failed"],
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
    const row = ({ operation, ...detail }) => ({ ...detail });
    expect(listStatusOf(row(updateFailed)).label).toBe(
      "Live, last deploy failed",
    );
    const restarted = { ...row(live), status: "failed" };
    expect(listStatusOf(restarted).label).toBe("Live, last change failed");
  });

  it("says Paused for a paused deployment, whatever its last status", () => {
    const paused = { ...live, suspended: { at: live.updatedAt } };
    expect(deriveDeploymentStatus(paused).label).toBe("Paused");
    expect(listStatusOf(paused)).toEqual({ label: "Paused", role: "neutral" });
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
