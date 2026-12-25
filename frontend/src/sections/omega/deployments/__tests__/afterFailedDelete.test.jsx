// An agent whose delete did not finish: what the pages say while it sleeps,
// after it ran again, and once it runs no more.
import React from "react";
import { cleanup, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import DeploymentDetailPage from "../DeploymentDetailPage";
import DeploymentsListPage from "../DeploymentsListPage";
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

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
});

const ago = (minutes) => new Date(Date.now() - minutes * 60_000).toISOString();
const NO_ANSWER = {
  status: "unreachable",
  httpStatus: null,
  revision: null,
  checkedAt: ago(0),
};
/** Its delete failed 30 minutes ago; it sleeps since 40 minutes ago. */
const asleep = (over) =>
  detailView({
    url: "https://greeter.agents.example.com",
    urlReach: "network",
    urlNote: null,
    test: { available: true },
    deletion: {
      id: "del-1",
      status: "failed",
      acceptedAt: ago(31),
      completedAt: ago(30),
      error: "A preview could not be removed.",
    },
    scale: { min: 0, max: 1, generation: 3 },
    replicas: [{ index: 0, state: "stopped", revision: 2, since: ago(40) }],
    health: NO_ANSWER,
    ...over,
  });
const running = (action, over) => ({
  seq: 3,
  action,
  revision: 2,
  by: "acc_1",
  startedAt: ago(1),
  ...over,
});
/** The last deploy failed before; what its reason says was true then. */
const deployFailed = {
  status: "failed",
  revision: 3,
  operation: running("deploy", {
    revision: 3,
    status: "failed",
    message: "Port 41327 is in use. Revision 2 is still serving.",
    endedAt: ago(45),
  }),
  revisions: [
    revisionView(3, { status: "failed", liveAt: undefined }),
    revisionView(2, { status: "live" }),
    revisionView(1),
  ],
};

const apiFor = (detail) =>
  fakeApi({
    list: vi.fn(async () => [
      {
        ...summaryOf(detail),
        deletion: detail.deletion,
        scale: detail.scale,
        replicas: detail.replicas,
      },
    ]),
    get: vi.fn(async () => detail),
    health: vi.fn(async () => ({ health: detail.health, liveRevision: 2 })),
    logs: vi.fn((_id, { onEvent }) => ({
      close: vi.fn(),
      done: (async () => {
        await Promise.resolve();
        onEvent({ event: "end", json: { reason: "nothing is running" } });
        return { ended: true };
      })(),
    })),
  });
const openPage = async (detail, tab = "") => {
  renderDeployments(<DeploymentDetailPage />, {
    api: apiFor(detail),
    route: `/dashboard/deployments/${ID}${tab}`,
  });
  return screen.findByTestId("deployment-live-status");
};

describe("An agent that sleeps after a delete that failed", () => {
  it("may not start, as long as nothing shows that it still can", async () => {
    expect(await openPage(asleep())).toHaveTextContent(
      /^Asleep, may not start$/,
    );
    expect(screen.getByTestId("deployment-test-endpoint-btn")).toBeDisabled();
  });

  it("still may not start when only its copy says that it rests since then", async () => {
    // The server gives this time also to a copy whose start it refused.
    const replicas = [{ index: 0, state: "stopped", since: ago(5) }];
    expect(await openPage(asleep({ replicas }))).toHaveTextContent(
      /^Asleep, may not start$/,
    );
    expect(screen.getByTestId("delete-failed-notice")).toHaveTextContent(
      "A restart shows whether it can still run.",
    );
  });

  it("is only asleep when it was restarted well since", async () => {
    const revisions = [
      revisionView(2, { status: "live", liveAt: ago(10) }),
      revisionView(1),
    ];
    expect(await openPage(asleep({ revisions }))).toHaveTextContent(/^Asleep$/);
    expect(screen.getByTestId("deployment-test-endpoint-btn")).toBeEnabled();
    // The delete is not finished all the same.
    const note = screen.getByTestId("delete-failed-notice");
    expect(note).toHaveTextContent("It has run since then");
    expect(note).not.toHaveTextContent(/may not start it|A restart shows/);
  });

  it("is only asleep in the list until its revisions are read", async () => {
    const detail = asleep();
    const api = apiFor(detail);
    let answer;
    api.get = vi.fn(() => new Promise((resolve) => (answer = resolve)));
    renderDeployments(<DeploymentsListPage />, { api });
    const status = await screen.findByTestId("deployment-status");
    expect(status).toHaveTextContent(/^Asleep/);
    expect(status).not.toHaveTextContent("may not start");
    await waitFor(() => expect(api.get).toHaveBeenCalled());
    answer(detail);
    await waitFor(() =>
      expect(screen.getByTestId("deployment-status")).toHaveTextContent(
        "Asleep, may not start",
      ),
    );
  });

  it.each([
    ["nothing else happened", {}],
    ["its last deploy failed too", deployFailed],
  ])("has one word in the list and on its page when %s", async (_, over) => {
    const detail = asleep(over);
    renderDeployments(<DeploymentsListPage />, { api: apiFor(detail) });
    await waitFor(() =>
      expect(screen.getByTestId("deployment-status")).toHaveTextContent(
        /^Asleep, may not start/,
      ),
    );
    cleanup();
    expect(await openPage(detail)).toHaveTextContent(/^Asleep, may not start$/);
  });

  it("does not repeat as true what was so when its last deploy failed", async () => {
    await openPage(asleep(deployFailed));
    const box = screen.getByTestId("deployment-last-failure");
    expect(box).toHaveTextContent("Nothing is serving.");
    expect(box).toHaveTextContent(
      "Reason at that time: Port 41327 is in use. Revision 2 is still serving.",
    );
  });

  it("is restarting while a restart runs", async () => {
    expect(
      await openPage(
        asleep({
          status: "deploying",
          operation: running("restart", { status: "deploying" }),
        }),
      ),
    ).toHaveTextContent(/^Asleep · Restarting$/);
  });

  it.each([
    ["restart", "Restarting", {}],
    [
      "restart",
      "Restarting",
      { revisions: [revisionView(2, { status: "live", liveAt: ago(10) })] },
    ],
    ["rollback", "Rolling back", { liveRevision: null }],
  ])(
    "is not called asleep during a %s when it always runs",
    async (action, says, over) => {
      const detail = asleep({
        status: "deploying",
        scale: { min: 1, max: 3 },
        replicas: [{ index: 0, state: "starting", since: ago(1) }],
        operation: running(action, { status: "deploying" }),
        ...over,
      });
      const only = new RegExp(`^${says}$`);
      expect(await openPage(detail)).toHaveTextContent(only);
      cleanup();
      renderDeployments(<DeploymentsListPage />, { api: apiFor(detail) });
      await waitFor(() =>
        expect(screen.getByTestId("deployment-status")).toHaveTextContent(only),
      );
    },
  );

  it("still says that calls from outside are refused in maintenance mode", async () => {
    expect(
      await openPage(asleep({ maintenance: { enabled: true } })),
    ).toHaveTextContent("Asleep, may not start · Maintenance mode");
  });

  it.each([
    ["sleeps", {}, "The agent is asleep, and a delete of it did not finish."],
    [
      "is down",
      { scale: { min: 1, max: 1 }, replicas: [{ state: "serving" }] },
      "The agent does not run, and a delete of it did not finish.",
    ],
  ])(
    "speaks of no failed start in its log when it %s",
    async (_, over, says) => {
      await openPage(asleep(over), "/logs");
      expect(await screen.findByText(new RegExp(says))).toBeInTheDocument();
      expect(document.body).not.toHaveTextContent("why the last start failed");
    },
  );

  it.each([
    ["is not running", { scale: { min: 1, max: 1 } }],
    ["rests", {}],
  ])(
    "offers no restart in its log when nothing is live and it %s",
    async (_, over) => {
      await openPage(
        asleep({ liveRevision: null, status: "failed", ...over }),
        "/logs",
      );
      await userEvent.click(screen.getByTestId("logs-runtime"));
      expect(
        await screen.findByText(
          "Nothing is running, and a delete of it did not finish, so there is no output to read.",
        ),
      ).toBeInTheDocument();
    },
  );

  it.each([
    ["ran since then", ago(10), "It has run since then", "may not start"],
    ["did not", ago(60), "so it may not start again", "has run since"],
  ])(
    "says of a paused one what is known when it %s",
    async (_, liveAt, says, not) => {
      await openPage(
        asleep({
          suspended: { at: ago(5) },
          revisions: [revisionView(2, { status: "live", liveAt })],
        }),
      );
      const note = screen.getByTestId("delete-failed-notice");
      expect(note).toHaveTextContent(says);
      expect(note).not.toHaveTextContent(not);
    },
  );

  // No call and no restart starts it before it is started again or resumed.
  it.each([
    ["paused", { suspended: { at: ago(5) } }],
    ["paused", { suspended: { at: ago(5) }, scale: { min: 1, max: 1 } }],
    ["stopped", { stopped: { at: ago(5) } }],
  ])("says in its log that it is %s", async (word, over) => {
    await openPage(asleep(over), "/logs");
    expect(
      await screen.findByText(
        `This deployment is ${word}, so there is no output to read.`,
      ),
    ).toBeInTheDocument();
  });

  it("is not promised in the settings to be kept by a pause", async () => {
    await openPage(asleep(), "/settings");
    const card = await screen.findByTestId("settings-run");
    expect(card).toHaveTextContent("Pause shuts the agent down");
    expect(card).not.toHaveTextContent("keeps its settings");
  });
});

describe("An agent that serves after a delete that failed", () => {
  /** Revision 3 serves since a minute ago; it was made before or after. */
  const serving = (createdAt) =>
    asleep({
      revision: 3,
      liveRevision: 3,
      scale: { min: 1, max: 1, generation: 4 },
      replicas: [{ index: 0, state: "serving", revision: 3, since: ago(1) }],
      health: { ...NO_ANSWER, status: "ok", httpStatus: 200, revision: 3 },
      revisions: [
        revisionView(3, { status: "live", createdAt, liveAt: ago(1) }),
        revisionView(2),
      ],
    });
  const openList = async (detail) => {
    const api = apiFor(detail);
    renderDeployments(<DeploymentsListPage />, { api });
    await waitFor(() => expect(api.get).toHaveBeenCalled());
    return api;
  };

  it("is an ordinary one in the list once somebody deployed it again", async () => {
    const api = await openList(serving(ago(5)));
    await waitFor(() =>
      expect(screen.queryByTestId("delete-failed")).toBeNull(),
    );
    expect(screen.getByTestId("deployment-status")).toHaveTextContent(/^Live$/);
    expect(api.get).toHaveBeenCalledTimes(1);
    cleanup();
    expect(await openPage(serving(ago(5)))).toHaveTextContent(
      /^Live · Healthy$/,
    );
    expect(screen.queryByTestId("delete-failed-notice")).toBeNull();
  });

  it("stays not fully deleted when it was only started again", async () => {
    await openList(serving(ago(50)));
    expect(await screen.findByTestId("delete-failed")).toHaveTextContent(
      /^Not fully deleted$/,
    );
    expect(screen.getByTestId("deployment-status")).toHaveTextContent(/^Live$/);
  });
});

describe("The address of an agent without one", () => {
  const none = { url: null, liveRevision: null, status: "failed" };
  it.each([
    [
      "served before",
      { ...none, revisions: [revisionView(2), revisionView(1)] },
      "No URL until it runs again",
    ],
    [
      "never served",
      {
        ...none,
        revisions: [revisionView(1, { status: "failed", liveAt: undefined })],
      },
      "URL appears when the first revision is serving",
    ],
  ])("says what is missing for one that %s", async (_, over, words) => {
    await openPage(detailView(over));
    expect(screen.getByTestId("deployment-endpoint-url")).toHaveTextContent(
      words,
    );
  });
});
