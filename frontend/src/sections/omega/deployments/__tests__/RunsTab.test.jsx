import React from "react";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import axios from "src/utils/axios";
import { paths } from "src/routes/paths";

import { AgentsApiProvider } from "src/sections/omega/agents/api/AgentsApiContext";

import { resetAccessTokensForTests } from "../lib/accessTokens";
import { absoluteTime, relativeTime } from "../lib/format";
import { deploymentPath } from "../lib/links";
import { ID, detailView, fakeApi, renderDeployments } from "./helpers";
import {
  PROJECT_A,
  emptyRunSummary,
  runSummary,
  serverError,
} from "./fixtures/runSummary";
import { session, workspace } from "./session-mock";

// The real endpoints map; only the transport is replaced.
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { get: vi.fn(), post: vi.fn() } };
});
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));
// The Observe traces grid is its own surface; here only what it is handed.
vi.mock("src/sections/projects/LLMTracing/TraceGrid", () => ({
  default: (props) => (
    <div
      data-testid="trace-grid"
      data-project-id={props.projectId}
      data-enabled={String(props.enabled)}
      data-filters={JSON.stringify(props.filters)}
    />
  ),
}));

const { default: DeploymentDetailPage } = await import(
  "../DeploymentDetailPage"
);

const runsAt = deploymentPath(ID, "runs");
const ok = (body) => ({ data: { status: true, result: body } });

const observe = (overrides = {}) => ({
  projectName: "deploy/greeter",
  captureContent: true,
  projectId: PROJECT_A,
  link: "linked",
  linkError: null,
  alertsDeferred: null,
  ...overrides,
});

const apiWith = (value) =>
  fakeApi({ get: vi.fn(async () => detailView({ observe: value })) });

const summaryCalls = () =>
  axios.get.mock.calls.filter(([url]) => String(url).includes("run-summary"));

function answerWith(make) {
  axios.get.mockImplementation(async (url, config) =>
    ok(make(config?.params?.window)),
  );
}

const tile = (name) => within(screen.getByRole("group", { name }));

async function renderRuns({ observe: value = observe(), route = runsAt } = {}) {
  // The agent registry is not what these tests are about: it knows no agents.
  renderDeployments(
    <AgentsApiProvider hosted={{ list: async () => [] }}>
      <DeploymentDetailPage />
    </AgentsApiProvider>,
    {
      api: apiWith(value),
      route,
    },
  );
  return screen.findByTestId("panel-runs");
}

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
  resetAccessTokensForTests();
  axios.get.mockReset();
  axios.post.mockReset();
});

describe("the Runs tab address", () => {
  it("is /runs under the deployment, from both link builders", () => {
    expect(paths.dashboard.deployments.detail("dep_42", "runs")).toBe(
      "/dashboard/deployments/dep_42/runs",
    );
    expect(deploymentPath("dep_42", "runs")).toBe(
      "/dashboard/deployments/dep_42/runs",
    );
  });

  it("sits right after Overview in the tab strip", async () => {
    answerWith((window) => runSummary(PROJECT_A, window));
    await renderRuns();
    const tabs = screen.getAllByRole("tab").map((tab) => tab.textContent);
    expect(tabs.slice(0, 2)).toEqual(["Overview", "Runs"]);
    expect(screen.getByTestId("tab-runs")).toHaveAttribute(
      "aria-selected",
      "true",
    );
  });
});

describe("Runs tab tiles", () => {
  it("shows the 24 h figures by default", async () => {
    answerWith((window) => runSummary(PROJECT_A, window));
    await renderRuns();
    expect(await screen.findByRole("group", { name: "Runs" })).toBeVisible();
    expect(tile("Runs").getByText("128")).toBeInTheDocument();
    expect(tile("Errors").getByText("4")).toBeInTheDocument();
    expect(tile("Errors").getByText("3.1% error rate")).toBeInTheDocument();
    expect(
      tile("p50 / p95 latency").getByText("840 ms / 2.31 s"),
    ).toBeInTheDocument();
    expect(tile("Estimated spend").getByText("$1.23 est.")).toBeInTheDocument();
    const lastRun = "2026-11-30T03:52:00.000Z";
    const last = tile("Last run").getByText(relativeTime(lastRun));
    expect(last).toHaveAttribute("title", absoluteTime(lastRun));
    expect(summaryCalls()).toHaveLength(1);
    expect(summaryCalls()[0][1]).toEqual({ params: { window: "24h" } });
    expect(screen.getByRole("button", { name: "24 h" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("switches to 7 d and 30 d, asking for that window and keeping it in the address", async () => {
    answerWith((window) => runSummary(PROJECT_A, window));
    await renderRuns();
    await screen.findByRole("group", { name: "Runs" });

    await userEvent.click(screen.getByRole("button", { name: "7 d" }));
    await waitFor(() =>
      expect(tile("Runs").getByText("768")).toBeInTheDocument(),
    );
    expect(tile("Errors").getByText("24")).toBeInTheDocument();
    expect(tile("Estimated spend").getByText("$7.38 est.")).toBeInTheDocument();
    expect(summaryCalls().at(-1)[1]).toEqual({ params: { window: "7d" } });
    expect(screen.getByTestId("location")).toHaveTextContent(
      `${runsAt}?window=7d`,
    );

    await userEvent.click(screen.getByRole("button", { name: "30 d" }));
    await waitFor(() =>
      expect(tile("Runs").getByText("3,200")).toBeInTheDocument(),
    );
    expect(tile("Errors").getByText("100")).toBeInTheDocument();
    expect(
      tile("Estimated spend").getByText("$30.75 est."),
    ).toBeInTheDocument();
    expect(summaryCalls().at(-1)[1]).toEqual({ params: { window: "30d" } });
    expect(screen.getByRole("button", { name: "30 d" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("opens on the window in the address", async () => {
    answerWith((window) => runSummary(PROJECT_A, window));
    await renderRuns({ route: `${runsAt}?window=30d` });
    expect(await screen.findByText("3,200")).toBeInTheDocument();
    expect(summaryCalls()[0][1]).toEqual({ params: { window: "30d" } });
  });

  it("shows an em dash for a last run that never happened", async () => {
    answerWith((window) =>
      runSummary(PROJECT_A, window, { last_run_at: null, cost: null }),
    );
    await renderRuns();
    await screen.findByRole("group", { name: "Runs" });
    expect(tile("Last run").getByText("—")).toBeInTheDocument();
    expect(tile("Estimated spend").getByText("—")).toBeInTheDocument();
  });
});

describe("Runs tab by Observe link state", () => {
  const expectNoMetrics = () => {
    expect(screen.queryByRole("group", { name: "Runs" })).toBeNull();
    expect(screen.queryByRole("group", { name: "Errors" })).toBeNull();
    expect(screen.queryByTestId("trace-grid")).not.toBeInTheDocument();
    expect(screen.queryByText("0")).not.toBeInTheDocument();
    expect(summaryCalls()).toHaveLength(0);
  };

  it("says it is linking to Observe while the link is pending, and asks for no metrics", async () => {
    await renderRuns({
      observe: observe({ link: "pending", projectId: null }),
    });
    expect(await screen.findByText("Linking to Observe…")).toBeInTheDocument();
    expect(screen.queryByText("Not linked")).not.toBeInTheDocument();
    expectNoMetrics();
  });

  it("says traces are not reaching Observe, with the safe reason and a link to Overview, when the link is failing", async () => {
    await renderRuns({
      observe: observe({
        link: "failing",
        projectId: null,
        linkError: { message: "The Observe project was deleted." },
      }),
    });
    expect(
      await screen.findByText("Traces aren't reaching Observe"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("The Observe project was deleted."),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "See Traces on Overview" }),
    ).toHaveAttribute("href", deploymentPath(ID));
    expectNoMetrics();
  });

  it("shows no reason when the failing link's error is not safe to show", async () => {
    await renderRuns({
      observe: observe({
        link: "failing",
        projectId: null,
        linkError: { message: "connect ECONNREFUSED 10.0.0.4:8000" },
      }),
    });
    expect(
      await screen.findByText("Traces aren't reaching Observe"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/ECONNREFUSED/)).not.toBeInTheDocument();
    expect(screen.queryByText(/10\.0\.0\.4/)).not.toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "See Traces on Overview" }),
    ).toHaveAttribute("href", deploymentPath(ID));
    expectNoMetrics();
  });

  it("says not linked when the link is off, with a way to Overview", async () => {
    await renderRuns({ observe: observe({ link: "off", projectId: null }) });
    expect(await screen.findByText("Not linked")).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "See Traces on Overview" }),
    ).toHaveAttribute("href", deploymentPath(ID));
    expect(screen.queryByText("Linking to Observe…")).not.toBeInTheDocument();
    expect(
      screen.queryByText("Traces aren't reaching Observe"),
    ).not.toBeInTheDocument();
    expectNoMetrics();
  });

  it("says not linked when the deployment has no Observe relay at all", async () => {
    await renderRuns({ observe: null });
    expect(await screen.findByText("Not linked")).toBeInTheDocument();
    expectNoMetrics();
  });
});

describe("Runs tab with no runs", () => {
  it.each([
    ["24h", "24 h", "No runs in the last 24 hours"],
    ["7d", "7 d", "No runs in the last 7 days"],
    ["30d", "30 d", "No runs in the last 30 days"],
  ])("says so for %s and keeps the window switch", async (_, label, text) => {
    answerWith((window) => emptyRunSummary(PROJECT_A, window));
    await renderRuns({ route: `${runsAt}?window=${_}` });
    expect(await screen.findByText(text)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: label })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByRole("group", { name: "Window" })).toBeInTheDocument();
  });

  it("follows the window switch", async () => {
    answerWith((window) => emptyRunSummary(PROJECT_A, window));
    await renderRuns();
    expect(
      await screen.findByText("No runs in the last 24 hours"),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "7 d" }));
    expect(
      await screen.findByText("No runs in the last 7 days"),
    ).toBeInTheDocument();
  });
});

describe("Runs tab when metrics fail", () => {
  it("says so and Retry asks again and recovers", async () => {
    axios.get.mockRejectedValueOnce(serverError());
    answerWith((window) => runSummary(PROJECT_A, window));
    await renderRuns();
    expect(
      await screen.findByText("Couldn't load run metrics"),
    ).toBeInTheDocument();
    expect(summaryCalls()).toHaveLength(1);

    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("128")).toBeInTheDocument();
    expect(summaryCalls()).toHaveLength(2);
    expect(
      screen.queryByText("Couldn't load run metrics"),
    ).not.toBeInTheDocument();
  });
});

describe("Runs tab traces", () => {
  it("hands the traces grid the linked project and the selected window", async () => {
    answerWith((window) => runSummary(PROJECT_A, window));
    await renderRuns();
    const grid = await screen.findByTestId("trace-grid");
    expect(grid).toHaveAttribute("data-project-id", PROJECT_A);
    expect(grid).toHaveAttribute("data-enabled", "true");
    const [dateRow] = JSON.parse(grid.getAttribute("data-filters"));
    expect(dateRow.column_id).toBe("created_at");
    const [start, end] = dateRow.filter_config.filter_value;
    expect(Date.parse(end) - Date.parse(start)).toBe(24 * 3_600_000);
  });

  it("links to the project's traces in Observe", async () => {
    answerWith((window) => runSummary(PROJECT_A, window));
    await renderRuns();
    const link = await screen.findByRole("link", { name: "Open in Observe" });
    const href = new URL(link.getAttribute("href"), window.location.origin);
    expect(href.pathname).toBe(`/dashboard/observe/${PROJECT_A}/llm-tracing`);
    expect(href.searchParams.get("observeReturnTo")).toBe(runsAt);
  });
});
