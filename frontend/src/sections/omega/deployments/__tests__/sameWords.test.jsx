import React from "react";
import { screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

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

  it("asks at the pace of the page, and does not name a change that has ended", async () => {
    const ended = { ...RESTART.detail.operation, status: "live" };
    const get = vi
      .fn(async () => ({ ...live, operation: ended }))
      .mockImplementationOnce(async () => RESTART.detail);
    openList([RESTART.row], { get });
    await waitFor(() => expect(chip()).toHaveTextContent("Live · Restarting"));
    await waitFor(
      () => expect(chip()).toHaveTextContent(/^Live · Update deploying$/),
      { timeout: 4_000 },
    );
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
    openPage({ ...live, maintenance }, answers.health);
    expect(
      await screen.findByTestId("deployment-live-status"),
    ).toHaveTextContent(/^Live · Maintenance mode$/);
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
