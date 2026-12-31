import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import {
  act,
  renderWithRouter,
  screen,
  waitFor,
  within,
  fireEvent,
} from "src/utils/test-utils";

import { DiffArrow, RunBadge } from "../compareCells";

const liveViewAllowed = vi.fn(() => false);
vi.mock("src/hooks/useCapabilities", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useFeatureAllowed: (feature) => ({
      allowed:
        feature === actual.CAPABILITY.SIMULATE_LIVE_VIEW
          ? liveViewAllowed()
          : false,
      isLoading: false,
      isError: false,
    }),
  };
});
vi.mock("src/utils/axios", () => ({ default: { get: vi.fn() } }));
vi.mock("src/api/simulate-environments/runs", async (importOriginal) => ({
  ...(await importOriginal()),
  useEnvironmentRuns: vi.fn(),
}));
vi.mock("src/api/simulate-environments/runDetail", async (importOriginal) => ({
  ...(await importOriginal()),
  useCallDetail: (id) => ({
    callDetail: { turns: [{ role: "agent", text: `Hello from ${id}` }] },
    isLoading: false,
  }),
}));
// A voice call's column reads the voice drawer's panels; here it only has to
// get the right call.
vi.mock("../CompareVoiceColumn", () => ({
  default: ({ callId }) => <p>{`Hello from ${callId}`}</p>,
}));
// The panel is the run detail's; here it only has to get the right fields.
const filterPanel = vi.fn();
vi.mock("src/components/filter-panel", () => ({
  FilterPanel: (props) => {
    filterPanel(props);
    return null;
  },
}));

// The chart's bars, as the score chart hands them over.
const bars = vi.fn();
vi.mock("../../detail/analytics/DashboardCharts", async (importOriginal) => ({
  ...(await importOriginal()),
  Bars: (props) => {
    bars(props);
    return null;
  },
}));

// Counts the table's renders through a cell only the table draws.
const statusCellRenders = vi.fn();
vi.mock("../compareCells", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    CompareStatusCell: (props) => {
      statusCellRenders();
      return actual.CompareStatusCell(props);
    },
  };
});

const { default: axios } = await import("src/utils/axios");
const { useEnvironmentRuns } = await import(
  "src/api/simulate-environments/runs"
);
const { compareRunsResponse, RUN, CALL } = await import(
  "src/api/simulate-environments/_fixtures/compareRuns"
);
const { RunCompare } = await import("../WorkspaceRunCompare");
const { AGENT_TYPES } = await import("src/sections/agents/constants");
const { histogramRows } = await import("../CompareScoreChart");

const env = { id: "env-1", name: "Refund Support" };
const ROUTE = `/dashboard/simulate/environments/env-1/compare?runs=${RUN.a},${RUN.b},${RUN.c}`;

let lastClient;
const lastParams = () => axios.get.mock.calls.at(-1)[1].params;

function renderCompare({
  response = compareRunsResponse(),
  route = ROUTE,
} = {}) {
  axios.get.mockResolvedValue({ data: response });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  lastClient = client;
  return renderWithRouter(
    <QueryClientProvider client={client}>
      <RunCompare env={env} envState={{}} />
    </QueryClientProvider>,
    { route },
  );
}

const loaded = () => screen.findAllByTestId("compare-run-pill");
// The group header rows, by their toggle button.
const groupToggles = (expanded = "") =>
  document.querySelectorAll(`tbody button[aria-expanded${expanded}]`);
const groupHeads = () => [...groupToggles()].map((b) => b.closest("tr"));

beforeEach(() => {
  liveViewAllowed.mockReturnValue(false);
  axios.get.mockReset();
  filterPanel.mockReset();
  bars.mockReset();
  statusCellRenders.mockReset();
  useEnvironmentRuns.mockReturnValue({
    runs: [
      {
        id: "exec-d",
        executionId: "exec-d",
        ordinal: 4,
        label: "Run 4",
        runState: "finished",
        passRate: 80,
      },
      {
        id: "exec-e",
        executionId: "exec-e",
        ordinal: 5,
        label: "Run 5",
        runState: "running",
      },
      {
        id: RUN.a,
        executionId: RUN.a,
        ordinal: 1,
        label: "Run 1",
        runState: "finished",
      },
    ],
    count: 3,
    isLoading: false,
  });
});

describe("RunCompare, runs on other versions", () => {
  it("says above the results which run's environment changed", async () => {
    renderCompare();
    const pills = await loaded();
    const notice = screen.getByTestId("compare-version-changes");
    expect(notice).toHaveTextContent("Run 3: environment v3 → v4.");
    expect(notice).not.toHaveTextContent("Run 2");
    const isBefore = (one, other) =>
      Boolean(
        one.compareDocumentPosition(other) & Node.DOCUMENT_POSITION_FOLLOWING,
      );
    expect(isBefore(pills[0], notice)).toBe(true);
    expect(isBefore(notice, screen.getByRole("table"))).toBe(true);
  });
});

describe("RunCompare, runs of a split", () => {
  it("names each run's lock and split, and warns when a run's split or versions differ from the baseline's", async () => {
    const response = compareRunsResponse();
    const lock = { id: "lock-1", label: "2026.11.1", locked: true };
    response.runs.forEach((run, i) => {
      run.execution.locked_version = lock;
      run.execution.split = i === 2 ? "train" : "test";
    });
    response.runs[2].comparability = {
      comparable: false,
      reasons: ["different_split"],
    };
    renderCompare({ response });
    const pills = await loaded();
    expect(pills[0]).toHaveTextContent("Lock 2026.11.1 · Test");
    expect(pills[2]).toHaveTextContent("Lock 2026.11.1 · Train");
    expect(screen.getByTestId("compare-not-comparable")).toHaveTextContent(
      "Run 3 ran other versions or another split than the baseline, so its results don't show better or worse.",
    );
  });

  it("says nothing about comparability when every run compares", async () => {
    renderCompare();
    await loaded();
    expect(screen.queryByTestId("compare-not-comparable")).toBeNull();
    // No run ran a split or a lock, so no pill carries a lock and split line.
    expect(screen.queryAllByTestId("run-pill-lock")).toHaveLength(0);
  });

  it("draws a flagged run's changes without better or worse", () => {
    renderWithRouter(
      <>
        <DiffArrow change={{ up: true, better: null, text: "500ms" }} />
        <DiffArrow change={{ up: true, better: false, text: "500ms" }} />
        <DiffArrow change={{ up: true, better: true, text: "500ms" }} />
      </>,
    );
    const [flagged, worse, better] = screen.getAllByTestId("diff-arrow");
    const colour = (el) => getComputedStyle(el).color;
    expect(flagged).toHaveTextContent("up 500ms");
    expect(flagged).not.toHaveTextContent(/better|worse/);
    expect(worse).toHaveTextContent("worse");
    // Grey: neither the worse red nor the better green.
    expect(colour(flagged)).not.toBe(colour(worse));
    expect(colour(flagged)).not.toBe(colour(better));
  });

  it("greys only a null verdict, never a change that leaves it out", () => {
    renderWithRouter(
      <>
        <DiffArrow change={{ up: true, better: null, text: "500ms" }} />
        <DiffArrow change={{ up: true, text: "500ms" }} />
      </>,
    );
    const [flagged, unstated] = screen.getAllByTestId("diff-arrow");
    const colour = (el) => getComputedStyle(el).color;
    expect(colour(unstated)).not.toBe(colour(flagged));
  });
});

describe("RunCompare", () => {
  it("asks for the URL's runs in order, grouped by use case", async () => {
    renderCompare();
    await loaded();
    expect(axios.get).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/compare-runs/",
      expect.anything(),
    );
    expect(lastParams()).toMatchObject({
      runs: `${RUN.a},${RUN.b},${RUN.c}`,
      page: 1,
      group_by: "goal",
      filters: "{}",
    });
  });

  it("shows one pill per run with its whole-run pass rate, the first as baseline", async () => {
    renderCompare();
    const pills = await loaded();
    expect(pills).toHaveLength(3);
    // The label reads agent, muted environment, then pass rate and counts.
    expect(pills[0]).toHaveTextContent(
      "Run 1 · agent v2 × environment v3 · 33% 1/3",
    );
    expect(within(pills[0]).getByText("× environment v3")).toBeInTheDocument();
    expect(within(pills[0]).getByText("baseline")).toBeInTheDocument();
    expect(pills[1]).toHaveTextContent(/ · 100% (\d+)\/\1$/);
    expect(within(pills[1]).queryByText("baseline")).toBeNull();
    expect(
      screen.getByText(/2 scenarios · 1 not in every run · 2 trials each$/),
    ).toBeInTheDocument();
  });

  it("removes a run while more than two remain", async () => {
    renderCompare();
    await loaded();
    fireEvent.click(screen.getByRole("button", { name: "Remove run 2" }));
    await waitFor(() => expect(lastParams().runs).toBe(`${RUN.a},${RUN.c}`));
  });

  it("makes a run the baseline by moving it first", async () => {
    renderCompare();
    await loaded();
    fireEvent.click(
      screen.getByRole("button", { name: "Make run 3 the baseline" }),
    );
    await waitFor(() =>
      expect(lastParams().runs).toBe(`${RUN.c},${RUN.a},${RUN.b}`),
    );
  });

  it("offers no remove with two runs", async () => {
    const response = compareRunsResponse();
    response.runs = response.runs.slice(0, 2);
    renderCompare({
      response,
      route: `${ROUTE.split("?")[0]}?runs=${RUN.a},${RUN.b}`,
    });
    await loaded();
    expect(screen.queryByRole("button", { name: /Remove run/ })).toBeNull();
  });

  it("adds a finished run not yet compared", async () => {
    renderCompare();
    await loaded();
    fireEvent.click(screen.getByRole("button", { name: "Add run" }));
    const menu = await screen.findByRole("menu");
    expect(within(menu).queryByText(/Run 5/)).toBeNull();
    expect(within(menu).queryByText(/Run 1/)).toBeNull();
    fireEvent.click(within(menu).getByText(/Run 4/));
    await waitFor(() =>
      expect(lastParams().runs).toBe(`${RUN.a},${RUN.b},${RUN.c},exec-d`),
    );
  });

  it("offers no second remove while the comparison left with two runs loads", async () => {
    renderCompare();
    await loaded();
    axios.get.mockReturnValue(new Promise(() => {}));
    fireEvent.click(screen.getByRole("button", { name: "Remove run 2" }));
    await waitFor(() => expect(lastParams().runs).toBe(`${RUN.a},${RUN.c}`));

    // The previous comparison stays on screen, its header and body alike.
    expect(screen.getAllByTestId("compare-run-pill")).toHaveLength(3);
    expect(
      screen.getByText(/2 scenarios · 1 not in every run · 2 trials each$/),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Remove run/ })).toBeNull();
  });

  it("offers no Add run once eight runs are compared", async () => {
    const ids = Array.from({ length: 8 }, (_, i) => `run-${i}`);
    renderCompare({ route: `${ROUTE.split("?")[0]}?runs=${ids.join(",")}` });
    await loaded();
    expect(screen.getByRole("button", { name: "Add run" })).toBeDisabled();
  });

  it("asks for the URL's runs once each, at most eight", async () => {
    const ids = Array.from({ length: 9 }, (_, i) => `run-${i}`);
    renderCompare({
      route: `${ROUTE.split("?")[0]}?runs=${ids[0]},${ids.join(",")}`,
    });
    await loaded();
    expect(lastParams().runs).toBe(ids.slice(0, 8).join(","));
  });

  it("keeps a loaded comparison on screen when a refetch fails", async () => {
    renderCompare();
    await loaded();
    axios.get.mockRejectedValue({ statusCode: 403, message: "Forbidden" });
    await lastClient.invalidateQueries();

    await waitFor(() =>
      expect(lastClient.getQueryCache().getAll()[0].state.status).toBe("error"),
    );
    expect(screen.queryByText("Couldn't compare these runs")).toBeNull();
    expect(screen.getAllByTestId("compare-run-pill")).toHaveLength(3);
    expect(
      screen.getAllByText("Routine refund · Trial 1")[0],
    ).toBeInTheDocument();
  });

  it("feeds the Filter panel the run detail's fields from the facets", async () => {
    renderCompare();
    await loaded();
    const { filterFields } = filterPanel.mock.calls.at(-1)[0];
    // The Scenarios tab's fields; Task has no values here, so it is left out.
    expect(filterFields.map((f) => f.value)).toEqual([
      "scenario",
      "goal",
      "situation",
      "persona",
      "age",
      "attack",
      "subGoal",
      "status",
    ]);
    const byValue = Object.fromEntries(filterFields.map((f) => [f.value, f]));
    expect(byValue.goal.choices).toEqual([
      "Refund a double charge",
      "Escalate to a human",
    ]);
    expect(byValue.subGoal.choices).toEqual([
      "identity_verified",
      "refund_created",
    ]);
    expect(byValue.persona).toMatchObject({
      label: "Name",
      choices: ["Elena Vargas", "Arjun Mehta"],
    });
    // Coverage and sub-goal values read as the Scenarios tab names them.
    expect(byValue.subGoal.choiceLabels).toMatchObject({
      identity_verified: "Identity verified",
    });
    expect(byValue.attack.choiceLabels).toBe(byValue.subGoal.choiceLabels);
    expect(byValue.persona.choiceLabels).toBeUndefined();
  });

  it("sends an applied filter as the server's filter", async () => {
    renderCompare();
    await loaded();
    filterPanel.mock.calls
      .at(-1)[0]
      .onApply([{ field: "subGoal", value: ["refund_created"] }]);
    await waitFor(() =>
      expect(lastParams().filters).toBe('{"sub_goal":["refund_created"]}'),
    );
  });

  it("sends what the panel applies, from Basic or Query alike: is, is not, text and several fields", async () => {
    renderCompare();
    await loaded();
    // Both tabs hand back the same shape; "is not" arrives as `<field>_not`.
    filterPanel.mock.calls.at(-1)[0].onApply({
      goal: ["Refund a double charge"],
      persona_not: ["Arjun Mehta"],
      scenario: ["refund"],
      status: ["failed", "error"],
    });
    await waitFor(() =>
      expect(JSON.parse(lastParams().filters)).toEqual({
        goal: ["Refund a double charge"],
        persona_not: ["Arjun Mehta"],
        scenario: ["refund"],
        status: ["failed", "error"],
      }),
    );

    expect(
      screen.getByRole("button", { name: /Filter · 5/ }),
    ).toBeInTheDocument();

    // Clearing the panel drops every filter (the unfiltered page is cached).
    filterPanel.mock.calls.at(-1)[0].onApply(null);
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: /Filter · / })).toBeNull(),
    );
  });

  it("asks the server for each grouping the picker offers", async () => {
    renderCompare();
    await loaded();
    for (const [label, groupBy] of [
      ["Status", "status"],
      ["Task", "task"],
    ]) {
      fireEvent.click(screen.getByRole("button", { name: /Group by/ }));
      fireEvent.click(await screen.findByRole("menuitem", { name: label }));
      await waitFor(() => expect(lastParams().group_by).toBe(groupBy));
    }
    fireEvent.click(screen.getByRole("button", { name: /Group by/ }));
    fireEvent.click(
      await screen.findByRole("menuitem", { name: "No grouping" }),
    );
    await waitFor(() => expect(lastParams()).not.toHaveProperty("group_by"));
  });

  it("filters by scenario result from the chips once the server counts scenarios", async () => {
    const response = compareRunsResponse();
    response.scenario_status_counts = {
      all: 3,
      passed: 1,
      flaky: 1,
      failed: 1,
      running: 0,
      not_scored: 0,
    };
    renderCompare({ response });
    await loaded();
    const flaky = screen.getByRole("button", { name: "Flaky" });
    expect(within(flaky).getByText("1")).toBeInTheDocument();

    fireEvent.click(flaky);
    await waitFor(() =>
      expect(lastParams().filters).toBe('{"scenario_result":["flaky"]}'),
    );
    expect(flaky).toHaveAttribute("aria-pressed", "true");
    // The chip and the panel's Scenario result field are one filter.
    expect(filterPanel.mock.lastCall[0].currentFilters).toEqual({
      scenario_result: ["flaky"],
    });
    expect(
      filterPanel.mock.lastCall[0].filterFields.map((f) => f.value),
    ).toContain("scenario_result");
    // All drops it again (the unfiltered page is cached).
    fireEvent.click(screen.getByRole("button", { name: "All" }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "All" })).toHaveAttribute(
        "aria-pressed",
        "true",
      ),
    );
  });

  it("goes back to the first page on a new grouping", async () => {
    const response = compareRunsResponse();
    response.total_pages = 3;
    renderCompare({ response });
    await loaded();
    fireEvent.click(screen.getByRole("button", { name: "Go to page 2" }));
    await waitFor(() => expect(lastParams().page).toBe(2));

    fireEvent.click(screen.getByRole("button", { name: /Group by/ }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Status" }));
    await waitFor(() =>
      expect(lastParams()).toMatchObject({ page: 1, group_by: "status" }),
    );
  });

  const toPage2 = async () => {
    fireEvent.click(screen.getByRole("button", { name: "Go to page 2" }));
    await waitFor(() => expect(lastParams().page).toBe(2));
  };
  const pagedResponse = () => {
    const response = compareRunsResponse();
    response.total_pages = 3;
    return response;
  };

  it("goes back to the first page on an applied filter", async () => {
    renderCompare({ response: pagedResponse() });
    await loaded();
    await toPage2();

    filterPanel.mock.calls
      .at(-1)[0]
      .onApply([{ field: "subGoal", value: ["refund_created"] }]);

    await waitFor(() =>
      expect(lastParams()).toMatchObject({
        filters: '{"sub_goal":["refund_created"]}',
        page: 1,
      }),
    );
  });

  it("goes back to the first page on a status chip", async () => {
    renderCompare({ response: pagedResponse() });
    await loaded();
    await toPage2();

    fireEvent.click(screen.getByRole("button", { name: "Failed" }));

    await waitFor(() =>
      expect(lastParams()).toMatchObject({
        filters: '{"status":["failed"]}',
        page: 1,
      }),
    );
  });

  it("leaves the table alone when the runs list polls", async () => {
    const { rerender } = renderCompare();
    await loaded();
    await waitFor(() => expect(statusCellRenders).toHaveBeenCalled());
    const before = statusCellRenders.mock.calls.length;
    // Each poll hands back new run objects.
    const polled = useEnvironmentRuns().runs.map((run) => ({ ...run }));
    useEnvironmentRuns.mockReturnValue({ runs: polled, count: 3 });

    rerender(
      <QueryClientProvider client={lastClient}>
        <RunCompare env={env} envState={{}} />
      </QueryClientProvider>,
    );

    expect(screen.getAllByTestId("compare-run-pill")).toHaveLength(3);
    expect(statusCellRenders.mock.calls.length).toBe(before);
  });

  it("shows the scenario, each run, then the picked run's figures", async () => {
    renderCompare();
    await loaded();
    const heads = (await screen.findAllByRole("columnheader")).map(
      (th) => th.textContent,
    );
    expect(heads).toEqual([
      "Scenario",
      "Run 1",
      "Run 2",
      "Run 3",
      "CSAT",
      "Turns",
      "Latency",
      "Tokens",
      "Refund correctness",
      "Tone",
    ]);
  });

  it("names each row once with its persona, and Not run for a run that skipped it", async () => {
    renderCompare();
    await loaded();
    // A row per refund trial, each named with its trial; run 3 played neither.
    expect(screen.getAllByText("Impatient caller")).toHaveLength(2);
    expect(screen.getAllByText("Not run")).toHaveLength(2);
    expect(screen.getByText("Routine refund · Trial 1")).toBeInTheDocument();
    expect(screen.getByText("Routine refund · Trial 2")).toBeInTheDocument();
  });

  it("lists a call's sub-goals on hover of its count", async () => {
    renderCompare();
    await loaded();
    fireEvent.mouseOver(screen.getAllByText("1/2 sub-goals")[0]);
    const tip = await screen.findByRole("tooltip");
    expect(within(tip).getByText("refund_created")).toBeInTheDocument();
    // Each verdict is named, as on the run detail.
    expect(
      within(tip).getByRole("img", { name: "Passed" }),
    ).toBeInTheDocument();
    expect(
      within(tip).getByRole("img", { name: "Failed" }),
    ).toBeInTheDocument();
  });

  it("shows group headers with each run's pass rate", async () => {
    renderCompare();
    await loaded();
    const [head] = groupHeads();
    expect(
      within(head).getByText("Refund a double charge"),
    ).toBeInTheDocument();
    expect(within(head).getByText("50%")).toBeInTheDocument();
    expect(within(head).getAllByText("100%").length).toBeGreaterThan(0);
  });

  it("hides the voice-only columns for chat calls of runs with no agent type", async () => {
    const response = compareRunsResponse();
    response.runs.forEach((run) => {
      run.execution.agent_type = null;
    });
    response.rows.forEach((row) =>
      Object.values(row.calls).forEach((calls) =>
        calls.forEach((call) => {
          call.modality = AGENT_TYPES.CHAT;
        }),
      ),
    );
    renderCompare({ response });
    await loaded();
    const heads = screen
      .getAllByRole("columnheader")
      .map((th) => th.textContent);
    expect(heads).toContain("Latency");
    expect(heads).not.toContain("Stop latency");
    expect(heads).not.toContain("AI interruptions");
  });

  it("shows the picked run's changes against the baseline, and what the baseline was with Show diff", async () => {
    renderCompare();
    await loaded();
    // Run 2 is picked first: its trial 1 is faster than the baseline's, said
    // in words for a screen reader.
    expect(screen.getByText("down 50ms, better")).toBeInTheDocument();
    expect(screen.queryByText("was Failed")).toBeNull();

    fireEvent.click(screen.getByRole("checkbox", { name: "Show diff" }));

    // Run 2's trial 2 passed where the baseline's trial 2 failed.
    expect(screen.getAllByText("was Failed").length).toBeGreaterThan(0);
  });

  it("opens a row's calls side by side, one run per column", async () => {
    renderCompare();
    await loaded();
    fireEvent.click(screen.getAllByText("Routine refund · Trial 1")[0]);
    expect(
      await screen.findByText(`Hello from ${CALL.aRefund1}`),
    ).toBeInTheDocument();
    expect(screen.getByText(`Hello from ${CALL.bRefund1}`)).toBeInTheDocument();
    // Only the row's trial loads; run 3 did not play the row.
    expect(screen.queryByText(`Hello from ${CALL.aRefund2}`)).toBeNull();
    expect(screen.getAllByRole("button", { name: "Open call" })).toHaveLength(
      2,
    );
  });

  it("brings the row's drawer back when its call is closed", async () => {
    renderCompare();
    await loaded();
    fireEvent.click(screen.getAllByText("Routine refund · Trial 1")[0]);
    await screen.findByText(`Hello from ${CALL.aRefund1}`);

    fireEvent.click(screen.getAllByRole("button", { name: "Open call" })[0]);
    await waitFor(() =>
      expect(screen.queryByText(/Comparing \d runs/)).toBeNull(),
    );
    fireEvent.keyDown(await screen.findByText("Couldn’t load this call."), {
      key: "Escape",
    });

    expect(await screen.findByText(/Comparing \d runs/)).toBeInTheDocument();
  });

  it("folds and unfolds a group from the keyboard", async () => {
    const user = userEvent.setup();
    renderCompare();
    await loaded();
    const head = screen.getByRole("button", {
      name: /^Refund a double charge/,
      expanded: true,
    });
    head.focus();

    await user.keyboard("{Enter}");
    expect(head).toHaveAttribute("aria-expanded", "false");
    await user.keyboard(" ");
    expect(head).toHaveAttribute("aria-expanded", "true");
  });

  it("opens a row's calls from the keyboard by its named button", async () => {
    const user = userEvent.setup();
    renderCompare();
    await loaded();
    // Rows are plain rows; the lead cell's button is the control.
    document
      .querySelectorAll("tbody tr")
      .forEach((tr) => expect(tr).not.toHaveAttribute("tabindex"));
    const open = screen.getByRole("button", {
      name: "Open calls for Routine refund · Trial 1",
    });
    open.focus();

    await user.keyboard("{Enter}");

    expect(
      await screen.findByText(`Hello from ${CALL.aRefund1}`),
    ).toBeInTheDocument();
  });

  it("leaves a key on a control inside the row to that control", async () => {
    const user = userEvent.setup();
    renderCompare();
    await loaded();
    // The refund row's first line: the baseline's call met 1 of 2 sub-goals.
    const [count] = screen.getAllByText("1/2 sub-goals");
    count.focus();

    await user.keyboard("{Enter}");

    expect(screen.queryByText(`Hello from ${CALL.aRefund1}`)).toBeNull();
    expect(screen.queryByText(/Comparing \d runs/)).toBeNull();
  });

  it("marks an edited scenario once and names the runs that played it", async () => {
    const response = compareRunsResponse();
    // Even when sent, the baseline is what the others are compared against.
    response.rows[2].edited_run_ids = [RUN.a, RUN.b, RUN.c];
    renderCompare({ response });
    await loaded();
    const [chip] = screen.getAllByText("Edited");
    expect(screen.getAllByText("Edited")).toHaveLength(1);
    const cell = chip.closest("td");
    expect(cell).toHaveClass("compare-lead");
    expect(
      within(cell).getByText("Runs 2 and 3 played the edited version"),
    ).toBeInTheDocument();
    // The chip's tooltip trigger is not inside the row's button.
    expect(chip.closest("button")).toBeNull();

    fireEvent.mouseOver(chip);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Runs 2 and 3 played the edited version",
    );
  });

  it("names the one run that played an edited scenario", async () => {
    const response = compareRunsResponse();
    response.rows[2].edited_run_ids = [RUN.c];
    renderCompare({ response });
    await loaded();
    expect(
      screen.getByText("Run 3 played the edited version"),
    ).toBeInTheDocument();
  });

  it("marks a scenario it can't verify and names those runs", async () => {
    const response = compareRunsResponse();
    response.rows[2].unverified_run_ids = [RUN.b, RUN.c];
    renderCompare({ response });
    await loaded();
    const chip = screen.getByText("Can't verify");
    const cell = chip.closest("td");
    expect(cell).toHaveClass("compare-lead");
    expect(
      within(cell).getByText(
        "Can't check Runs 2 and 3 against the baseline's scenario version",
      ),
    ).toBeInTheDocument();
    expect(chip.closest("button")).toBeNull();

    fireEvent.mouseOver(chip);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "we can't tell whether it played the same scenario",
    );
  });

  it("shows no can't-verify mark when every run can be checked", async () => {
    renderCompare();
    await loaded();
    expect(screen.queryByText("Can't verify")).toBeNull();
  });

  it("keeps the open row's drawer when a refetch drops the row", async () => {
    renderCompare();
    await loaded();
    fireEvent.click(screen.getAllByText("Routine refund · Trial 1")[0]);
    expect(
      await screen.findByText(`Hello from ${CALL.aRefund1}`),
    ).toBeInTheDocument();

    // A poll moved the refund rows off this page.
    const moved = compareRunsResponse();
    moved.rows = moved.rows.slice(2);
    moved.groups = moved.groups.slice(1);
    axios.get.mockResolvedValue({ data: moved });
    await lastClient.refetchQueries();
    await waitFor(() => expect(groupToggles('="true"')).toHaveLength(1));

    expect(screen.getByText(`Hello from ${CALL.aRefund1}`)).toBeInTheDocument();
  });

  it("counts a group's scenarios on every page, not only this one", async () => {
    renderCompare();
    await loaded();
    const [head] = groupHeads();
    expect(within(head).getByText("3")).toBeInTheDocument();
  });

  it("keeps the rows on screen while a new grouping loads", async () => {
    renderCompare();
    await loaded();
    const ungrouped = compareRunsResponse();
    ungrouped.groups = [];
    axios.get.mockResolvedValueOnce({ data: ungrouped });
    fireEvent.click(screen.getByRole("button", { name: /Group by/ }));
    fireEvent.click(
      await screen.findByRole("menuitem", { name: "No grouping" }),
    );
    await waitFor(() => expect(lastParams()).not.toHaveProperty("group_by"));
    await waitFor(() => expect(groupToggles()).toHaveLength(0));

    axios.get.mockReturnValueOnce(new Promise(() => {}));
    fireEvent.click(screen.getByRole("button", { name: /Group by/ }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Status" }));

    await waitFor(() => expect(lastParams().group_by).toBe("status"));
    expect(
      screen.getAllByText("Routine refund · Trial 1")[0],
    ).toBeInTheDocument();
  });

  it("filters by status from the chips, counted over every run", async () => {
    renderCompare();
    await loaded();
    // 1 + 3 + 1 passed across the three runs.
    const passed = screen.getByRole("button", { name: "Passed" });
    expect(within(passed).getByText("5")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Failed" }));

    await waitFor(() =>
      expect(lastParams().filters).toBe('{"status":["failed"]}'),
    );
  });

  it("names a refused run and offers to drop it", async () => {
    axios.get.mockReset();
    axios.get.mockRejectedValue({
      statusCode: 400,
      error: "comparison_run_failed",
      message: "This run failed before its calls were graded",
      execution_id: RUN.a,
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    renderWithRouter(
      <QueryClientProvider client={client}>
        <RunCompare env={env} envState={{}} />
      </QueryClientProvider>,
      { route: ROUTE },
    );

    expect(
      await screen.findByText("Run 1 can't be compared"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("This run failed before its calls were graded"),
    ).toBeInTheDocument();
    expect(screen.getAllByTestId("compare-run-pill")).toHaveLength(3);

    axios.get.mockResolvedValue({ data: compareRunsResponse() });
    fireEvent.click(screen.getByText("Remove run 1"));

    await waitFor(() => expect(lastParams().runs).toBe(`${RUN.b},${RUN.c}`));
  });

  const unfinished = {
    statusCode: 400,
    error: "comparison_run_unfinished",
    message: "Compare this run once it finishes",
    retryable: false,
    execution_id: RUN.b,
  };

  it("keeps the comparison and says why when a run is graded again", async () => {
    renderCompare();
    await loaded();
    expect(screen.queryByTestId("compare-waiting-for-run")).toBeNull();

    axios.get.mockRejectedValue(unfinished);
    await lastClient.refetchQueries();
    expect(
      await screen.findByTestId("compare-waiting-for-run"),
    ).toHaveTextContent("Run 2 is being graded again");
    expect(screen.queryByText("Run 2 can't be compared")).toBeNull();

    axios.get.mockResolvedValue({ data: compareRunsResponse() });
    await lastClient.refetchQueries();
    await waitFor(() =>
      expect(screen.queryByTestId("compare-waiting-for-run")).toBeNull(),
    );
  });

  it("opens the comparison once the run it waits for is done", async () => {
    axios.get.mockReset();
    axios.get.mockRejectedValueOnce(unfinished);
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    renderWithRouter(
      <QueryClientProvider client={client}>
        <RunCompare env={env} envState={{}} />
      </QueryClientProvider>,
      { route: ROUTE },
    );
    const refusal = "Compare this run once it finishes";
    expect(await screen.findByText(refusal)).toBeInTheDocument();

    let answer;
    axios.get.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    );
    client.refetchQueries();
    await waitFor(() => expect(answer).toBeDefined());
    // Not a skeleton every few seconds: the refusal stays while it asks.
    expect(screen.getByText(refusal)).toBeInTheDocument();

    answer({ data: compareRunsResponse() });
    await waitFor(() => expect(screen.queryByText(refusal)).toBeNull());
    expect(await loaded()).toHaveLength(3);
    expect(groupHeads().length).toBeGreaterThan(0);
  });

  it("never shows the earlier comparison in place of a refused one", async () => {
    const refusal = "Compare this run once it finishes";
    renderCompare();
    await loaded();
    axios.get.mockRejectedValue(unfinished);
    fireEvent.click(screen.getByRole("button", { name: /Group by/ }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Status" }));
    expect(await screen.findByText(refusal)).toBeInTheDocument();
    expect(groupToggles()).toHaveLength(0);

    const answers = [];
    axios.get.mockImplementation(
      () => new Promise((resolve) => answers.push(resolve)),
    );
    // Only the refused question: the earlier one is no longer on screen.
    lastClient.refetchQueries({ type: "active" });
    await waitFor(() => expect(answers).toHaveLength(1));
    // Time for the page to draw the state of a query that is asking.
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    expect(screen.getByText(refusal)).toBeInTheDocument();
    expect(groupToggles()).toHaveLength(0);

    answers[0]({ data: compareRunsResponse() });
    await waitFor(() => expect(screen.queryByText(refusal)).toBeNull());
    expect(groupHeads().length).toBeGreaterThan(0);
  });

  it("keeps the earlier rows, not an earlier refusal, while a new question loads", async () => {
    renderCompare();
    await loaded();
    axios.get.mockRejectedValue(unfinished);
    await lastClient.refetchQueries();
    await screen.findByTestId("compare-waiting-for-run");

    axios.get.mockReturnValue(new Promise(() => {}));
    fireEvent.click(screen.getByRole("button", { name: /Group by/ }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Status" }));
    await waitFor(() => expect(lastParams().group_by).toBe("status"));
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));

    expect(screen.queryByText("Run 2 can't be compared")).toBeNull();
    expect(
      screen.getAllByText("Routine refund · Trial 1")[0],
    ).toBeInTheDocument();
  });

  const plotted = () => bars.mock.calls.at(-1)[0].rows;

  it("charts the first evaluation that has scores", async () => {
    const response = compareRunsResponse();
    // The server sends every catalog eval's bands, empty when none scored.
    response.runs.forEach((run) => {
      run.histograms["eval-1"] = Array(10).fill(0);
    });
    renderCompare({ response });
    await loaded();

    // Refund correctness has no scores, so Tone is charted.
    expect(plotted()[5]).toMatchObject({ [RUN.a]: 1, [RUN.b]: 0, [RUN.c]: 0 });
    expect(plotted()[9]).toMatchObject({ [RUN.a]: 1, [RUN.b]: 2, [RUN.c]: 1 });
  });

  it("charts sub-goal scores after evaluations", async () => {
    const response = compareRunsResponse();
    response.evaluation_columns = [
      ...response.evaluation_columns,
      { id: "goal-1", name: "Identity verified", kind: "sub_goal" },
    ];
    response.runs.forEach((run) => {
      run.histograms = {
        "eval-1": Array(10).fill(0),
        "eval-2": Array(10).fill(0),
        "goal-1": [0, 0, 0, 0, 0, 0, 0, 0, 0, 2],
      };
    });
    renderCompare({ response });
    await loaded();

    expect(screen.queryByText("No evaluation scores in these runs")).toBeNull();
    expect(plotted()[9]).toMatchObject({ [RUN.a]: 2, [RUN.b]: 2, [RUN.c]: 2 });
    expect(
      screen.getByRole("combobox", { name: "Evaluation" }),
    ).toHaveTextContent("Identity verified");
  });

  it("charts the evaluation picked", async () => {
    renderCompare();
    await loaded();
    expect(plotted()[0]).toMatchObject({ [RUN.a]: 1 });

    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Evaluation" }));
    fireEvent.click(await screen.findByRole("option", { name: "Tone" }));

    await waitFor(() => expect(plotted()[0][RUN.a]).toBe(0));
    expect(plotted()[8]).toMatchObject({ [RUN.a]: 0, [RUN.b]: 1, [RUN.c]: 0 });
  });

  it("colours runs by their rank by run number, so no two share a colour", async () => {
    const response = compareRunsResponse();
    // Runs 1 and 9 would wrap to the same colour by number alone.
    response.runs[1].execution.ordinal = 9;
    renderCompare({ response });
    await loaded();

    const { series } = bars.mock.calls.at(-1)[0];
    const ordinals = series.map((one) => Number(one.label.split(" · ")[0]));
    const ranked = [...ordinals].sort((a, b) => a - b);
    // A new baseline moves a run, not its colour.
    expect(series.map((one) => one.colorIndex)).toEqual(
      ordinals.map((n) => ranked.indexOf(n)),
    );
    expect(new Set(series.map((one) => one.colorIndex)).size).toBe(3);
  });

  it("moves to the last page when a refetch leaves fewer pages", async () => {
    const paged = compareRunsResponse();
    paged.total_pages = 3;
    renderCompare({ response: paged });
    await loaded();
    const shrunk = compareRunsResponse();
    Object.assign(shrunk, { rows: [], groups: [], page: 3, total_pages: 2 });
    axios.get.mockResolvedValue({ data: shrunk });

    fireEvent.click(screen.getByRole("button", { name: "Go to page 3" }));

    await waitFor(() => expect(lastParams().page).toBe(3));
    await waitFor(() => expect(lastParams().page).toBe(2));
  });

  it("shows a run's untagged call beside the row's trial", async () => {
    const response = compareRunsResponse();
    const [first] = response.rows[0].calls[RUN.a];
    response.rows[0].calls[RUN.a] = [{ ...first, trial_index: null }];
    renderCompare({ response });
    await loaded();
    fireEvent.click(screen.getAllByText("Routine refund · Trial 1")[0]);

    // The untagged baseline call stands in for the row's trial.
    expect(
      await screen.findByText(`Hello from ${CALL.aRefund1}`),
    ).toBeInTheDocument();
    expect(screen.getByText(`Hello from ${CALL.bRefund1}`)).toBeInTheDocument();
  });

  it("shows resolved human scenario titles in Compare when simulate.liveView is enabled", async () => {
    liveViewAllowed.mockReturnValue(true);
    const response = compareRunsResponse();
    response.rows[0].calls[RUN.a][0].attempt_number = 2;
    renderCompare({ response });
    await loaded();

    expect(
      screen.getAllByText("Routine refund · Trial 1")[0],
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", {
        name: "Open calls for Routine refund · Trial 1",
      }),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("refund-double-charge · Trial 1"),
    ).not.toBeInTheDocument();
  });

  it("asks for two runs when the URL has fewer", () => {
    renderCompare({ route: `${ROUTE.split("?")[0]}?runs=${RUN.a}` });
    expect(
      screen.getByText("Pick at least 2 finished runs to compare"),
    ).toBeInTheDocument();
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("names check runs by their check label while normal runs keep Run N", async () => {
    const response = compareRunsResponse();
    response.runs[1].execution.ordinal = null;
    response.runs[1].execution.fix_run = { id: "fix-1", label: "c2-target" };
    response.runs[2].execution.ordinal = null;
    response.runs[2].execution.fix_run = { id: "fix-1", label: "" };
    renderCompare({ response });
    const pills = await loaded();

    expect(pills[0]).toHaveTextContent(
      "Run 1 · agent v2 × environment v3 · 33% 1/3",
    );
    expect(pills[1]).toHaveTextContent(
      "Check run c2-target · agent v3 × environment v3",
    );
    expect(pills[2]).toHaveTextContent(
      "Check run check · agent v3 × environment v4",
    );
    expect(
      screen.getByRole("button", {
        name: "Make check run c2-target the baseline",
      }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Remove check run c2-target" }),
    ).toBeInTheDocument();

    const heads = screen
      .getAllByRole("columnheader")
      .map((th) => th.textContent);
    expect(heads).toContain("Run 1");
    expect(heads).toContain("Check run c2-target");
    expect(heads).toContain("Check run check");

    const { series } = bars.mock.calls.at(-1)[0];
    expect(series[0].label).toMatch(/^1 · /);
    expect(series[1].label).toMatch(/^Check run c2-target · /);
    expect(series[2].label).toMatch(/^Check run check · /);
  });

  it("supports a check run as the baseline and shows C on RunBadge when ordinal is null", async () => {
    const response = compareRunsResponse();
    response.runs = response.runs.slice(0, 2);
    response.runs[0].execution.ordinal = null;
    response.runs[0].execution.fix_run = { id: "fix-1", label: "c2-target" };
    renderCompare({
      response,
      route: `${ROUTE.split("?")[0]}?runs=${RUN.a},${RUN.b}`,
    });
    const pills = await loaded();

    expect(pills[0]).toHaveTextContent("Check run c2-target");
    expect(within(pills[0]).getByText("baseline")).toBeInTheDocument();
    expect(
      screen.getByText(/3 changed vs Check run c2-target/),
    ).toBeInTheDocument();

    renderWithRouter(<RunBadge ordinal={null} colorIndex={0} />);
    expect(screen.getByText("C")).toBeInTheDocument();
  });

  it("lets figure cells expand past fixed metric widths on long latency deltas without overlapping turns", async () => {
    const response = compareRunsResponse();
    response.rows[0].calls[RUN.b][0] = {
      ...response.rows[0].calls[RUN.b][0],
      turn_count: 14,
      latency_ms: 21783,
      diff: {
        ...response.rows[0].calls[RUN.b][0].diff,
        measures: {
          ...response.rows[0].calls[RUN.b][0].diff.measures,
          latency: { up: true, better: false, change: 13318 },
        },
      },
    };
    renderCompare({ response });
    await loaded();

    const latencyCell = screen.getByText("21,783ms").closest("td");
    const turnsCell = latencyCell.previousElementSibling;

    expect(latencyCell).toHaveTextContent("21,783ms");
    expect(latencyCell).toHaveTextContent("▲13,318ms");
    expect(turnsCell).toHaveTextContent("14");

    const latencyStyle = window.getComputedStyle(latencyCell);
    const turnsStyle = window.getComputedStyle(turnsCell);
    expect(latencyStyle.width).toBe("auto");
    expect(latencyStyle.maxWidth).toBe("none");
    expect(latencyStyle.minWidth).toBe("96px");
    expect(latencyStyle.whiteSpace).toBe("nowrap");
    expect(turnsStyle.width).toBe("auto");
    expect(turnsStyle.maxWidth).toBe("none");
    expect(turnsStyle.minWidth).toBe("92px");
  });
});

describe("histogramRows", () => {
  it("is ten bands, each with every run's count under its id", () => {
    const rows = histogramRows(
      [
        { id: "a", histograms: { tone: [1, 0, 0, 0, 0, 2, 0, 0, 0, 3] } },
        { id: "b", histograms: {} },
      ],
      "tone",
    );

    expect(rows).toHaveLength(10);
    expect(rows[0]).toEqual({ label: "0–10%", a: 1, b: 0 });
    expect(rows[5]).toEqual({ label: "50–60%", a: 2, b: 0 });
    expect(rows[9]).toEqual({ label: "90–100%", a: 3, b: 0 });
  });
});
