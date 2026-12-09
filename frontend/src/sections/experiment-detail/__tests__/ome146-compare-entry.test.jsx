import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { SnackbarProvider } from "notistack";
import { BrowserRouter, Route, Routes, useLocation } from "react-router-dom";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import TaskCompareWorkspace from "src/sections/task-compare/TaskCompareWorkspace";
import { MAX_LANES } from "src/sections/task-compare/workspaceModel";
import { palette } from "src/theme/palette";
import { endpoints } from "src/utils/axios";
import { handleError } from "src/utils/queryErrorHandler";
import { afterEach, expect, it, onTestFinished, vi } from "vitest";
import CompareWrapperView from "../CompareWrapperView";

const { get, enqueueSnackbar } = vi.hoisted(() => ({
  get: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get },
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar,
}));

const DATASET = "01310000-0000-4000-8000-000000000001";
const ROW = "01310000-0000-4000-8000-000000000002";
const DATASET_TITLE =
  "The imported renewal records dataset with external reference aed72ee71aab9e90845c38887ec3e0b5b30";
const SOURCE_REF =
  "sdk-session-with-a-source-identifier-that-overflows-a-thin-column-with-no-natural-breaks";
const RUNS = ["First", "Second", "Third"].map((name, i) => ({
  run_id: `01310000-0000-4000-8000-00000000001${i}`,
  label: `#${i + 1}`,
  name: `${name} SDK experiment that independently verifies the complete international customer support policy`,
  kind: "sdk",
  status: "Completed",
  comparison_group: "same-plan",
  trials: 2,
}));
const [BASELINE, CANDIDATE, THIRD] = RUNS.map((run) => run.run_id);
const ROOT = `/dashboard/develop/${DATASET}/compare`;
const ANALYSIS = endpoints.develop.datasetRuns.analysis(DATASET);
const theme = createTheme({ palette: palette("light") });
const reply = (result) => ({ data: { status: true, result } });
const taskGets = () =>
  get.mock.calls
    .filter(([url]) => url.endsWith("/task-compare/"))
    .map(([, { params }]) => params);

function LocationProbe() {
  const { pathname, search } = useLocation();
  return (
    <div hidden data-testid="location">
      {pathname}
      {search}
    </div>
  );
}
const location = () =>
  new URL(screen.getByTestId("location").textContent, "http://localhost");
let client;

function mount({
  width = 390,
  tab = "summary",
  solo = false,
  classic = false,
  noCandidate = false,
  scored = false,
} = {}) {
  vi.stubGlobal("innerWidth", width);
  vi.spyOn(window, "matchMedia").mockImplementation((media) => ({
    media,
    matches: [...media.matchAll(/\((min|max)-width:\s*([\d.]+)px\)/g)].every(
      ([, bound, px]) => (bound === "min" ? width >= +px : width <= +px),
    ),
    addListener() {},
    removeListener() {},
    addEventListener() {},
    removeEventListener() {},
  }));
  // MUI Popover uses this anchor's geometry; jsdom has no measured bounds.
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(
    () => ({
      x: 8,
      y: 20,
      top: 20,
      bottom: 64,
      left: 8,
      right: 88,
      width: 80,
      height: 44,
    }),
  );
  const runs = solo ? RUNS.slice(0, 1) : RUNS;
  const ids = runs.map((run) => run.run_id);
  const cells = Object.fromEntries(
    RUNS.map(({ run_id }) => [
      run_id,
      { trials: [1, "infra"], trial_numbers: [1, 2] },
    ]),
  );
  const unavailable = { state: "unavailable", reason: "No examples in view." };
  const row = {
    row_id: ROW,
    id: ROW,
    n: 1,
    label: "Task 1",
    title: "Delivery instructions",
    source: { ref: SOURCE_REF },
    checks: [],
    cells,
  };
  get.mockImplementation(async (url, { params = {} } = {}) => {
    if (url === ANALYSIS) {
      const baseline =
        params.baseline === "none" || solo ? null : params.baseline ?? BASELINE;
      const candidate =
        baseline && !noCandidate ? params.cand ?? CANDIDATE : null;
      return reply({
        dataset_id: DATASET,
        running: false,
        runs: runs.map((run) => ({
          ...run,
          dataset_id: DATASET,
          dataset_version_id: ROW,
          experiment_id: null,
          task_kind: "graph",
          planned_trials: scored ? 1 : 0,
          recorded_trials: scored ? 1 : 0,
          missing_trials: 0,
        })),
        baseline_run_id: baseline,
        baseline_label: baseline
          ? RUNS.find((run) => run.run_id === baseline)?.label ?? null
          : null,
        candidate_run_id: candidate,
        examples_in_view: scored ? 1 : 0,
        examples_total: scored ? 1 : 0,
        scope: { complete: true, population: "full_filtered_plan" },
        metrics: scored
          ? [
              {
                family: "eval",
                key: "eval:resolution",
                name: "Resolution",
                aggregation: "assessed_trial_mean",
                denominator_unit: "example_trial",
                higher_is_better: true,
                pass_threshold: null,
                per_run: runs.map(({ run_id }) => ({
                  run_id,
                  value: 1,
                  n: 1,
                  expected_n: 1,
                  missing_n: 0,
                  unavailable_reason: null,
                  evaluator_version_id: null,
                  ci95: null,
                  score_status_counts: { assessed: 1 },
                })),
                vs_baseline: !baseline
                  ? []
                  : runs
                      .filter(({ run_id }) => run_id !== baseline)
                      .map(({ run_id }) => ({
                        run_id,
                        baseline_run_id: baseline,
                        delta: 0,
                        n: 1,
                        expected_n: 1,
                        ci95: null,
                        p_value: null,
                        significant: null,
                        availability: { state: "available", reason: null },
                      })),
              },
            ]
          : [],
        verdicts: [],
        default_evals: [],
        breakdown_options: [],
        observed_failures: null,
        preference: null,
        human: null,
        agent: null,
        worklist: null,
        breakdown: null,
        pattern: null,
        root_causes: null,
        availability: Object.fromEntries(
          [
            "uncertainty",
            "candidate",
            "root_causes",
            "ops",
            "actions",
            "preference",
            "human",
            "agent",
            "worklist",
            "breakdown",
          ].map((key) => [key, unavailable]),
        ),
      });
    }
    if (url === endpoints.develop.getDatasetList())
      return reply({
        datasets: [{ dataset_id: DATASET, name: DATASET_TITLE }],
      });
    if (url === endpoints.develop.datasetRuns.list(DATASET))
      return reply({
        results: runs,
        count: runs.length,
        offset: 0,
        has_more: false,
      });
    if (url === endpoints.develop.datasetRuns.results(DATASET)) {
      const rows = params.shape === "matrix" && tab === "tasks" ? [row] : [];
      return reply({
        rows,
        total: rows.length,
        pagination: { page: 0, has_more: false },
        scope: { complete: true },
        summary: { runs, metrics: [], examples_total: rows.length },
      });
    }
    if (url === endpoints.develop.r3.taskCompare(DATASET))
      return reply({
        row,
        lanes: params.runs.split(",").flatMap((id) => {
          const run = runs.find((entry) => entry.run_id === id);
          return run
            ? [
                {
                  ...run,
                  ran_row: true,
                  selected_trial: 1,
                  trials: [
                    {
                      trial: 1,
                      outcome: "pass",
                      final_answer: "Delivery answer",
                    },
                  ],
                },
              ]
            : [];
        }),
      });
    if (url.endsWith("/task-compare/review/")) return reply({ rows: {} });
    if (url === endpoints.develop.getDatasetColumns(DATASET))
      return reply({ columns: [] });
    if (
      url === endpoints.develop.getJsonColumnSchema(DATASET) ||
      url === endpoints.develop.w5.bestOf(DATASET)
    )
      return reply({});
    if (url === endpoints.gateway.capabilities)
      return { data: { features: {} } };
    if (url === "/model-hub/annotation-queues/")
      return { data: { results: [] } };
    if (
      url === endpoints.develop.r3.savedViews ||
      url === endpoints.develop.datasetRuns.resultReviews(DATASET)
    )
      return reply({ results: [] });
    throw new Error(`Unexpected GET: ${url}`);
  });
  client = new QueryClient({
    queryCache: new QueryCache({ onError: handleError }),
    defaultOptions: {
      queries: {
        staleTime: 5000,
        gcTime: 60000,
        refetchOnWindowFocus: true,
        refetchOnMount: true,
        refetchOnReconnect: true,
        retry: 1,
      },
    },
  });
  const search = new URLSearchParams({
    runs: classic
      ? `legacy:${BASELINE},legacy:${CANDIDATE}`
      : tab === "tasks"
        ? ids.slice(0, 2).join(",")
        : ids.join(","),
    ...(tab === "tasks"
      ? { row: ROW, rail: "all" }
      : {
          baseline: classic ? `legacy:${BASELINE}` : solo ? "none" : BASELINE,
          ...(!solo && { cand: CANDIDATE }),
        }),
    from: `/dashboard/develop/${DATASET}?tab=experiments`,
  });
  window.history.replaceState(null, "", `${ROOT}/${tab}?${search}`);
  render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={client}>
        <AuthContext.Provider
          value={{ user: { name: "Reviewer" }, role: "viewer" }}
        >
          <SnackbarProvider>
            <BrowserRouter>
              <Routes>
                {tab === "tasks" ? (
                  <Route
                    path="/dashboard/develop/:dataset/compare/tasks"
                    element={<TaskCompareWorkspace datasetId={DATASET} />}
                  />
                ) : (
                  ["summary", "data"].map((page) => (
                    <Route
                      key={page}
                      path={`/dashboard/develop/:dataset/compare/${page}`}
                      element={<CompareWrapperView tab={page} />}
                    />
                  ))
                )}
              </Routes>
              <LocationProbe />
            </BrowserRouter>
          </SnackbarProvider>
        </AuthContext.Provider>
      </QueryClientProvider>
    </ThemeProvider>,
  );
  return { search, ids };
}

afterEach(() => {
  cleanup();
  client?.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  window.localStorage.clear();
  window.history.replaceState(null, "", "/");
  get.mockReset();
  enqueueSnackbar.mockReset();
});

it.each([360, 390])(
  "contains the native tab strip and dataset heading at %i px",
  async (width) => {
    const { search } = mount({ width });
    const user = userEvent.setup();
    const heading = screen.getByTestId("compare-heading-row");
    const link = await within(heading).findByRole("link", {
      name: DATASET_TITLE,
    });
    expect(getComputedStyle(link).overflowWrap).toBe("anywhere");
    expect(
      getComputedStyle(heading).paddingInlineStart ||
        getComputedStyle(heading).paddingLeft,
    ).toBe("16px");
    // L-56: the pair controls keep their run number on their own row.
    const pair = await within(heading).findByRole("button", {
      name: /^Baseline #1\b/,
    });
    expect(pair).toHaveTextContent("#1");
    expect(getComputedStyle(pair.parentElement).flexBasis).toBe("100%");
    expect(getComputedStyle(pair).minHeight).toBe("44px");
    const tabs = screen.getByRole("tablist");
    const items = within(tabs).getAllByRole("tab");
    expect(items.map((tab) => tab.textContent)).toEqual([
      "Data",
      "Matrix",
      "Paths",
      "Summary",
    ]);
    expect(getComputedStyle(tabs).gridTemplateColumns).toBe(
      "repeat(4, minmax(0, 1fr))",
    );
    // jsdom resolves Emotion's later-inserted MUI rules before the more
    // specific host rule; verify the scoped declarations selected in a browser.
    const rules = [...document.styleSheets].flatMap((sheet) => [
      ...sheet.cssRules,
    ]);
    items.forEach((tab) => {
      const track = rules.find(
        (rule) =>
          rule.selectorText?.includes(".MuiTabs-flexContainer .MuiTab-root") &&
          rule.style.getPropertyValue("min-height") === "44px" &&
          tab.matches(rule.selectorText),
      );
      expect(track?.style.getPropertyValue("min-width")).toBe("44px");
      const icon = tab.querySelector(".MuiTab-iconWrapper");
      expect(
        rules.some(
          (rule) =>
            rule.selectorText?.includes(".MuiTab-iconWrapper") &&
            rule.style.display === "none" &&
            icon.matches(rule.selectorText),
        ),
      ).toBe(true);
    });
    act(() => items[3].focus());
    await user.keyboard("{Home}{Enter}");
    expect(location().pathname).toBe(`${ROOT}/data`);
    expect(location().search).toBe(`?${search}`);
    expect(
      within(screen.getByTestId("compare-heading-row")).getByRole("link", {
        name: DATASET_TITLE,
      }),
    ).toBeVisible();
    fireEvent.click(screen.getByRole("tab", { name: "Summary" }));
    expect(location().pathname).toBe(`${ROOT}/summary`);
    expect(location().search).toBe(`?${search}`);
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  },
);

it.each([360, 390])(
  "wraps closed selections and open Summary options with keyboard recovery at %i px",
  async (width) => {
    const { search } = mount({ width });
    const user = userEvent.setup();
    const compared = await screen.findByRole("region", {
      name: "Runs compared",
    });
    const baseline = within(compared).getByRole("combobox", {
      name: "Analysis baseline",
    });
    const candidate = within(compared).getByRole("combobox", {
      name: "Analysis candidate",
    });
    const expectName = (element, ix) => {
      const text = within(element).getByText(RUNS[ix].name, { exact: false });
      expect(getComputedStyle(text).overflowWrap).toBe("anywhere");
      const label = within(element).getByText(`(${RUNS[ix].label})`);
      expect(getComputedStyle(label).whiteSpace).toBe("nowrap");
    };
    expect(getComputedStyle(candidate).minHeight).toBe("44px");
    expectName(baseline, 0);
    expectName(candidate, 1);
    act(() => candidate.focus());
    await user.keyboard("{Enter}");
    const options = await screen.findByRole("listbox");
    const option = within(options).getByRole("option", {
      name: /Third SDK experiment/,
    });
    expect(getComputedStyle(option).minHeight).toBe("44px");
    expect(getComputedStyle(options.parentElement).maxWidth).toContain("32px");
    expectName(option, 2);
    await user.keyboard("{Escape}");
    await waitFor(() => expect(candidate).toHaveFocus());
    expect(location().search).toBe(`?${search}`);
    await user.keyboard("{Enter}{End}{Enter}");
    await waitFor(() =>
      expect(location().searchParams.get("cand")).toBe(THIRD),
    );
    const expected = new URLSearchParams(search);
    expected.set("cand", THIRD);
    expect(location().search).toBe(`?${expected}`);
    const baseAgain = await screen.findByRole("combobox", {
      name: "Analysis baseline",
    });
    act(() => baseAgain.focus());
    await user.keyboard("{Enter}{Home}{Enter}");
    await waitFor(() =>
      expect(location().searchParams.get("baseline")).toBe("none"),
    );
    await waitFor(() =>
      expect(
        screen.queryByRole("combobox", { name: "Analysis candidate" }),
      ).toBeNull(),
    );
    expect(
      screen.getByRole("combobox", { name: "Analysis baseline" }),
    ).toHaveTextContent("None — absolute values");
    expect(location().searchParams.get("runs")).toBe(search.get("runs"));
    expect(location().searchParams.get("from")).toBe(search.get("from"));
    expect(
      get.mock.calls.some(
        ([url, { params } = {}]) =>
          url === ANALYSIS &&
          params.include === "root_causes" &&
          params.baseline === "none" &&
          !params.cand,
      ),
    ).toBe(true);
    const none = screen.getByRole("combobox", { name: "Analysis baseline" });
    act(() => none.focus());
    await user.keyboard("{Enter}{ArrowDown}{Enter}");
    await waitFor(() =>
      expect(location().searchParams.get("baseline")).toBe(BASELINE),
    );
    expect(
      await screen.findByRole("combobox", { name: "Analysis candidate" }),
    ).toBeVisible();
  },
);

it("keeps Summary's no-candidate state without inventing a selection", async () => {
  mount({ width: 360, noCandidate: true });
  const compared = await screen.findByRole("region", { name: "Runs compared" });
  const candidate = within(compared).getByRole("combobox", {
    name: "Analysis candidate",
  });
  expect(candidate).not.toHaveTextContent(/SDK experiment/);
  expect(getComputedStyle(candidate).minHeight).toBe("44px");
});

it("does not mount the native tab strip for a Classic selection", async () => {
  const { search } = mount({ width: 360, classic: true });
  expect(await screen.findByText("Summary", { exact: true })).toBeVisible();
  expect(screen.queryByRole("tablist")).toBeNull();
  expect(location().search).toBe(`?${search}`);
  expect(get.mock.calls.filter(([url]) => url === ANALYSIS)).toHaveLength(0);
});

it("preserves the desktop tab treatment and native Summary input", async () => {
  mount({ width: 1440 });
  const summary = screen.getByRole("tab", { name: "Summary" });
  expect(
    getComputedStyle(summary.querySelector(".MuiTab-iconWrapper")).display,
  ).not.toBe("none");
  const compared = await screen.findByRole("region", { name: "Runs compared" });
  expect(
    within(compared).getByRole("combobox", { name: "Analysis baseline" })
      .tagName,
  ).toBe("SELECT");
});

it.each([360, 390])(
  "bounds the native Lanes paper and both SDK trial controls at %i px",
  async (width) => {
    const { ids } = mount({ width, tab: "tasks" });
    await screen.findByText("Delivery instructions");
    const opener = screen.getByRole("button", { name: "Lanes" });
    expect(getComputedStyle(opener).minHeight).toBe("44px");
    act(() => opener.focus());
    fireEvent.click(opener);
    const picker = await screen.findByRole("dialog", { name: "Lanes" });
    expect(getComputedStyle(picker).inlineSize).toContain("100vw - 32px");
    expect(getComputedStyle(picker).maxBlockSize).toContain("100dvh - 32px");
    expect(
      within(picker).getByText(`2 shown · up to ${MAX_LANES}`),
    ).toBeVisible();
    const sort = within(picker).getByRole("combobox", { name: "Sort lanes" });
    expect(sort).toHaveTextContent("Sort lanes: Matrix order");
    expect(getComputedStyle(sort).minHeight).toBe("44px");
    // The sort control is its own full row under the title and count, with
    // no sibling margin pushing its chevron past the paper.
    const sortRow = sort.closest(".MuiInputBase-root");
    expect(getComputedStyle(sortRow).flexBasis).toBe("100%");
    expect(["", "0px"]).toContain(getComputedStyle(sortRow).marginLeft);
    const done = within(picker).getByRole("button", { name: "Done" });
    expect(getComputedStyle(done).minHeight).toBe("44px");
    expect(done).not.toHaveClass("MuiButton-contained");
    for (const run of RUNS.slice(0, 2)) {
      const name = within(picker).getByText(run.name);
      expect(getComputedStyle(name).whiteSpace).toBe("normal");
      expect(getComputedStyle(name).overflowWrap).toBe("anywhere");
      const trials = within(picker).getByRole("button", {
        name: `Trials of ${run.label}`,
      });
      expect(getComputedStyle(trials).minWidth).toBe("44px");
      expect(getComputedStyle(trials).minHeight).toBe("44px");
      expect(["", "0px"]).toContain(getComputedStyle(trials).marginLeft);
      fireEvent.click(trials);
      expect(trials).toHaveAttribute("aria-expanded", "true");
    }
    expect(within(picker).getAllByText("Trial 2 · didn't run")).toHaveLength(2);
    const source = within(picker).getByText(`Production · ${SOURCE_REF}`);
    expect(getComputedStyle(source).overflowWrap).toBe("anywhere");
    const remaining = within(picker).getByRole("checkbox", { name: "Lane #1" });
    fireEvent.click(within(picker).getByRole("checkbox", { name: "Lane #2" }));
    expect(remaining).toBeDisabled();
    fireEvent.click(remaining);
    await waitFor(() =>
      expect(taskGets()).toEqual([
        { row: ROW, runs: ids.slice(0, 2).join(",") },
        { row: ROW, runs: ids[0] },
      ]),
    );
    fireEvent.keyDown(done, { key: "Escape" });
    await waitFor(() => expect(opener).toHaveFocus());
    expect(screen.queryByRole("dialog", { name: "Lanes" })).toBeNull();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  },
);

it("wraps the complete scored Summary names at the tablet breakpoint", async () => {
  mount({ width: 768, scored: true });
  const table = await screen.findByRole(
    "table",
    { name: "Values for Resolution" },
    { timeout: 8000 },
  );
  for (const run of RUNS) {
    const suffix = within(table).getByText(`(${run.label})`);
    expect(getComputedStyle(suffix).whiteSpace).toBe("nowrap");
    expect(getComputedStyle(suffix.parentElement).overflowWrap).toBe(
      "anywhere",
    );
  }
  expect(table.querySelector("col").style.width).toBe("41%");
});

it("keeps the desktop Lanes picker at its 380px width", async () => {
  // jsdom has no scrollIntoView; the desktop rail calls it on its focus row.
  Element.prototype.scrollIntoView = vi.fn();
  onTestFinished(() => delete Element.prototype.scrollIntoView);
  mount({ width: 1440, tab: "tasks" });
  await screen.findByText("Delivery instructions");
  fireEvent.click(screen.getByRole("button", { name: "Lanes" }));
  const sort = await screen.findByText("Sort lanes: Matrix order");
  const body = sort.closest("[data-lane-picker]");
  expect(getComputedStyle(body).width).toBe("380px");
  expect(within(body).queryByRole("button", { name: "Done" })).toBeNull();
  expect(screen.queryByRole("dialog", { name: "Lanes" })).toBeNull();
});
