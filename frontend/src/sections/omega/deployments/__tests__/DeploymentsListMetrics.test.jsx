import React from "react";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import axios from "src/utils/axios";

import { RUN_METRICS_ERROR } from "../api/runSummaryApi";
import {
  PROJECT_A,
  PROJECT_B,
  PROJECT_EMPTY,
  emptyRunSummary,
  observeFailing,
  observeLinked,
  observeOff,
  observePending,
  runSummaries,
  runSummary,
  serverError,
} from "./fixtures/runSummary";
import { detailView, fakeApi, renderDeployments, summaryOf } from "./helpers";
import { session, workspace } from "./session-mock";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { get: vi.fn(), post: vi.fn() } };
});

const { default: DeploymentsListPage } = await import("../DeploymentsListPage");

const ok = (body) => ({ data: { status: true, result: body } });

const linked = (projectId) => ({
  link: "linked",
  projectId,
  projectName: "p",
});

function deployment(id, name, observe, extra = {}) {
  return {
    ...summaryOf(detailView({ id, name })),
    observe,
    ...extra,
  };
}

const STOPPED = {
  at: "2026-11-30T03:00:00.000Z",
  by: "acc_1",
  reason: "Pausing for the weekend",
};

const apiWith = (...deployments) =>
  fakeApi({ list: vi.fn(async () => deployments) });

const HEADINGS = [
  "Name",
  "Status",
  "Live revision",
  "URL",
  "Updated",
  "Runs (24 h)",
  "Errors (24 h)",
  "Estimated spend (24 h)",
  "Last run",
];

function narrow() {
  const original = window.matchMedia;
  window.matchMedia = (query) => ({
    matches: /max-width/.test(query),
    media: query,
    onchange: null,
    addListener: () => undefined,
    removeListener: () => undefined,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
    dispatchEvent: () => false,
  });
  return () => {
    window.matchMedia = original;
  };
}

beforeEach(() => {
  axios.get.mockReset();
  Object.assign(session, { state: "ready", code: null, message: null });
});

describe("Deployments list run metrics", () => {
  it("adds the four metric columns next to the existing ones", async () => {
    axios.get.mockResolvedValue(
      ok(runSummaries([runSummary(PROJECT_A, "24h")])),
    );
    renderDeployments(<DeploymentsListPage />, {
      api: apiWith(deployment("dep-a", "alpha", linked(PROJECT_A))),
    });
    await screen.findByText("alpha");
    for (const heading of HEADINGS) {
      expect(
        screen.getByRole("columnheader", { name: heading }),
      ).toBeInTheDocument();
    }
  });

  it("shows runs, errors with their rate, estimated spend and last run for a linked deployment", async () => {
    axios.get.mockResolvedValue(
      ok(runSummaries([runSummary(PROJECT_A, "24h")])),
    );
    renderDeployments(<DeploymentsListPage />, {
      api: apiWith(deployment("dep-a", "alpha", linked(PROJECT_A))),
    });
    const row = await screen.findByTestId("deployment-row");
    expect(await within(row).findByText("128")).toBeInTheDocument();
    expect(within(row).getByText("4 (3.1%)")).toBeInTheDocument();
    expect(within(row).getByText("$1.23 est.")).toBeInTheDocument();
    expect(
      within(row).getByTitle("2026-11-30T03:52:00.000Z"),
    ).toHaveTextContent(/ ago$/);
  });

  it("shows Not linked as a link to Overview, never a zero, without a linked project", async () => {
    // A pending link now reads "Linking to Observe…" (The Deployments list reads
    // each deployment's Observe link as linked, pending, failing with a safe
    // reason, or not linked), so this Not linked case uses a link that is off.
    renderDeployments(<DeploymentsListPage />, {
      api: apiWith(
        deployment("dep-n", "nolink", { link: "off", projectId: null }),
      ),
    });
    const row = await screen.findByTestId("deployment-row");
    const link = within(row).getByRole("link", { name: "Not linked" });
    expect(link).toHaveAttribute("href", "/dashboard/deployments/dep-n");
    expect(link).toHaveAttribute(
      "title",
      "No traces have reached Observe. The Traces card on Overview says why.",
    );
    expect(within(row).queryByText("0")).not.toBeInTheDocument();
    expect(axios.get).not.toHaveBeenCalled();
    await userEvent.click(link);
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/dashboard/deployments/dep-n",
    );
  });

  it("shows loading skeletons in the metric cells while the summaries load", async () => {
    axios.get.mockReturnValue(new Promise(() => {}));
    renderDeployments(<DeploymentsListPage />, {
      api: apiWith(deployment("dep-a", "alpha", linked(PROJECT_A))),
    });
    await screen.findByText("alpha");
    expect(screen.getAllByTestId("run-metrics-loading")).toHaveLength(4);
  });

  it("shows a dash with the reason when the summaries fail, and keeps the rest of the row", async () => {
    axios.get.mockRejectedValue(serverError());
    renderDeployments(<DeploymentsListPage />, {
      api: apiWith(deployment("dep-a", "alpha", linked(PROJECT_A))),
    });
    const row = await screen.findByTestId("deployment-row");
    const dashes = await within(row).findAllByLabelText(RUN_METRICS_ERROR);
    expect(dashes).toHaveLength(4);
    for (const dash of dashes) expect(dash).toHaveTextContent("—");
    expect(within(row).getByText("alpha")).toBeInTheDocument();
    expect(within(row).getByTestId("deployment-status")).toBeInTheDocument();
    await userEvent.hover(dashes[0]);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Couldn't load run metrics",
    );
  });

  it("treats a linked project missing from the answer as a failure for that row only", async () => {
    axios.get.mockResolvedValue(
      ok(runSummaries([runSummary(PROJECT_A, "24h")])),
    );
    renderDeployments(<DeploymentsListPage />, {
      api: apiWith(
        deployment("dep-a", "alpha", linked(PROJECT_A)),
        deployment("dep-b", "beta", linked(PROJECT_B)),
      ),
    });
    const rows = await screen.findAllByTestId("deployment-row");
    await within(rows[0]).findByText("128");
    expect(within(rows[1]).getAllByLabelText(RUN_METRICS_ERROR)).toHaveLength(
      4,
    );
    expect(within(rows[1]).getByText("beta")).toBeInTheDocument();
  });

  it("reads no runs as 0 and 0 with dashes for the rest", async () => {
    axios.get.mockResolvedValue(
      ok(runSummaries([emptyRunSummary(PROJECT_EMPTY, "24h")])),
    );
    renderDeployments(<DeploymentsListPage />, {
      api: apiWith(deployment("dep-e", "empty", linked(PROJECT_EMPTY))),
    });
    const row = await screen.findByTestId("deployment-row");
    await waitFor(() => expect(within(row).getAllByText("0")).toHaveLength(2));
    expect(within(row).getAllByText("—").length).toBeGreaterThanOrEqual(2);
    expect(row).not.toHaveTextContent("NaN");
    expect(row).not.toHaveTextContent("$0.00");
  });

  it("makes one batch call with sorted, de-duplicated project ids", async () => {
    axios.get.mockResolvedValue(
      ok(
        runSummaries([
          runSummary(PROJECT_A, "24h"),
          runSummary(PROJECT_B, "24h"),
        ]),
      ),
    );
    renderDeployments(<DeploymentsListPage />, {
      api: apiWith(
        deployment("dep-1", "one", linked(PROJECT_B)),
        deployment("dep-2", "two", linked(PROJECT_A)),
        deployment("dep-3", "three", linked(PROJECT_B)),
        deployment("dep-4", "four", { link: "off", projectId: null }),
      ),
    });
    await waitFor(() => expect(screen.getAllByText("128")).toHaveLength(3));
    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(axios.get).toHaveBeenCalledWith("/tracer/project/run-summary/", {
      params: { project_ids: `${PROJECT_A},${PROJECT_B}`, window: "24h" },
    });
  });
});

const UNSAFE = "connect ECONNREFUSED 10.0.0.4:8000";

describe("Deployments list Observe link states", () => {
  it("shows the run metrics for a linked deployment", async () => {
    axios.get.mockResolvedValue(
      ok(runSummaries([runSummary(PROJECT_A, "24h")])),
    );
    renderDeployments(<DeploymentsListPage />, {
      api: apiWith(deployment("dep-a", "alpha", observeLinked(PROJECT_A))),
    });
    const row = await screen.findByTestId("deployment-row");
    expect(await within(row).findByText("128")).toBeInTheDocument();
    expect(within(row).getByText("4 (3.1%)")).toBeInTheDocument();
    expect(within(row).queryByText("Not linked")).not.toBeInTheDocument();
    expect(
      within(row).queryByText("Linking to Observe…"),
    ).not.toBeInTheDocument();
  });

  it("says Linking to Observe… for a pending link, with no metric numbers and no request", async () => {
    renderDeployments(<DeploymentsListPage />, {
      api: apiWith(deployment("dep-p", "pending", observePending())),
    });
    const row = await screen.findByTestId("deployment-row");
    expect(within(row).getByText("Linking to Observe…")).toBeInTheDocument();
    expect(within(row).queryByText("0")).not.toBeInTheDocument();
    expect(within(row).queryByText("Not linked")).not.toBeInTheDocument();
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("says Traces aren't reaching Observe with the server's reason and a link to Overview for a failing link", async () => {
    renderDeployments(<DeploymentsListPage />, {
      api: apiWith(
        deployment(
          "dep-f",
          "failing",
          observeFailing(
            { message: "The Observe project was deleted." },
            PROJECT_B,
          ),
        ),
      ),
    });
    const row = await screen.findByTestId("deployment-row");
    expect(
      within(row).getByText("Traces aren't reaching Observe"),
    ).toBeInTheDocument();
    expect(
      within(row).getByText("The Observe project was deleted."),
    ).toBeInTheDocument();
    const link = within(row).getByRole("link", { name: "View on Overview" });
    expect(link).toHaveAttribute("href", "/dashboard/deployments/dep-f");
    expect(within(row).queryByText("0")).not.toBeInTheDocument();
    expect(axios.get).not.toHaveBeenCalled();
    await userEvent.click(link);
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/dashboard/deployments/dep-f",
    );
  });

  it("shows no reason for a failing link whose error is not safe to show", async () => {
    renderDeployments(<DeploymentsListPage />, {
      api: apiWith(
        deployment("dep-f", "failing", observeFailing({ message: UNSAFE })),
      ),
    });
    const row = await screen.findByTestId("deployment-row");
    expect(
      within(row).getByText("Traces aren't reaching Observe"),
    ).toBeInTheDocument();
    expect(row).not.toHaveTextContent("ECONNREFUSED");
    expect(row).not.toHaveTextContent("10.0.0.4");
    expect(
      within(row).getByRole("link", { name: "View on Overview" }),
    ).toBeInTheDocument();
  });

  it("shows no reason for a failing link without an error", async () => {
    renderDeployments(<DeploymentsListPage />, {
      api: apiWith(deployment("dep-f", "failing", observeFailing(null))),
    });
    const row = await screen.findByTestId("deployment-row");
    expect(
      within(row).getByText("Traces aren't reaching Observe"),
    ).toBeInTheDocument();
    expect(within(row).getAllByRole("link")).toHaveLength(2);
  });

  it("says Not linked for an off link, with no zero and no request", async () => {
    renderDeployments(<DeploymentsListPage />, {
      api: apiWith(deployment("dep-o", "off", observeOff())),
    });
    const row = await screen.findByTestId("deployment-row");
    expect(within(row).getByText("Not linked")).toBeInTheDocument();
    expect(within(row).queryByText("0")).not.toBeInTheDocument();
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("says Not linked for a deployment with no relay, with no zero and no request", async () => {
    renderDeployments(<DeploymentsListPage />, {
      api: apiWith(deployment("dep-z", "norelay", null)),
    });
    const row = await screen.findByTestId("deployment-row");
    expect(within(row).getByText("Not linked")).toBeInTheDocument();
    expect(within(row).queryByText("0")).not.toBeInTheDocument();
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("requests summaries for linked project ids only", async () => {
    axios.get.mockResolvedValue(
      ok(runSummaries([runSummary(PROJECT_A, "24h")])),
    );
    renderDeployments(<DeploymentsListPage />, {
      api: apiWith(
        deployment("dep-1", "one", observeLinked(PROJECT_A)),
        deployment("dep-2", "two", observeFailing(null, PROJECT_B)),
        deployment("dep-3", "three", observePending()),
        deployment("dep-4", "four", observeOff()),
        deployment("dep-5", "five", null),
      ),
    });
    const rows = await screen.findAllByTestId("deployment-row");
    await within(rows[0]).findByText("128");
    expect(rows).toHaveLength(5);
    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(axios.get).toHaveBeenCalledWith("/tracer/project/run-summary/", {
      params: { project_ids: PROJECT_A, window: "24h" },
    });
    expect(
      within(rows[1]).getByText("Traces aren't reaching Observe"),
    ).toBeInTheDocument();
    expect(
      within(rows[2]).getByText("Linking to Observe…"),
    ).toBeInTheDocument();
    expect(within(rows[3]).getByText("Not linked")).toBeInTheDocument();
    expect(within(rows[4]).getByText("Not linked")).toBeInTheDocument();
  });
});

describe("Deployments list Observe link states on a phone", () => {
  let restore;
  beforeEach(() => {
    restore = narrow();
  });
  afterEach(() => restore());

  it("reads the same on a card: pending, failing with a safe reason and an Overview link, and not linked", async () => {
    renderDeployments(<DeploymentsListPage />, {
      api: apiWith(
        deployment("dep-p", "pending", observePending()),
        deployment(
          "dep-f",
          "failing",
          observeFailing({ message: "The Observe project was deleted." }),
        ),
        deployment("dep-o", "off", observeOff()),
        deployment("dep-z", "norelay", null),
      ),
    });
    const cards = await screen.findAllByTestId("deployment-row");
    expect(cards).toHaveLength(4);
    expect(
      within(cards[0]).getByText("Linking to Observe…"),
    ).toBeInTheDocument();
    expect(
      within(cards[1]).getByText("Traces aren't reaching Observe"),
    ).toBeInTheDocument();
    expect(
      within(cards[1]).getByText("The Observe project was deleted."),
    ).toBeInTheDocument();
    expect(
      within(cards[1]).getByRole("link", { name: "View on Overview" }),
    ).toHaveAttribute("href", "/dashboard/deployments/dep-f");
    expect(within(cards[2]).getByText("Not linked")).toBeInTheDocument();
    expect(within(cards[3]).getByText("Not linked")).toBeInTheDocument();
    for (const card of cards) {
      expect(within(card).queryByText("0")).not.toBeInTheDocument();
    }
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("shows no reason on a card for a failing link whose error is not safe to show", async () => {
    renderDeployments(<DeploymentsListPage />, {
      api: apiWith(
        deployment("dep-f", "failing", observeFailing({ message: UNSAFE })),
      ),
    });
    const card = await screen.findByTestId("deployment-row");
    expect(
      within(card).getByText("Traces aren't reaching Observe"),
    ).toBeInTheDocument();
    expect(card).not.toHaveTextContent("ECONNREFUSED");
  });
});

describe("Deployments list stopped status", () => {
  it("shows Stopped, not Unknown or Live, for a live deployment with a stopped record", async () => {
    renderDeployments(<DeploymentsListPage />, {
      api: apiWith(
        deployment(
          "dep-s",
          "paused",
          { link: "off", projectId: null },
          { stopped: STOPPED },
        ),
      ),
    });
    const row = await screen.findByTestId("deployment-row");
    const chip = within(row).getByTestId("deployment-status");
    expect(chip).toHaveTextContent(/^Stopped$/);
    expect(chip).toHaveAttribute("data-status", "live");
    expect(chip).toHaveAttribute("data-stopped", "true");
    expect(within(row).queryByText("Unknown")).not.toBeInTheDocument();
    expect(within(row).queryByText("Live")).not.toBeInTheDocument();
  });

  it("still shows Live for a live deployment whose stopped record is null", async () => {
    renderDeployments(<DeploymentsListPage />, {
      api: apiWith(
        deployment(
          "dep-l",
          "running",
          { link: "off", projectId: null },
          { stopped: null },
        ),
      ),
    });
    const row = await screen.findByTestId("deployment-row");
    expect(within(row).getByTestId("deployment-status")).toHaveTextContent(
      /^Running on this host$/,
    );
  });
});

describe("Deployments list stopped status on a phone", () => {
  let restore;
  beforeEach(() => {
    restore = narrow();
  });
  afterEach(() => restore());

  it("shows Stopped on the card of a live deployment with a stopped record", async () => {
    renderDeployments(<DeploymentsListPage />, {
      api: apiWith(
        deployment(
          "dep-s",
          "paused",
          { link: "off", projectId: null },
          { stopped: STOPPED },
        ),
      ),
    });
    const card = await screen.findByTestId("deployment-row");
    expect(within(card).getByTestId("deployment-status")).toHaveTextContent(
      /^Stopped$/,
    );
    expect(within(card).queryByText("Unknown")).not.toBeInTheDocument();
  });
});

describe("Deployments list run metrics on a phone", () => {
  let restore;
  beforeEach(() => {
    restore = narrow();
  });
  afterEach(() => restore());

  it("labels the four metrics of a linked deployment card", async () => {
    axios.get.mockResolvedValue(
      ok(runSummaries([runSummary(PROJECT_A, "24h")])),
    );
    renderDeployments(<DeploymentsListPage />, {
      api: apiWith(deployment("dep-a", "alpha", linked(PROJECT_A))),
    });
    const card = await screen.findByTestId("deployment-row");
    expect(await within(card).findByText("128")).toBeInTheDocument();
    for (const label of [
      "Runs (24 h)",
      "Errors (24 h)",
      "Estimated spend (24 h)",
      "Last run",
    ]) {
      expect(within(card).getByText(label)).toBeInTheDocument();
    }
    expect(within(card).getByText("4 (3.1%)")).toBeInTheDocument();
    expect(within(card).getByText("$1.23 est.")).toBeInTheDocument();
    expect(
      within(card).getByTitle("2026-11-30T03:52:00.000Z"),
    ).toHaveTextContent(/ ago$/);
  });

  it("shows Not linked on a card without a linked project, without opening the card", async () => {
    renderDeployments(<DeploymentsListPage />, {
      api: apiWith(
        deployment("dep-n", "nolink", { link: "off", projectId: null }),
      ),
    });
    const card = await screen.findByTestId("deployment-row");
    const link = within(card).getByRole("link", { name: "Not linked" });
    expect(link).toHaveAttribute("href", "/dashboard/deployments/dep-n");
    expect(within(card).queryByText("0")).not.toBeInTheDocument();
  });

  it("shows dashes with the reason on a card when the summaries fail", async () => {
    axios.get.mockRejectedValue(serverError());
    renderDeployments(<DeploymentsListPage />, {
      api: apiWith(deployment("dep-a", "alpha", linked(PROJECT_A))),
    });
    const card = await screen.findByTestId("deployment-row");
    const dashes = await within(card).findAllByLabelText(RUN_METRICS_ERROR);
    expect(dashes).toHaveLength(4);
    expect(within(card).getByText("alpha")).toBeInTheDocument();
    expect(within(card).getByText("Runs (24 h)")).toBeInTheDocument();
  });
});
