import React from "react";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import DeploymentDetailPage from "../DeploymentDetailPage";
import DeploymentsListPage from "../DeploymentsListPage";
import { deriveDeploymentStatus } from "../lib/deploymentStatus";
import { startWaitOf } from "../lib/holdState";
import { DeployTracker } from "../new/DeployStep";
import {
  ID,
  detailView,
  fakeApi,
  renderDeployments,
  revisionView,
  summaryOf,
} from "./helpers";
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

// The server's words, as it sends them.
const TURN = "Revision 2 waits for its turn to start again on this server.";
const ENDED =
  "Revision 2 ended soon after it started. The server starts it again after a wait, longer each time.";
const DOWN = "Revision 2 is down. The server keeps trying to start it again.";
const STARTS =
  "Revision 2 is starting again. Calls are answered as soon as it is up.";
const TRIES = "This server keeps trying to start it.";
const REASON = "The upstream did not answer.";

const operation = detailView().operation;
const SILENT = { status: "unreachable", httpStatus: null, revision: 2 };

/** The record goes on saying "live": only the message tells. */
const waits = (message) =>
  detailView({
    message,
    operation: { ...operation, message },
    replicas: [{ state: "serving" }],
    scale: { min: 1, max: 1 },
    health: SILENT,
  });

/** A new version failed, and the one before it did not come back. */
const failedChange = () => {
  const message = `Port 41327 is in use. Revision 1 could not be started again either, for the same reason. ${TRIES}`;
  return detailView({
    status: "failed",
    liveRevision: null,
    message,
    operation: { ...operation, status: "failed", message },
    revisions: [
      revisionView(2, { status: "failed", liveAt: null }),
      revisionView(1),
    ],
    health: null,
  });
};

const apiOf = (detail) =>
  fakeApi({
    list: vi.fn(async () => [summaryOf(detail)]),
    get: vi.fn(async () => detail),
    health: vi.fn(async () => ({ health: SILENT, liveRevision: 2 })),
  });

const open = (detail, tab = "") =>
  renderDeployments(<DeploymentDetailPage />, {
    api: apiOf(detail),
    route: `/dashboard/deployments/${ID}${tab}`,
  });

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
});

describe("an agent that is down and that the server starts again", () => {
  it.each([TURN, ENDED, DOWN, STARTS])("is not live: %s", (sentence) => {
    for (const message of [sentence, `${REASON} ${sentence}`]) {
      expect(startWaitOf(waits(message))).toBe(sentence);
      expect(deriveDeploymentStatus(waits(message))).toMatchObject({
        label: "Waiting to start",
        isLive: false,
        canServe: false,
        servingRevision: null,
      });
    }
  });

  it.each([
    null,
    "Revision 2 is live.",
    "Revision 2 is down.",
    `${DOWN} Not the end.`,
  ])("reads nothing of it from another message: %s", (message) => {
    expect(startWaitOf(waits(message))).toBeNull();
    expect(deriveDeploymentStatus(waits(message)).isLive).toBe(true);
  });

  it("says nothing of it while a change runs, or while it is paused or stopped", () => {
    const at = new Date().toISOString();
    for (const more of [
      { status: "deploying" },
      { suspended: { at } },
      { stopped: { at } },
    ])
      expect(startWaitOf({ ...waits(DOWN), ...more })).toBeNull();
  });

  it.each([TURN, ENDED, DOWN, STARTS])(
    "says so on its page in the server's words: %s",
    async (sentence) => {
      open(waits(sentence));
      const notice = await screen.findByTestId("hold-notice");
      expect(notice).toHaveTextContent(sentence);
      const starts = sentence === STARTS;
      expect(notice).toHaveTextContent(
        `greeter is ${starts ? "starting again" : "down"}`,
      );
      if (!starts)
        expect(notice).toHaveTextContent("Until it runs, it answers no calls.");
      else expect(notice).not.toHaveTextContent(/is down|Until it runs/);
      expect(screen.getByTestId("deployment-live-status")).toHaveTextContent(
        /^Waiting to start$/,
      );
      expect(screen.getByTestId("live-revision")).toHaveTextContent(
        "No live revision",
      );
      // The record still counts the copy that went down as one that serves.
      expect(screen.queryByTestId("deployment-replicas")).toBeNull();
      const page = screen.getByTestId("omega-tab-deployment-detail");
      expect(page).not.toHaveTextContent(/failed|still running/i);
    },
  );

  it("is not called running at the end of the deploy that brought it up", async () => {
    renderDeployments(
      <DeployTracker id={ID} revision={2} onEdit={() => {}} />,
      { api: apiOf(waits(ENDED)) },
    );
    expect(await screen.findByText("greeter is down")).toBeVisible();
    const tracker = screen.getByTestId("deploy-tracker");
    expect(tracker).toHaveTextContent(ENDED);
    expect(tracker).not.toHaveTextContent(/running on this host|is live/i);
    expect(screen.queryByTestId("deploy-progress")).toBeNull();
  });

  it("can still be redeployed, or rolled back to an earlier revision", async () => {
    open(waits(ENDED));
    expect(await screen.findByTestId("deployment-redeploy-btn")).toBeEnabled();
    expect(screen.getByTestId("deployment-rollback-btn")).toBeEnabled();
  });

  it("is not called superseded in the list of revisions", async () => {
    open(waits(DOWN), "/revisions");
    const rows = await screen.findAllByTestId("revision-row");
    const status = (row) =>
      within(row).getByTestId("revision-status").textContent;
    expect(rows.map(status)).toEqual(["Waiting to start", "Superseded"]);
  });

  it("is waiting, not failed, after a new version failed and the old one did not come back", async () => {
    open(failedChange());
    expect(await screen.findByTestId("hold-notice")).toHaveTextContent(TRIES);
    expect(screen.getByTestId("deployment-live-status")).toHaveTextContent(
      /^Waiting to start$/,
    );
    // Why the last change failed stays on the page.
    expect(screen.getByTestId("deployment-last-failure")).toHaveTextContent(
      "Port 41327 is in use.",
    );
  });

  it.each([
    ["its record says live", waits(ENDED), ENDED],
    ["the last change failed", failedChange(), TRIES],
  ])("is waiting in the list too when %s", async (_name, detail, sentence) => {
    renderDeployments(<DeploymentsListPage />, { api: apiOf(detail) });
    const row = await screen.findByTestId("deployment-row");
    const chip = within(row).getByTestId("deployment-status");
    expect(chip).toHaveTextContent(/^Waiting to start$/);
    expect(within(row).getByTitle(sentence)).toContainElement(chip);
    expect(screen.getByTestId("deploy-instrument-strip")).toHaveTextContent(
      "0 live · 0 rolling · 0 stopped · 1 waiting to start",
    );
    const filter = screen.getByTestId("deployments-status-filter");
    fireEvent.change(filter, { target: { value: "live" } });
    expect(screen.queryByTestId("deployment-row")).toBeNull();
    fireEvent.change(filter, { target: { value: "waiting" } });
    await waitFor(() =>
      expect(screen.getByTestId("deployment-row")).toBeInTheDocument(),
    );
  });
});

describe("what the page says around an agent that is down", () => {
  const failedAs = (action, reason, more = {}) => {
    const message = `${reason} ${DOWN}`;
    return {
      ...waits(DOWN),
      status: "failed",
      message,
      operation: { ...operation, action, status: "failed", message: reason },
      ...more,
    };
  };

  // The server says that it is down only while no copy of it runs.
  it.each([
    ["one copy", [{ state: "serving" }], 1],
    ["two copies", [{ state: "serving" }, { state: "serving" }], 2],
    ["a copy that rests", [{ state: "serving" }, { state: "stopped" }], 2],
  ])("says that no call is answered, with %s", async (_, replicas, max) => {
    open({ ...waits(DOWN), replicas, scale: { min: 1, max } });
    expect(await screen.findByTestId("hold-notice")).toHaveTextContent(
      `${DOWN} Until it runs, it answers no calls.`,
    );
  });

  it("goes on saying that a pause failed, with the button to try again", async () => {
    const reason = "Revision 2 could not be paused; it is still running.";
    open(failedAs("suspend", reason));
    const notice = await screen.findByTestId("hold-notice");
    expect(notice).toHaveTextContent("greeter is down");
    expect(notice).toHaveTextContent(DOWN);
    expect(notice).toHaveTextContent(
      `The last pause failed. Reason at that time: ${reason}`,
    );
    expect(within(notice).getByTestId("notice-pause")).toBeEnabled();
    // Said once: the box on the Overview leaves the reason to the notice.
    expect(screen.getAllByText(/it is still running/)).toHaveLength(1);
  });

  it("dates the reason of a failed deploy whose old revision went down later", async () => {
    const reason = "Port 41327 is in use. Revision 2 is still serving.";
    open(failedAs("deploy", reason));
    const failure = await screen.findByTestId("deployment-last-failure");
    expect(failure).toHaveTextContent("Nothing is serving.");
    expect(failure).toHaveTextContent(`Reason at that time: ${reason}`);
  });

  it("names the revision that the server keeps trying to start, with nothing live", async () => {
    open(failedChange(), "/revisions");
    const rows = await screen.findAllByTestId("revision-row");
    expect(
      rows.map((row) => within(row).getByTestId("revision-status").textContent),
    ).toEqual(["Failed", "Waiting to start"]);
  });

  it("does not promise an address for the first revision to one that served before", async () => {
    open({ ...failedChange(), url: null });
    expect(
      await screen.findByTestId("deployment-endpoint-url"),
    ).toHaveTextContent("No URL until it runs again");
  });

  it("shows the calls that failed when the page is opened while it is down", async () => {
    const metrics = vi.fn(async () => ({
      requests: {
        available: true,
        calls: 8,
        server5xx: 6,
        errorRate: 0.75,
        p50Ms: 10,
        p95Ms: 20,
      },
    }));
    renderDeployments(<DeploymentDetailPage />, {
      api: { ...apiOf(waits(ENDED)), metrics },
      route: `/dashboard/deployments/${ID}`,
    });
    const tiles = await screen.findByTestId("deployment-metrics-grid");
    expect(
      await within(tiles).findByText("Failed calls (last hour)"),
    ).toBeVisible();
  });

  it.each([
    ["roll back", "deployment-rollback-btn", 1],
    ["redeploy", "deployment-redeploy-btn", 2],
  ])(
    "does not speak of a serving agent in the question to %s",
    async (_name, button, next) => {
      // The record says "live", so the server still offers a second copy.
      open({
        ...waits(DOWN),
        url: "https://greeter.agents.example.com",
        urlReach: "network",
        keepTrafficOffer: true,
        rollbackContinuity: "brief_interruption",
        scale: { min: 1, max: 2 },
      });
      fireEvent.click(await screen.findByTestId(button));
      const dialog = await screen.findByRole("dialog");
      expect(within(dialog).getByTestId("switchover-note")).toHaveTextContent(
        `The agent answers calls again once revision ${next} has started.`,
      );
      expect(dialog).not.toHaveTextContent(/is live now|gives no answers/);
      expect(within(dialog).queryByRole("checkbox")).toBeNull();
      if (next === 1)
        expect(dialog).toHaveTextContent("Revision 2 is down now.");
    },
  );

  it("promises no answers in the question when all of several copies are down", async () => {
    open({
      ...waits(DOWN),
      url: "https://greeter.agents.example.com",
      urlReach: "network",
      // Of the copies as they were recorded.
      rollbackContinuity: "continuous",
      replicas: [{ state: "serving" }, { state: "serving" }],
      scale: { min: 2, max: 2 },
    });
    fireEvent.click(await screen.findByTestId("deployment-rollback-btn"));
    expect(await screen.findByTestId("switchover-note")).toHaveTextContent(
      /^The agent answers calls again once revision 1 has started\.$/,
    );
  });

  it("says in the list too that it comes back by itself, in words on the screen", async () => {
    renderDeployments(<DeploymentsListPage />, { api: apiOf(waits(DOWN)) });
    const row = await screen.findByTestId("deployment-row");
    expect(within(row).getByTestId("starts-again")).toHaveTextContent(
      "Starts again by itself",
    );
  });

  it("is not called running at the end of a deploy while the server starts it again", async () => {
    renderDeployments(
      <DeployTracker id={ID} revision={2} onEdit={() => {}} />,
      {
        api: apiOf({
          ...waits("Restarting revision 2."),
          status: "deploying",
          operation: { ...operation, action: "restart", status: "deploying" },
        }),
      },
    );
    expect(await screen.findByText("greeter is restarting")).toBeVisible();
    const tracker = screen.getByTestId("deploy-tracker");
    expect(tracker).toHaveTextContent(
      "Calls may get no answer until it has started again.",
    );
    expect(tracker).not.toHaveTextContent(/running on this host|is live/i);
  });
});
