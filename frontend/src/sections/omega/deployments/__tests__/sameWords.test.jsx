import React from "react";
import { act, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import OpenInStudio from "../components/OpenInStudio";
import DeploymentDetailPage from "../DeploymentDetailPage";
import DeploymentsListPage from "../DeploymentsListPage";
import answers from "./fixtures/engineAnswers.json";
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

const { live } = answers;
const SILENT = { status: "unreachable", httpStatus: null, revision: null };
const HELD = { suspended: { at: "2026-12-24T01:56:20.525Z" } };

/**
 * What a real server answered in the middle of a change of revision 1, which
 * was live: `row` in the list, `detail` on the page. The health check got no
 * answer, and the server still called the replica "serving".
 */
const during = (action, message, { state = "serving", ...held } = {}) => {
  const row = {
    ...listRow(live),
    ...held,
    status: "deploying",
    latestOutcome: "deploying",
    message,
    replicas: [{ index: 0, state, revision: 1 }],
  };
  return {
    row,
    detail: {
      ...live,
      ...row,
      operation: { seq: 2, action, revision: 1, status: "deploying", message },
      health: SILENT,
    },
  };
};
function listRow({ operation, revisions, history, health, ...row }) {
  return row;
}

const RESTART = during(
  "restart",
  "Checking revision 1 before it takes traffic.",
);
const NEW_TOKEN = during(
  "token_rotation",
  "Restarting revision 1 with a new access token.",
);
const PAUSE = during("suspend", "Pausing revision 1.", HELD);
const START = during("unsuspend", "Starting revision 1 again.", {
  ...HELD,
  state: "starting",
});

const openList = (rows, api) =>
  renderDeployments(<DeploymentsListPage />, {
    api: fakeApi({ list: vi.fn(async () => rows), ...api }),
  });
const openPage = (detail, health = { health: detail.health }) =>
  renderDeployments(<DeploymentDetailPage />, {
    api: fakeApi({
      get: vi.fn(async () => detail),
      health: vi.fn(async () => health),
    }),
    route: `/dashboard/deployments/${detail.id}`,
  });
const chip = () => screen.getByTestId("deployment-status");
const strip = () => screen.getByTestId("deploy-instrument-strip");

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
});

describe("One change, the same words in the list and on the page", () => {
  it.each([
    ["restart", RESTART, "Live · Restarting", "1 live · 0 rolling"],
    [
      "new token",
      NEW_TOKEN,
      "Live · Restarting with the new token",
      "1 live · 0 rolling",
    ],
    ["pause", PAUSE, "Pausing", "0 live · 1 rolling"],
    ["start again", START, "Starting again", "0 live · 1 rolling"],
  ])("%s", async (_, { row, detail }, words, count) => {
    const list = openList([row], { get: vi.fn(async () => detail) });
    await waitFor(() => expect(chip()).toHaveTextContent(words));
    // One deployment is one, also while it changes.
    expect(strip()).toHaveTextContent(`${count} · 0 stopped`);
    list.unmount();

    openPage(detail);
    const header = await screen.findByTestId("deployment-live-status");
    // Only the page has a health check.
    expect(header.textContent.replace(" · Unreachable", "")).toBe(words);
  });

  it("does not call a push to a registry a restart", async () => {
    const { row, detail } = during(
      "push",
      "Pushing revision 1 to the registry.",
    );
    openList([row], { get: vi.fn(async () => detail) });
    await waitFor(() =>
      expect(chip()).toHaveTextContent("Live · Pushing to a registry"),
    );
  });

  it("keeps the vaguer word when the change cannot be read", async () => {
    const get = vi.fn(async () => {
      throw Object.assign(new Error("off"), { status: 404 });
    });
    openList([PAUSE.row], { get });
    await waitFor(() => expect(get).toHaveBeenCalled());
    expect(chip()).toHaveTextContent(/^Updating$/);
  });

  it.each([
    ["restart", RESTART, "Live, last restart failed"],
    ["new token", NEW_TOKEN, "Live, last restart failed"],
    ["pause", { row: RESTART.row, detail: PAUSE.detail }, "Live, last pause failed"],
  ])("a %s that failed", async (_, { row, detail }, words) => {
    const failed = { status: "failed", latestOutcome: "failed", suspended: null };
    const after = {
      ...detail,
      ...failed,
      operation: { ...detail.operation, status: "failed" },
      health: answers.health.health,
    };
    const list = openList([{ ...row, ...failed }], {
      get: vi.fn(async () => after),
    });
    await waitFor(() => expect(chip()).toHaveTextContent(words));
    list.unmount();
    openPage(after);
    expect(
      await screen.findByTestId("deployment-live-status"),
    ).toHaveTextContent(words);
  });

  it("a start again that failed", async () => {
    const failed = { ...START.row, status: "failed" };
    openList([failed], {
      get: vi.fn(async () => ({
        ...START.detail,
        status: "failed",
        operation: { ...START.detail.operation, status: "failed" },
      })),
    });
    await waitFor(() =>
      expect(screen.getByTestId("last-change-failed")).toHaveTextContent(
        /^Last start again failed$/,
      ),
    );
    expect(chip()).toHaveTextContent(/^Paused$/);
  });

  it("counts a stopped one as stopped only, also while a change runs", async () => {
    const stopped = { at: "2026-12-24T01:56:20.525Z", reason: null };
    openList([{ ...RESTART.row, stopped }], {
      get: vi.fn(async () => ({ ...RESTART.detail, stopped })),
    });
    await waitFor(() =>
      expect(strip()).toHaveTextContent("0 live · 0 rolling · 1 stopped"),
    );
  });

  it("reads no deployment whose row says enough", async () => {
    const get = vi.fn();
    openList(
      [listRow(live), { ...listRow(live), revision: 2, status: "building" }],
      { get },
    );
    await screen.findAllByTestId("deployment-row");
    expect(
      screen
        .getAllByTestId("deployment-status")
        .map(({ textContent }) => textContent),
    ).toEqual(["Running on this host", "Live · Update building"]);
    expect(get).not.toHaveBeenCalled();
  });

  it("names a new token whose restart failed after the restart", async () => {
    openPage({
      ...NEW_TOKEN.detail,
      status: "failed",
      operation: { ...NEW_TOKEN.detail.operation, status: "failed" },
    });
    expect(
      await screen.findByTestId("deployment-last-failure"),
    ).toHaveTextContent("The last restart (revision 1) failed");
  });
});

describe("What the names in the list cost", () => {
  // In steps: React shows what came in at the end of each `act`.
  const pass = async (ms) => {
    for (let gone = 0; gone < ms; gone += 100)
      await act(() => vi.advanceTimersByTimeAsync(100));
  };
  const many = (count) =>
    Array.from({ length: count }, (_, index) => ({
      ...RESTART.row,
      id: `dep-${String(index).padStart(16, "0")}`,
    }));
  const chips = () =>
    screen
      .queryAllByTestId("deployment-status")
      .map(({ textContent }) => textContent);

  const passUntil = async (words) => {
    for (let gone = 0; gone < 20_000 && chips()[0] !== words; gone += 100)
      await pass(100);
    expect(chips()).toEqual([words]);
  };

  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("reads a row once, and keeps the name until the row itself has changed", async () => {
    const server = { row: RESTART.row, detail: RESTART.detail };
    const get = vi.fn(async () => server.detail);
    openList([], { list: vi.fn(async () => [server.row]), get });
    await pass(60_000);
    expect(chips()).toEqual(["Live · Restarting"]);
    expect(get).toHaveBeenCalledTimes(1);
    // The change ends a moment before the list says so.
    server.detail = live;
    await pass(6_000);
    expect(chips()).toEqual(["Live · Restarting"]);
    server.row = listRow(live);
    await passUntil("Running on this host");
    expect(get).toHaveBeenCalledTimes(1);
  });

  it("does not call the next change by the name of the last one", async () => {
    const server = { row: RESTART.row, detail: RESTART.detail };
    const get = vi.fn(async () => server.detail);
    openList([], { list: vi.fn(async () => [server.row]), get });
    await passUntil("Live · Restarting");
    server.row = listRow(live);
    await passUntil("Running on this host");
    server.row = NEW_TOKEN.row;
    // The first read of the new change gets no answer.
    get.mockRejectedValueOnce(Object.assign(new Error("off"), { status: 503 }));
    server.detail = NEW_TOKEN.detail;
    await passUntil("Live · Update deploying");
    await passUntil("Live · Restarting with the new token");
    // It fails: read once more, and then not again.
    server.row = { ...NEW_TOKEN.row, status: "failed" };
    server.detail = { ...NEW_TOKEN.detail, status: "failed" };
    get.mockClear();
    await pass(60_000);
    expect(chips()).toEqual(["Live, last restart failed"]);
    expect(get).toHaveBeenCalledTimes(1);
  });

  it("does so also when the list never saw the last one end", async () => {
    const server = { row: PAUSE.row, detail: PAUSE.detail };
    const get = vi.fn(async () => server.detail);
    openList([], { list: vi.fn(async () => [server.row]), get });
    await passUntil("Pausing");
    server.row = START.row;
    get.mockRejectedValueOnce(Object.assign(new Error("off"), { status: 503 }));
    server.detail = START.detail;
    await passUntil("Updating");
    await passUntil("Starting again");
  });

  it.each([
    ["with another sentence", "Revision 1 could not be paused."],
    ["with the same sentence", "Revision 1 could not be started."],
  ])("tells two changes apart that failed, %s", async (_, message) => {
    const failed = (action, row) => {
      const after = { ...row, status: "failed", latestOutcome: "failed" };
      return {
        row: { ...RESTART.row, ...after },
        detail: {
          ...RESTART.detail,
          ...after,
          operation: { action, ...after },
        },
      };
    };
    let server = failed("restart", {
      message: "Revision 1 could not be started.",
      updatedAt: "2026-12-24T02:00:00.000Z",
    });
    const get = vi.fn(async () => server.detail);
    openList([], { list: vi.fn(async () => [server.row]), get });
    await passUntil("Live, last restart failed");
    server = failed("suspend", {
      message,
      updatedAt: "2026-12-24T02:01:00.000Z",
    });
    // The first read of it gets no answer: not the old name meanwhile.
    get.mockRejectedValueOnce(Object.assign(new Error("off"), { status: 503 }));
    await passUntil("Live, last change failed");
    await passUntil("Live, last pause failed");
    await pass(30_000);
    expect(get).toHaveBeenCalledTimes(3);
  });

  it("reads a few rows at a time, at the pace of the list", async () => {
    const rows = many(10);
    const get = vi.fn(async (id) => ({ ...RESTART.detail, id }));
    openList(rows, { get });
    await pass(100);
    expect(get).toHaveBeenCalledTimes(3);
    await pass(2_500);
    expect(get).toHaveBeenCalledTimes(3);
    await pass(500);
    expect(get).toHaveBeenCalledTimes(6);
    await pass(60_000);
    expect(chips()).toEqual(rows.map(() => "Live · Restarting"));
    expect(get.mock.calls.map(([id]) => id)).toEqual(rows.map(({ id }) => id));
  });

  it("gives up on rows that cannot be read, after those that can", async () => {
    const rows = many(5);
    const off = new Set(rows.slice(0, 3).map(({ id }) => id));
    const get = vi.fn(async (id) => {
      if (off.has(id)) throw Object.assign(new Error("off"), { status: 404 });
      return { ...RESTART.detail, id };
    });
    openList(rows, { get });
    await pass(3_100);
    expect(chips().slice(3)).toEqual(["Live · Restarting", "Live · Restarting"]);
    await pass(60_000);
    expect(chips()[0]).toBe("Live · Update deploying");
    expect(get).toHaveBeenCalledTimes(3 * 3 + 2);
  });

  it("shows the good answers beside one that does not come", async () => {
    const rows = many(5);
    const get = vi.fn((id) =>
      id === rows[0].id
        ? new Promise(() => {})
        : Promise.resolve({ ...RESTART.detail, id }),
    );
    openList(rows, { get });
    await pass(300);
    expect(chips().slice(1, 3)).toEqual([
      "Live · Restarting",
      "Live · Restarting",
    ]);
    await pass(10_000);
    expect(chips()).toEqual([
      "Live · Update deploying",
      ...rows.slice(1).map(() => "Live · Restarting"),
    ]);
    await pass(60_000);
    expect(get).toHaveBeenCalledTimes(3 + 4);
  });

  it("keeps the good answers beside one that is refused", async () => {
    const rows = many(3);
    const get = vi.fn(async (id) => ({ ...RESTART.detail, id }));
    get.mockRejectedValueOnce(
      Object.assign(new Error("later"), { code: "session_exchange_throttled" }),
    );
    openList(rows, { get });
    await pass(300);
    expect(chips()).toEqual([
      "Live · Update deploying",
      "Live · Restarting",
      "Live · Restarting",
    ]);
    await pass(10_000);
    expect(chips()[0]).toBe("Live · Restarting");
    expect(get).toHaveBeenCalledTimes(4);
  });

  it("waits longer once the person has used up the sign-ins", async () => {
    const get = vi.fn(async () => RESTART.detail);
    get.mockRejectedValueOnce(
      Object.assign(new Error("later"), { code: "session_exchange_throttled" }),
    );
    openList([RESTART.row], { get });
    await pass(4_500);
    expect(get).toHaveBeenCalledTimes(1);
    await pass(1_000);
    expect(chips()).toEqual(["Live · Restarting"]);
  });
});

describe("What is only so while something else is", () => {
  it("counts no replica as ready while the health check gets no answer", async () => {
    openPage(RESTART.detail);
    expect(await screen.findByTestId("deployment-replicas")).toHaveTextContent(
      /^1 replica$/,
    );
    expect(screen.getByTestId("deployment-metrics-grid")).toHaveTextContent(
      "1 replicaNo answer to the health check",
    );
  });

  it("says in the list and on the page that maintenance mode is on", async () => {
    const maintenance = { enabled: true, message: null };
    const list = openList([{ ...listRow(live), maintenance }]);
    expect(await screen.findByTestId("deployment-status")).toHaveTextContent(
      /^Live · Maintenance mode$/,
    );
    list.unmount();
    const page = openPage({ ...live, maintenance }, answers.health);
    expect(
      await screen.findByTestId("deployment-live-status"),
    ).toHaveTextContent(/^Live · Maintenance mode$/);
    // Nobody is sent to an address that refuses the call.
    expect(screen.getByTestId("no-test-reason")).toHaveTextContent(
      /^This server cannot run a test from this page\. Maintenance mode is on, so calls from outside are refused\.$/,
    );
    page.unmount();
    openPage(
      { ...live, maintenance },
      { health: { ...answers.health.health, status: "unavailable" } },
    );
    await waitFor(() =>
      expect(screen.getByTestId("deployment-live-status")).toHaveTextContent(
        /^Live · Unhealthy · Maintenance mode$/,
      ),
    );
  });

  it("shows a long name in full", async () => {
    openList([RESTART.row], { get: vi.fn(async () => NEW_TOKEN.detail) });
    await waitFor(() =>
      expect(chip()).toHaveTextContent("Live · Restarting with the new token"),
    );
    expect(chip()).toHaveStyle({ whiteSpace: "normal", height: "auto" });
  });

  it("says where to get a token when this tab holds none", () => {
    renderDeployments(
      <OpenInStudio
        deployment={{
          ...live,
          url: "https://price-helper.example.com",
          studioUrl: "https://price-helper.example.com/",
          urlReach: "network",
        }}
      />,
    );
    expect(screen.getByTestId("studio-page-gate")).toHaveTextContent(
      /^The Studio page asks for this deployment's access token\. If you no longer have it, make a new one under Settings\.$/,
    );
  });
});
