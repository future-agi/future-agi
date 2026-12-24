// Dataset Experiments tab: the footer's refreshed time waits for the
// numbers, a failed read says so with Retry, every row shows its checkbox
// with a toolbar Compare, a row carries Open and its ⋯ only, the group row
// names its experiment, and the phone cards keep each run's number.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import LeaderboardFooter from "../LeaderboardFooter";
import { LeaderboardGridWithLoadingLine } from "../numbersLoading";
import ExperimentRunCards from "../ExperimentRunCards";
import ExperimentNameCell from "../ExperimentNameCell";
import NameCellWithActions from "../RowHoverActions";
import CompareWithPicker from "../CompareWithPicker";
import { CompareRunsButton } from "../LeaderboardToolbarMenus";
import { openRowUrl } from "../leaderboardModel";
import gridSource from "../LeaderboardGrid.jsx?raw";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/RecordRuns/NotRecordedLink", () => ({
  default: () => null,
}));
vi.mock("src/sections/experiment-detail/iterate/useQuickTests", () => ({
  default: () => ({ data: [] }),
  QUICK_TESTS_PARAM: "quick",
}));
vi.mock("src/sections/common/RunSources/SourceLogo", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Tags/ExperimentTagChips", () => ({
  default: () => null,
}));
vi.mock("../RunRowMenu", () => ({
  default: (params) => (
    <button type="button" aria-label={`${params.data?.label} actions`} />
  ),
}));
vi.mock("../LeaderboardCells", () => ({
  IterationNameCell: () => <span>run name</span>,
}));

const DATASET_ID = "7f3c0a11-0000-4000-8000-0000000000f2";

const run = (n, extra = {}) => ({
  run_id: `run-${n}`,
  dataset_id: DATASET_ID,
  experiment_id: "exp-1",
  experiment_name: "nightly sweep",
  ordinal: n,
  label: `#${n}`,
  name: `#${n}`,
  status: "completed",
  kind: "execution",
  config: { kind: "upload" },
  success_rate: { passed: 3, total: 4 },
  progress: { done: 4, total: 4 },
  metrics: { cost_usd: 0.4, latency_p50_s: 1.5, aggregates: {} },
  ...extra,
});

const uploaded = run(12, {
  run_id: "a0000000-0000-4000-8000-000000000103",
  experiment_id: null,
  experiment_name: null,
  name: "SDK upload",
  target_type: "external",
  task_kind: "external",
  config: { kind: "code" },
  success_rate: { passed: 4, total: 4 },
});

const wrap = (ui) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={createTheme()}>
        <MemoryRouter>{ui}</MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
};

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("footer refreshed time", () => {
  const view = () => {
    const runs = [run(1)];
    return {
      datasetId: DATASET_ID,
      runs,
      allRuns: runs,
      isFiltered: false,
      baselineRun: null,
      query: { dataUpdatedAt: Date.now() - 5_000, refetch: vi.fn() },
    };
  };

  it("shows no refreshed time while the numbers are still loading", () => {
    wrap(<LeaderboardFooter view={view()} numbersReady={false} />);
    const footer = screen.getByTestId("leaderboard-footer");
    expect(footer).toHaveTextContent("1 run · 1 experiment");
    expect(footer.textContent).not.toMatch(/Refreshed|just now|·\s*$/);
    expect(screen.queryByTestId("live-pill")).toBeNull();
  });

  it.each([
    ["only such runs", [uploaded], "1 run"],
    ["an experiment beside them", [run(1), uploaded], "2 runs · 1 experiment"],
  ])("counts no experiment for runs without one: %s", (_label, runs, text) => {
    const all = { ...view(), runs, allRuns: runs };
    wrap(<LeaderboardFooter view={all} numbersReady={false} />);
    expect(screen.getByText(text)).toBeInTheDocument();
  });

  it("shows the refreshed time once the numbers are in", () => {
    wrap(<LeaderboardFooter view={view()} numbersReady />);
    expect(screen.getByTestId("live-pill")).toHaveTextContent(/^Refreshed /);
  });
});

describe("numbers that fail to load", () => {
  it("say so above the table, with Retry, in the loading line's slot", () => {
    const onRetry = vi.fn();
    wrap(
      <LeaderboardGridWithLoadingLine loading={false} error onRetry={onRetry}>
        <div data-testid="grid" />
      </LeaderboardGridWithLoadingLine>,
    );
    const slot = screen.getByTestId("lb-loading-slot");
    const alert = within(slot).getByRole("alert");
    expect(alert).toHaveTextContent("Couldn't load some run numbers.");
    expect(screen.queryByText("Loading runs…")).toBeNull();
    fireEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
    expect(slot.nextElementSibling).toBe(screen.getByTestId("grid"));
  });

  it("say Retrying… on a turned-off button while the read runs again", () => {
    wrap(
      <LeaderboardGridWithLoadingLine
        loading={false}
        error
        onRetry={vi.fn()}
        retrying
      >
        <div />
      </LeaderboardGridWithLoadingLine>,
    );
    const button = within(screen.getByRole("alert")).getByRole("button");
    expect(button).toHaveTextContent("Retrying…");
    expect(button).toBeDisabled();
  });

  it("show Loading runs… and no error while the first read is out", () => {
    wrap(
      <LeaderboardGridWithLoadingLine loading error={false}>
        <div />
      </LeaderboardGridWithLoadingLine>,
    );
    expect(screen.getByText("Loading runs…")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("say so above the phone cards too, with Retry", () => {
    const retry = vi.fn();
    wrap(
      <ExperimentRunCards
        runs={[run(1)]}
        context={{ numbers: { loading: false, matrixError: true, retry } }}
        onOpenRow={vi.fn()}
      />,
    );
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("Couldn't load some run numbers.");
    fireEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(retry).toHaveBeenCalledTimes(1);
  });
});

describe("phone run cards", () => {
  it("offers Open on every run card and sends a standalone upload to its own page", () => {
    const onOpenRow = vi.fn();
    const linked = run(1);
    wrap(
      <ExperimentRunCards runs={[uploaded, linked]} onOpenRow={onOpenRow} />,
    );
    const [standalone, linkedCard] = screen.getAllByTestId(
      "experiment-run-card",
    );
    expect(
      within(standalone).queryByText("No linked experiment"),
    ).not.toBeInTheDocument();
    fireEvent.click(within(standalone).getByRole("button", { name: "Open" }));
    expect(onOpenRow).toHaveBeenLastCalledWith(uploaded);
    expect(openRowUrl(DATASET_ID, uploaded)).toBe(
      `/dashboard/develop/${DATASET_ID}?tab=experiments&run=${uploaded.run_id}`,
    );
    expect(document.body.innerHTML).not.toContain("/experiment/null");
    fireEvent.click(within(linkedCard).getByRole("button", { name: "Open" }));
    expect(onOpenRow).toHaveBeenCalledTimes(2);
    expect(onOpenRow).toHaveBeenLastCalledWith(linked);
  });

  it("lead each card with the run's number, before its name", () => {
    wrap(<ExperimentRunCards runs={[run(1), run(2)]} onOpenRow={vi.fn()} />);
    const cards = screen.getAllByTestId("experiment-run-card");
    cards.forEach((card, i) => {
      const number = within(card).getByTestId("run-card-number");
      expect(number).toHaveTextContent(`#${i + 1}`);
      const name = within(card).getByText("nightly sweep");
      expect(
        number.compareDocumentPosition(name) & Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
    });
  });
});

describe("row selection and Compare", () => {
  it("draws every row's checkbox, not only the hovered row's", () => {
    expect(gridSource).not.toMatch(/useHoverSelection|hover\.className/);
  });

  it("the toolbar Compare acts on the selected runs", () => {
    const onClick = vi.fn();
    wrap(
      <CompareRunsButton count={2} onClick={onClick} tip="Compare #1, #2" />,
    );
    const button = screen.getByRole("button", {
      name: "Compare 2 selected runs",
    });
    expect(button).toHaveTextContent("Compare 2");
    expect(button).toBeEnabled();
    fireEvent.click(button);
    expect(onClick).toHaveBeenCalledTimes(1);
  });

  it("the toolbar Compare is off, with its reason, when nothing can be compared", () => {
    wrap(
      <CompareRunsButton
        count={0}
        onClick={vi.fn()}
        disabledReason="Select two or more runs to compare them"
      />,
    );
    const button = screen.getByRole("button", { name: "Compare runs" });
    expect(button).toBeDisabled();
    expect(button).toHaveTextContent("Compare");
  });
});

describe("a run row's own controls", () => {
  const RUNS = [run(1, { label: "#1A" }), run(2, { label: "#1B" })];
  const context = {
    datasetId: DATASET_ID,
    pinnedRunId: null,
    baselineRun: null,
    canEdit: true,
    navigate: vi.fn(),
    pinBaseline: vi.fn(),
    allRuns: RUNS,
    runsPerExperiment: { "exp-1": 2 },
  };

  it("links the standalone upload name to the run's own page, not an experiment", () => {
    wrap(
      <ExperimentNameCell
        node={{}}
        data={uploaded}
        context={{ ...context, visibleByExperiment: {} }}
      />,
    );
    expect(screen.getByText("SDK upload")).toBeVisible();
    const link = screen.getByRole("link", { name: /SDK upload/ });
    expect(link).toHaveAttribute(
      "href",
      `/dashboard/develop/${DATASET_ID}?tab=experiments&run=${uploaded.run_id}`,
    );
    expect(link.getAttribute("href")).not.toContain("/experiment/null");
  });

  it("are Open and the ⋯ menu, nothing more", () => {
    wrap(<NameCellWithActions node={{}} data={RUNS[0]} context={context} />);
    const actions = screen.getByTestId("lb-row-actions");
    // The tooltip names the link (`Open #1A's results`); it reads Open.
    expect(
      within(actions).getByRole("link", { name: "Open #1A's results" }),
    ).toHaveTextContent(/^Open$/);
    expect(
      within(actions)
        .getAllByRole("button")
        .map((b) => b.getAttribute("aria-label")),
    ).toEqual(["#1A actions"]);
    expect(screen.queryByText("Side by side")).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Compare #1A with another run" }),
    ).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Pin #1A as baseline" }),
    ).toBeNull();
  });

  it("the ⋯ menu's Compare with another run opens the run list in place", () => {
    const anchor = document.createElement("div");
    document.body.appendChild(anchor);
    const onClose = vi.fn();
    wrap(
      <CompareWithPicker
        run={RUNS[0]}
        runs={RUNS}
        onPick={vi.fn()}
        anchorEl={anchor}
        onClose={onClose}
      />,
    );
    expect(
      screen.queryByRole("button", { name: "Compare #1A with another run" }),
    ).toBeNull();
    expect(screen.getByText("Compare #1A with…")).toBeInTheDocument();
    anchor.remove();
  });
});

describe("experiment group row", () => {
  const renderGroup = (runs) =>
    wrap(
      <ExperimentNameCell
        node={{ group: true, allLeafChildren: runs.map((data) => ({ data })) }}
        context={{
          group: "experiment",
          datasetId: DATASET_ID,
          allRuns: runs,
          q: "",
          latestExperimentId: null,
          baselineRun: null,
        }}
      />,
    );

  it("names the experiment its runs belong to", () => {
    renderGroup([run(1), run(2)]);
    const kind = screen.getByTestId("lb-group-kind");
    expect(kind).toHaveTextContent("Experiment");
    const name = screen.getByText("nightly sweep");
    expect(
      kind.compareDocumentPosition(name) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(screen.getByText("2 runs")).toBeInTheDocument();
  });

  it("still names the group when the experiment has a blank name", () => {
    renderGroup([
      run(1, { experiment_name: "" }),
      run(2, { experiment_name: "" }),
    ]);
    expect(screen.getByText("Unnamed experiment")).toBeInTheDocument();
  });

  it("does not call the runs of no experiment an experiment", () => {
    renderGroup([uploaded]);
    expect(screen.getByText("No experiment")).toBeInTheDocument();
    expect(screen.queryByText("Unnamed experiment")).toBeNull();
    expect(screen.queryByTestId("lb-group-kind")).toBeNull();
  });
});
