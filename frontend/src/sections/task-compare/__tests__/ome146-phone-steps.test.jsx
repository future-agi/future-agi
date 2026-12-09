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
import { MemoryRouter, useLocation } from "react-router-dom";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { palette } from "src/theme/palette";
import { handleError } from "src/utils/queryErrorHandler";
import { afterEach, expect, it, vi } from "vitest";
import TaskCompareWorkspace from "../TaskCompareWorkspace";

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

const DATASET = "241c0000-0000-4000-8000-000000000001";
const ROWS = ["002", "003"].map((suffix, i) => ({
  row_id: `241c0000-0000-4000-8000-000000000${suffix}`,
  label: `T${i + 1}`,
  n: i + 1,
  title: i === 0 ? "Where is my parcel?" : "Exchange instructions",
  checks: [],
  cells: {},
}));
const NO_TRACE =
  "An upstream span was excluded by the recorded export policy; refer to the original execution for more information.";
const NOT_RUN =
  "This variant did not run on the recorded dataset snapshot because it was not scheduled.";
const RESOLUTION =
  "escalated_to_the_international_customer_support_team_for_review";
const theme = createTheme({ palette: palette("light") });
const reply = (result) => ({ data: { status: true, result } });
const taskRequests = () =>
  get.mock.calls
    .filter(([url]) => url === `/model-hub/datasets/${DATASET}/task-compare/`)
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

let client;
const observers = new Set();
function simulateResize(element) {
  act(() => {
    observers.forEach(({ targets, callback }) => {
      if (targets.has(element)) callback([{ target: element }]);
    });
  });
}

async function mount({
  width = 390,
  laneCount = 4,
  longStory = true,
  recorded = false,
  statuses = false,
  align,
  diffOnly = false,
  noSteps = false,
  sdkScores,
  missingSdkTrace = false,
  kind,
} = {}) {
  vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
    media: query,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    matches: [...query.matchAll(/\((min|max)-width:\s*([\d.]+)px\)/g)].every(
      ([, bound, px]) => (bound === "min" ? width >= +px : width <= +px),
    ),
  }));
  vi.stubGlobal(
    "ResizeObserver",
    class {
      constructor(callback) {
        this.callback = callback;
        this.targets = new Set();
      }

      observe(target) {
        this.targets.add(target);
        observers.add(this);
      }

      disconnect() {
        observers.delete(this);
      }
    },
  );
  // jsdom has no layout or native element scrolling.
  Object.defineProperty(HTMLElement.prototype, "scrollIntoView", {
    configurable: true,
    value: vi.fn(),
  });
  const runs = Array.from({ length: laneCount }, (_, i) => ({
    run_id:
      statuses && i === 1 && width < 421
        ? "session:recorded-production"
        : `241c0000-0000-4000-8000-00000000001${i}`,
    label: `#${i + 1}`,
    name:
      statuses && width === 768
        ? "A long SDK execution with its original identity"
        : longStory
          ? `Execution ${i + 1} using ${"the recorded package-routing process for customer support teams ".repeat(3).trim()}`
          : `Run ${i + 1}`,
    kind:
      kind ??
      (statuses && i === 1 && width < 421
        ? "production"
        : width === 768
          ? "sdk"
          : "execution"),
  }));
  const runIds = runs.map((r) => r.run_id).join(",");
  get.mockImplementation(async (url, { params } = {}) => {
    if (url.endsWith("/task-compare/review/")) return reply({ rows: {} });
    if (url.endsWith("/task-compare/"))
      return reply({
        row: ROWS.find((row) => row.row_id === params.row),
        lanes: runs.map((run, i) => {
          const traceId = `trace-${params.row}-${i}`;
          const spanId = `span-${i}`;
          const notRun = statuses && i === 2;
          const noTrace = statuses && (i === 0 || width === 768);
          const output =
            recorded && i === 1 ? "Delayed in transit" : "In transit";
          const value = sdkScores?.[i];
          const steps = [
            {
              n: 1,
              id: spanId,
              trace_id: traceId,
              type: "tool_call",
              name: "Track parcel",
              output,
            },
          ];
          const trial = {
            trial: 1,
            outcome: notRun ? "infra" : noTrace ? "unknown" : "pass",
            final_answer: output,
            ...(noTrace && { no_trace_reason: NO_TRACE }),
            steps: notRun || noTrace || noSteps ? [] : steps,
            ...(value != null && {
              outcome: "unknown",
              scores: {
                helpfulness: { value, passed: null, status: "assessed" },
              },
              checks: [{ key: "helpfulness", passed: null, score: value }],
              trace_id: i === 1 && missingSdkTrace ? null : traceId,
              steps:
                i === 1 && missingSdkTrace
                  ? []
                  : Array.from({ length: 5 }, (_, j) => ({
                      ...steps[0],
                      n: j + 1,
                      id: `${spanId}-${j}`,
                      name: `Parcel lookup ${j + 1}`,
                    })),
            }),
            ...(recorded && {
              trace_id: traceId,
              trace_spans: [
                {
                  id: spanId,
                  trace_id: traceId,
                  name: `Recorded lookup for lane ${i + 1}`,
                  observation_type: "tool",
                  start_time: "2026-01-01T00:00:01Z",
                  end_time: "2026-01-01T00:00:02Z",
                  output: `Recorded output for lane ${i + 1}`,
                },
              ],
            }),
          };
          return {
            ...run,
            ran_row: !notRun,
            ...(notRun && { not_run_reason: NOT_RUN }),
            ...(run.kind === "production" && {
              session: { resolution: RESOLUTION },
            }),
            selected_trial: 1,
            trials:
              (i === 0 && noTrace) || recorded
                ? [
                    trial,
                    {
                      ...trial,
                      trial: 2,
                      trace_id: recorded ? `${traceId}-second` : undefined,
                    },
                  ]
                : [trial],
          };
        }),
      });
    if (url.endsWith("/runs/"))
      return reply({
        results: runs,
        count: runs.length,
        offset: 0,
        has_more: false,
      });
    if (url.endsWith("/results/"))
      return reply({
        rows: ROWS,
        total: ROWS.length,
        pagination: { page: 0, has_more: false },
        scope: { complete: true },
      });
    if (url.endsWith("/results/analysis/")) return reply({ root_causes: [] });
    if (url.endsWith("/capabilities/")) return { data: { features: {} } };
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
  const path = `/dashboard/develop/${DATASET}/compare/tasks`;
  const search = new URLSearchParams({
    runs: runIds,
    row: ROWS[0].row_id,
    rail: "all",
    ...(align && { align }),
    ...(diffOnly && { diff: "1" }),
  });
  render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={client}>
        <AuthContext.Provider value={{ user: { name: "Reviewer" } }}>
          <SnackbarProvider>
            <MemoryRouter initialEntries={[`${path}?${search}`]}>
              <TaskCompareWorkspace datasetId={DATASET} />
              <LocationProbe />
            </MemoryRouter>
          </SnackbarProvider>
        </AuthContext.Provider>
      </QueryClientProvider>
    </ThemeProvider>,
  );
  await within(screen.getByRole("banner")).findByText(ROWS[0].title);
  await screen.findByRole("region", { name: "Summary" });
  return { path, runIds };
}

// jsdom has no line boxes: report a preview that its two lines clip.
function clipStoryPreview() {
  const preview = screen.getByTestId("tc-summary-sentence");
  Object.defineProperties(preview, {
    clientHeight: { configurable: true, value: 40 },
    scrollHeight: { configurable: true, value: 200 },
  });
  simulateResize(preview);
}

afterEach(() => {
  cleanup();
  client?.clear();
  window.localStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  delete HTMLElement.prototype.scrollIntoView;
  observers.clear();
  get.mockReset();
  enqueueSnackbar.mockReset();
});

it.each([360, 390])(
  "keeps the long story within its own scroll budget at %i px",
  async (width) => {
    const { runIds } = await mount({ width });
    const runs = screen.getByRole("region", { name: "Runs" });
    expect(runs).toHaveAttribute("tabindex", "0");
    expect(getComputedStyle(runs).overflowY).toBe("auto");
    clipStoryPreview();
    const disclosure = screen.getByRole("button", { name: "Read full story" });
    expect(getComputedStyle(disclosure).minHeight).toBe("44px");
    const scroller = runs.querySelector("[data-lanes-scroller]");
    expect(scroller).not.toBeNull();
    act(() => disclosure.focus());
    fireEvent.click(disclosure);
    expect(disclosure).toHaveFocus();
    expect(disclosure).toHaveAccessibleName("Collapse story");
    expect(disclosure).toHaveAttribute("aria-expanded", "true");
    const story = within(runs).getByRole("region", { name: "Full story" });
    expect(story.id).toBe(disclosure.getAttribute("aria-controls"));
    expect(story).toHaveAttribute("tabindex", "0");
    expect(story.textContent.length).toBeGreaterThan(600);
    expect(getComputedStyle(story).maxBlockSize).toBe("160px");
    expect(getComputedStyle(story).overflowY).toBe("auto");
    Object.defineProperties(story, {
      clientHeight: { value: 160 },
      scrollHeight: { value: 240 },
    });
    simulateResize(story);
    expect(within(runs).getByText("Scroll for the full story.")).toBeVisible();
    expect(runs.querySelector("[data-lanes-scroller]")).toBe(scroller);
    expect(taskRequests()).toEqual([{ row: ROWS[0].row_id, runs: runIds }]);
    fireEvent.click(disclosure);
    expect(
      within(runs).queryByRole("region", { name: "Full story" }),
    ).toBeNull();
    expect(disclosure).toHaveFocus();
  },
);

it.each([360, 390])(
  "opens Tasks without reflow and closes its filter before the drawer at %i px",
  async (width) => {
    const { path, runIds } = await mount({ width });
    const runs = screen.getByRole("region", { name: "Runs" });
    const grid = runs.querySelector("[data-lanes-scroller]");
    const opener = screen.getByRole("button", { name: "Show the task list" });
    const rail = runs.previousElementSibling;
    expect(getComputedStyle(rail).width).toBe("48px");
    expect(getComputedStyle(opener).minHeight).toBe("44px");
    expect(opener).toHaveAttribute("aria-haspopup", "dialog");
    expect(opener).toHaveAttribute("aria-expanded", "false");
    expect(opener).not.toHaveAttribute("aria-controls");
    act(() => opener.focus());
    fireEvent.click(opener);
    const drawer = await screen.findByRole("dialog", { name: "Tasks" });
    expect(drawer.parentElement).not.toBe(rail);
    expect(rail).not.toContainElement(drawer);
    expect(drawer).toHaveAttribute("id", opener.getAttribute("aria-controls"));
    expect(getComputedStyle(drawer).inlineSize).toContain("320px");
    expect(getComputedStyle(drawer).inlineSize).toContain("100%");
    expect(getComputedStyle(rail).width).toBe("48px");
    const search = within(drawer).getByRole("textbox", { name: "Find a task" });
    await waitFor(() => expect(search).toHaveFocus());
    fireEvent.click(within(drawer).getByRole("button", { name: /All.*\(2\)/ }));
    const menu = await screen.findByRole("menu");
    fireEvent.keyDown(within(menu).getAllByRole("menuitem")[0], {
      key: "Escape",
    });
    await waitFor(() => expect(menu).not.toBeVisible());
    expect(drawer).toBeVisible();
    fireEvent.change(search, { target: { value: "nonmatching" } });
    expect(
      within(drawer).getByText('No tasks match "nonmatching".'),
    ).toBeVisible();
    expect(
      within(drawer).getByRole("button", { name: "Show all 2" }),
    ).toBeVisible();
    act(() => search.focus());
    fireEvent.keyDown(search, { key: "Escape" });
    await waitFor(() => expect(opener).toHaveFocus());
    expect(runs.querySelector("[data-lanes-scroller]")).toBe(grid);
    expect(screen.getByTestId("location").textContent.startsWith(path)).toBe(
      true,
    );
    expect(taskRequests()).toEqual([{ row: ROWS[0].row_id, runs: runIds }]);

    fireEvent.click(opener);
    const reopened = await screen.findByRole("dialog", { name: "Tasks" });
    fireEvent.change(
      within(reopened).getByRole("textbox", { name: "Find a task" }),
      { target: { value: "Exchange" } },
    );
    const row = within(reopened).getByRole("button", {
      name: /T2.*Exchange instructions/,
    });
    expect(getComputedStyle(row).minHeight).toBe("44px");
    fireEvent.click(row);
    await waitFor(() => expect(opener).toHaveFocus());
    await within(screen.getByRole("banner")).findByText(ROWS[1].title);
    expect(runs.querySelector("[data-lanes-scroller]")).toBe(grid);
    expect(taskRequests()).toEqual(
      ROWS.map(({ row_id: row }) => ({ row, runs: runIds })),
    );
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  },
);

it("keeps the desktop task list in flow and the compact story toggle", async () => {
  await mount({ width: 1440, laneCount: 2, longStory: false });
  const runs = screen.getByRole("region", { name: "Runs" });
  const nav = screen.getByRole("navigation", { name: "Tasks" });
  expect(runs.previousElementSibling).toBe(nav);
  expect(getComputedStyle(nav).width).toBe("232px");
  expect(
    within(nav).getByRole("button", { name: "Hide the task list" }),
  ).toBeVisible();
  expect(screen.getByTestId("tc-summary-sentence")).toHaveAttribute(
    "role",
    "button",
  );
  expect(screen.queryByRole("button", { name: "Read full story" })).toBeNull();
});

it.each([360, 390])(
  "keeps the SDK task title, empty Steps sentence and Rate whole at %i px",
  async (width) => {
    const { runIds } = await mount({
      width,
      laneCount: 2,
      longStory: false,
      noSteps: true,
      kind: "sdk",
    });
    const title = within(screen.getByRole("banner")).getByTestId(
      "tc-task-title",
    );
    expect(title).toHaveTextContent(ROWS[0].title);
    expect(title).not.toHaveClass("MuiTypography-noWrap");
    expect(getComputedStyle(title).overflowWrap).toBe("anywhere");
    const scroller = screen
      .getByRole("region", { name: "Runs" })
      .querySelector("[data-lanes-scroller]");
    const empty = within(scroller).getByText(
      "No steps were recorded for these runs on this task.",
    );
    expect(getComputedStyle(empty).overflowWrap).toBe("anywhere");
    expect(empty.closest("[inert]")).toBeNull();
    const rate = screen.getByTestId("tc-rate");
    expect(rate).toHaveAccessibleName(/^Rate/);
    expect(getComputedStyle(rate).minHeight).toBe("44px");
    // A short story that fits its preview is shown whole, with no disclosure.
    expect(
      screen.queryByRole("button", { name: "Read full story" }),
    ).toBeNull();
    expect(screen.getByTestId("tc-summary-sentence")).toBeVisible();
    expect(taskRequests()).toEqual([{ row: ROWS[0].row_id, runs: runIds }]);
  },
);

it("shows both SDK scores without matching the only recorded trace to itself", async () => {
  await mount({
    width: 1440,
    laneCount: 2,
    kind: "sdk",
    longStory: false,
    sdkScores: [0.9, 0.25],
    missingSdkTrace: true,
  });
  const headers = [...document.querySelectorAll("[data-lane-header]")];
  expect(headers).toHaveLength(2);
  expect.soft(headers[0].textContent).toContain("Score 0.90");
  expect.soft(headers[1].textContent).toContain("Score 0.25");
  expect.soft(headers[1].textContent).toContain("No trace was recorded");
  expect
    .soft(screen.getByTestId("tc-summary-sentence").textContent)
    .not.toContain("not scored");
  expect
    .soft(screen.getByTestId("tc-toolbar").textContent)
    .not.toContain("No differences");
  expect
    .soft(screen.queryByText(/\d+ of \d+ steps? match/))
    .not.toBeInTheDocument();
});

it("reports different scores even when both SDK traces match", async () => {
  await mount({
    width: 1440,
    laneCount: 2,
    kind: "sdk",
    longStory: false,
    sdkScores: [0.9, 0.25],
  });
  expect(screen.getByTestId("tc-toolbar")).toHaveTextContent("Scores differ");
  expect(screen.getByText(/10 of 10 steps match/)).toBeInTheDocument();
});

function setScrollerSize(scroller, clientWidth, scrollWidth = clientWidth) {
  Object.defineProperties(scroller, {
    clientWidth: { configurable: true, value: clientWidth },
    scrollWidth: { configurable: true, value: scrollWidth },
  });
  simulateResize(scroller);
}

it.each([360, 390])(
  "fits the Steps controls and keeps lane pages synchronized at %i px",
  async (width) => {
    const { runIds } = await mount({ width, laneCount: 3, longStory: false });
    const user = userEvent.setup();
    const toolbar = screen.getByTestId("tc-toolbar");
    const input = within(toolbar).getByRole("textbox", {
      name: "Find in steps",
    });
    const view = within(toolbar).getByRole("button", { name: "View options" });
    expect(
      within(toolbar).getByText("Find in steps", { selector: "label" }),
    ).toHaveAttribute("for", input.id);
    expect(getComputedStyle(input.parentElement).height).toBe("44px");
    for (const name of ["Steps", "Graph", "View options"]) {
      const style = getComputedStyle(
        within(toolbar).getByRole("button", { name }),
      );
      expect(style.minHeight).toBe("44px");
      expect(style.minWidth).toBe("44px");
    }
    expect(within(toolbar).getByText("No differences")).toBeVisible();
    const scroller = screen
      .getByRole("region", { name: "Runs" })
      .querySelector("[data-lanes-scroller]");
    const p = width - 48;
    setScrollerSize(scroller, p, p * 3);
    expect(getComputedStyle(scroller).scrollSnapType).toBe("x mandatory");
    expect(getComputedStyle(scroller).overscrollBehaviorX).toBe("contain");
    expect(getComputedStyle(scroller.parentElement).minBlockSize).toContain(
      "240px",
    );
    const tracks = scroller.querySelectorAll("[data-lane-track]");
    const grid = tracks[0].parentElement;
    const row = scroller.querySelector("[data-oneview-row]");
    expect(getComputedStyle(grid).gridTemplateColumns).toBe(
      getComputedStyle(row).gridTemplateColumns,
    );
    expect(
      grid.parentElement.style.getPropertyValue("--tc-lane-template"),
    ).toBe(`${p}px 20px ${p - 20}px 20px ${p - 20}px`);
    expect(tracks[1]).toHaveAttribute("inert");
    const pager = screen.getByRole("group", { name: "Steps lanes" });
    const next = within(pager).getByRole("button", { name: "Next lane" });
    expect(within(pager).getByText("Lane 1 of 3")).toHaveAttribute(
      "aria-live",
      "polite",
    );
    expect(getComputedStyle(next).minHeight).toBe("44px");
    act(() => next.focus());
    fireEvent.click(next);
    expect(within(pager).getByText("Lane 2 of 3")).toBeVisible();
    expect(next).toHaveFocus();
    expect(scroller.scrollLeft).toBe(p);
    expect(tracks[0]).toHaveAttribute("inert");
    expect(tracks[1]).not.toHaveAttribute("inert");
    fireEvent.keyDown(next, { key: "End" });
    expect(within(pager).getByText("Lane 3 of 3")).toBeVisible();
    expect(next).toHaveAttribute("aria-disabled", "true");
    expect(next).toHaveFocus();
    setScrollerSize(scroller, p + 12, (p + 12) * 3);
    expect(scroller.scrollLeft).toBe((p + 12) * 2);
    const oldAction = within(tracks[2]).getByRole("button", {
      name: "Actions for Run 3",
    });
    act(() => oldAction.focus());
    scroller.scrollLeft = p + 12;
    fireEvent.scroll(scroller);
    await within(pager).findByText("Lane 2 of 3");
    expect(pager).toHaveFocus();
    expect(tracks[2]).toHaveAttribute("inert");
    expect(taskRequests()).toEqual([{ row: ROWS[0].row_id, runs: runIds }]);

    act(() => input.focus());
    fireEvent.change(input, { target: { value: "nonmatching" } });
    expect(
      within(toolbar).getByText("Find in steps", { selector: "label" }),
    ).toBeVisible();
    expect(within(toolbar).getByText("No differences")).toBeVisible();
    expect(
      within(scroller).getByText('No steps match "nonmatching".'),
    ).toBeVisible();
    const clear = within(scroller).getByRole("button", {
      name: "Clear search",
    });
    expect(getComputedStyle(clear).minHeight).toBe("44px");
    fireEvent.keyDown(input, { key: "Escape" });
    expect(input).toHaveValue("");
    expect(scroller.scrollLeft).toBe(p + 12);
    act(() => view.focus());
    await user.keyboard("{Enter}");
    const options = await screen.findByRole("dialog", { name: "View options" });
    expect(options).toBeVisible();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  },
);

it("gives unaligned Steps the same measured page contract", async () => {
  await mount({ width: 390, laneCount: 3, align: "none", longStory: false });
  const scroller = screen
    .getByRole("region", { name: "Runs" })
    .querySelector("[data-lanes-scroller]");
  setScrollerSize(scroller, 342, 1026);
  const header = scroller.querySelector("[data-lane-track]").parentElement;
  const row = scroller.querySelector("[data-oneview-row]");
  expect(
    header.parentElement.style.getPropertyValue("--tc-lane-template"),
  ).toBe("342px 342px 342px");
  expect(getComputedStyle(header).gridTemplateColumns).toBe(
    getComputedStyle(row).gridTemplateColumns,
  );
  const input = screen.getByRole("textbox", { name: "Find in steps" });
  fireEvent.change(input, { target: { value: "nonmatching" } });
  expect(
    within(scroller).getByText('No steps match "nonmatching".'),
  ).toBeVisible();
});

it("wraps recorded verdict and explanation rows and keeps trials operable on phones", async () => {
  await mount({ width: 390, longStory: false, statuses: true });
  const scroller = screen
    .getByRole("region", { name: "Runs" })
    .querySelector("[data-lanes-scroller]");
  setScrollerSize(scroller, 342, 1368);
  const pager = screen.getByRole("group", { name: "Steps lanes" });
  const next = within(pager).getByRole("button", { name: "Next lane" });
  const checkExplanation = (text) => {
    const line = within(scroller).getByText(text);
    expect(getComputedStyle(line).overflowWrap).toBe("anywhere");
    expect(getComputedStyle(line).whiteSpace).toBe("normal");
    expect(line.closest("[aria-hidden=true]")).toBeNull();
  };
  checkExplanation(`No trace · ${NO_TRACE}`);
  const trial = within(scroller).getByRole("button", {
    name: "Next trial of Run 1",
  });
  expect(getComputedStyle(trial).height).toBe("44px");
  fireEvent.click(trial);
  expect(within(scroller).getByText("Trial 2 of 2")).toBeVisible();
  expect(
    within(scroller).getAllByText("Ran · not scored").length,
  ).toBeGreaterThan(0);
  fireEvent.click(next);
  checkExplanation(`Production trace · no checks · resolution ${RESOLUTION}`);
  fireEvent.click(next);
  checkExplanation(NOT_RUN);
  expect(within(scroller).getByText("Didn't run · not counted")).toBeVisible();
});

it("removes the tablet scroll cue on the same grid when both SDK tracks fit", async () => {
  await mount({ width: 768, laneCount: 2, statuses: true, longStory: false });
  const scroller = screen
    .getByRole("region", { name: "Runs" })
    .querySelector("[data-lanes-scroller]");
  const tracks = scroller.querySelectorAll("[data-lane-track]");
  vi.spyOn(scroller, "getBoundingClientRect").mockImplementation(() => ({
    left: 0,
    right: scroller.clientWidth,
  }));
  tracks.forEach((track, i) => {
    vi.spyOn(track, "getBoundingClientRect").mockImplementation(() => ({
      left: i * 260 - scroller.scrollLeft,
      right: i * 260 + 240 - scroller.scrollLeft,
    }));
  });
  setScrollerSize(scroller, 380, 500);
  expect(
    screen.getByText("Showing 1 of 2 lanes · scroll sideways"),
  ).toBeVisible();
  expect(scroller).toHaveAttribute("tabindex", "0");
  setScrollerSize(scroller, 672);
  expect(screen.queryByText(/scroll sideways/)).toBeNull();
  expect(scroller).not.toHaveAttribute("tabindex");
  expect(screen.queryByRole("group", { name: "Steps lanes" })).toBeNull();
  for (const n of [1, 2]) {
    const suffix = within(scroller).getByText(`(#${n})`);
    expect(getComputedStyle(suffix).whiteSpace).toBe("nowrap");
  }
  expect(
    within(scroller)
      .getAllByText(`No trace · ${NO_TRACE}`)
      .every((note) => getComputedStyle(note).overflowWrap === "anywhere"),
  ).toBe(true);
});

it.each([360, 390])(
  "keeps an actual recorded span bound to its source as later lanes page at %i px",
  async (width) => {
    const { runIds } = await mount({ width, recorded: true });
    const runs = screen.getByRole("region", { name: "Runs" });
    clipStoryPreview();
    const disclosure = screen.getByRole("button", { name: "Read full story" });
    fireEvent.click(disclosure);
    const scroller = runs.querySelector("[data-lanes-scroller]");
    const p = width - 48;
    setScrollerSize(scroller, p, p * 4);
    const pager = screen.getByRole("group", { name: "Steps lanes" });
    const next = within(pager).getByRole("button", { name: "Next lane" });
    fireEvent.click(next);
    const diffNext = screen.getByRole("button", { name: "Next difference" });
    expect(getComputedStyle(diffNext).minHeight).toBe("44px");
    const step = within(scroller).getByRole("button", {
      name: /step 1.*Track parcel/i,
    });
    fireEvent.click(step);
    const opener = within(scroller).getByRole("button", { name: "Open span" });
    expect(getComputedStyle(opener).minHeight).toBe("44px");
    act(() => opener.focus());
    fireEvent.click(opener);
    const panel = await within(runs).findByRole("region", {
      name: "Span details",
    });
    expect(panel).not.toContainElement(scroller);
    expect(getComputedStyle(panel).inlineSize).toBe("100%");
    expect(getComputedStyle(panel).minWidth).toBe("0");
    const heading = within(panel).getByRole("heading", {
      name: "Span details",
    });
    expect(heading).toHaveFocus();
    expect(
      within(panel)
        .getAllByText("Recorded lookup for lane 2")
        .some((node) => node.closest(".MuiTypography-noWrap")),
    ).toBe(true);
    expect(
      within(panel).getAllByText("Recorded output for lane 2").length,
    ).toBeGreaterThan(0);
    expect(
      within(runs).getByRole("region", { name: "Full story" }),
    ).toBeVisible();
    expect(scroller.scrollLeft).toBe(p);
    const input = screen.getByRole("textbox", { name: "Find in steps" });
    fireEvent.change(input, { target: { value: "Track" } });
    fireEvent.keyDown(next, { key: "End" });
    expect(within(pager).getByText("Lane 4 of 4")).toBeVisible();
    expect(
      within(panel)
        .getAllByText("Recorded lookup for lane 2")
        .some((node) => node.closest(".MuiTypography-noWrap")),
    ).toBe(true);
    expect(
      within(panel).getAllByText("Recorded output for lane 2").length,
    ).toBeGreaterThan(0);
    expect(scroller.scrollLeft).toBe(p * 3);
    act(() => heading.focus());
    fireEvent.keyDown(heading, { key: "Escape" });
    await waitFor(() => expect(pager).toHaveFocus());
    expect(
      within(runs).queryByRole("region", { name: "Span details" }),
    ).toBeNull();
    expect(scroller.scrollLeft).toBe(p * 3);
    expect(runs.querySelector("[data-lanes-scroller]")).toBe(scroller);
    expect(input).toHaveValue("Track");
    const stepScroll = vi.spyOn(scroller, "scrollTop", "set");
    HTMLElement.prototype.scrollIntoView.mockClear();
    fireEvent.click(diffNext);
    await waitFor(() =>
      expect(stepScroll.mock.calls.length).toBeGreaterThanOrEqual(2),
    );
    expect(HTMLElement.prototype.scrollIntoView).not.toHaveBeenCalled();
    expect(
      within(screen.getByTestId("tc-toolbar")).getByText(/Difference 1 of/),
    ).toBeVisible();
    expect(scroller.scrollLeft).toBe(p * 3);
    fireEvent.keyDown(next, { key: "Home" });
    fireEvent.click(next);
    const openAgain = within(scroller).getByRole("button", {
      name: "Open span",
    });
    fireEvent.click(openAgain);
    await within(runs).findByRole("region", { name: "Span details" });
    fireEvent.click(
      within(scroller).getByRole("button", {
        name: /Next trial of Execution 2/,
      }),
    );
    await waitFor(() =>
      expect(
        within(runs).queryByRole("region", { name: "Span details" }),
      ).toBeNull(),
    );
    expect(scroller.scrollLeft).toBe(p);
    expect(taskRequests()).toEqual([{ row: ROWS[0].row_id, runs: runIds }]);
  },
);
