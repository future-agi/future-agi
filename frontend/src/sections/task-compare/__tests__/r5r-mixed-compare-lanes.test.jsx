import React from "react";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { SnackbarProvider } from "notistack";
import { MemoryRouter, useLocation } from "react-router-dom";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import {
  registeredCommands,
  useCommandStore,
} from "src/sections/common/CommandPalette/commandRegistry";
import { liveActionsFor } from "src/sections/common/ux/useShortcuts";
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
const ROW = "241c0000-0000-4000-8000-000000000002";
const NATIVE = ["003", "004"].map((suffix) => {
  const id = `241c0000-0000-4000-8000-000000000${suffix}`;
  return { run_id: id, experiment_id: DATASET };
});
const CLASSIC = NATIVE.map(({ run_id }, index) => ({
  run_id: `legacy:${run_id}`,
  label: `Classic ${index + 1}`,
  kind: "prompt",
}));
const SOURCE_REF = "chat-1052";
const PRODUCTION = {
  run_id: `session:${SOURCE_REF}`,
  label: "Production",
  kind: "production",
};
const CLASSIC_LINE =
  "Classic experiments show saved answers only. Analysis and Matrix need run records. Classic experiments have no Production traces.";
const PARTIAL_LINE =
  "Some Classic answers aren't available for this task. Classic experiments have no Production traces.";
const MISSING_LINE =
  "Classic experiments can't be lined up row by row here. Classic experiments have no Production traces.";
const PENDING_LINE =
  "Lanes aren't available for Classic experiments. Classic experiments have no Production traces.";
const NO_EXAMPLE =
  "This row has no example, so there is nothing expected to show.";
const TASK_URL = `/model-hub/datasets/${DATASET}/task-compare/`;
const taskGets = () =>
  get.mock.calls
    .filter(([url]) => url === TASK_URL)
    .map(([, { params }]) => params);
let client;
function LocationProbe() {
  const { pathname, search } = useLocation();
  return (
    <div hidden data-testid="location">
      {pathname}
      {search}
    </div>
  );
}
const MIXED_LINE =
  "Classic experiments can't be shown as lanes, so they're left out of this comparison.";
const theme = createTheme({ palette: palette("light") });
const reply = (result) => ({ data: { status: true, result } });
const laneMenu = (name) =>
  screen.getByRole("button", { name: `Actions for ${name}` });

async function mountCompare({
  kind = "sdk",
  classic = false,
  mixed = false,
  width = 1440,
  mode = "light",
  mappedClassic = false,
  partial = false,
  missing = false,
  noNative = false,
  hiddenBaseline = false,
  title = "Where is my parcel?",
  alias = false,
  error,
  taskGate,
  waitForLane = !error && !taskGate && !missing && !noNative,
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
  const native = NATIVE.map((run, index) => ({
    ...run,
    label: `Run ${index + 1}`,
    kind,
  }));
  const requested = classic
    ? CLASSIC
    : mixed
      ? [native[0], CLASSIC[1]]
      : [...native, PRODUCTION];
  const served = missing
    ? []
    : partial
      ? requested.slice(0, 1)
      : mixed
        ? [!noNative && native[0], mappedClassic && CLASSIC[1]].filter(Boolean)
        : requested;
  const byId = new Map(served.map((run) => [run.run_id, run]));
  get.mockImplementation(async (url, { params } = {}) => {
    if (url.endsWith("/task-compare/review/")) return reply({ rows: {} });
    if (url === TASK_URL) {
      await taskGate;
      if (error) throw error;
      return reply({
        row: missing
          ? null
          : {
              id: ROW,
              label:
                alias && classic
                  ? "Legacy Classic"
                  : title === "1"
                    ? "1"
                    : "T1",
              title,
              checks: [],
              source: { ref: SOURCE_REF },
            },
        lanes: params.runs
          .split(",")
          .map((id) => byId.get(id))
          .filter(Boolean)
          .map((run) => ({
            ...run,
            ...(alias &&
              run.run_id.startsWith("legacy:") && {
                label: `Legacy ${run.label.at(-1)}`,
                ...(run === CLASSIC[1] && {
                  name: "Legacy guidance from the experiment",
                }),
              }),
            ran_row: true,
            selected_trial: 1,
            trials: [
              {
                trial: 1,
                outcome: "unknown",
                final_answer: `Answer from ${run.label}`,
                steps:
                  mappedClassic && run === native[0]
                    ? [
                        {
                          n: 1,
                          type: "tool_call",
                          name: "Track parcel",
                          output: "In transit",
                        },
                      ]
                    : [],
              },
              ...(mappedClassic && run === CLASSIC[1]
                ? [
                    {
                      trial: 2,
                      outcome: "unknown",
                      final_answer: "Classic second variant",
                    },
                  ]
                : []),
            ],
          })),
      });
    }
    if (url.endsWith("/runs/")) {
      const results = classic ? [] : native;
      return reply({
        count: results.length,
        offset: 0,
        has_more: false,
        results,
      });
    }
    if (url.endsWith("/results/"))
      return reply({
        rows: [],
        total: 0,
        pagination: { page: 0, has_more: false },
        scope: { complete: true },
      });
    if (url.endsWith("/results/analysis/")) return reply({ root_causes: [] });
    if (url.endsWith("/capabilities/")) return { data: { features: {} } };
    throw new Error(`Unexpected request: ${url}`);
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
        retryDelay: 0, // Keep both attempts without a timer delay in the error replay.
      },
    },
  });
  const search = new URLSearchParams({
    runs: requested.map((run) => run.run_id).join(","),
    row: ROW,
    ...(hiddenBaseline && { baseline: CLASSIC[1].run_id }),
  });
  const path = `/dashboard/develop/${DATASET}/compare/tasks?${search}`;
  render(
    <ThemeProvider
      theme={
        mode === "dark" ? createTheme({ palette: palette("dark") }) : theme
      }
    >
      <QueryClientProvider client={client}>
        <AuthContext.Provider value={{ user: { name: "Reviewer" } }}>
          <SnackbarProvider>
            <MemoryRouter initialEntries={[path]}>
              <TaskCompareWorkspace datasetId={DATASET} />
              <LocationProbe />
            </MemoryRouter>
          </SnackbarProvider>
        </AuthContext.Provider>
      </QueryClientProvider>
    </ThemeProvider>,
  );
  if (waitForLane)
    await screen.findByRole(
      "button",
      { name: `Actions for ${served[0].label}` },
      { timeout: 8000 },
    );
  return {
    path,
    params: { row: ROW, runs: requested.map((run) => run.run_id).join(",") },
  };
}

async function openLaneMenu(name) {
  fireEvent.click(laneMenu(name));
  return within(await screen.findByRole("menu"));
}

function commandLabels() {
  return registeredCommands(useCommandStore.getState().sources).map(
    (command) => command.label,
  );
}

afterEach(() => {
  cleanup();
  client?.clear();
  vi.restoreAllMocks();
  window.localStorage.clear();
  get.mockReset();
  enqueueSnackbar.mockReset();
});

it("explains which runs were left out of a mixed comparison", async () => {
  await mountCompare({ mixed: true });
  expect(
    within(screen.getByRole("banner")).getByText(MIXED_LINE),
  ).toBeVisible();
  expect(screen.queryByText(CLASSIC_LINE)).not.toBeInTheDocument();
  expect(
    screen.queryByRole("button", { name: "Actions for Classic 2" }),
  ).not.toBeInTheDocument();
});

it("explains saved answers and trace availability once for all-Classic compare", async () => {
  await mountCompare({ classic: true });
  expect(
    within(screen.getByRole("banner")).getByText(CLASSIC_LINE),
  ).toBeVisible();
  expect(screen.queryByText(MIXED_LINE)).not.toBeInTheDocument();
});

it.each([
  { mode: "mixed", options: { mixed: true }, name: "Run 1" },
  { mode: "all-classic", options: { classic: true }, name: "Classic 1" },
])(
  "omits the lane menu action when the picker is unavailable in $mode compare",
  async ({ options, name }) => {
    await mountCompare(options);
    const menu = await openLaneMenu(name);
    expect(menu.getByRole("menuitem", { name: "Copy run id" })).toBeVisible();
    expect(
      menu.queryByRole("menuitem", { name: "Hide lane" }),
    ).not.toBeInTheDocument();
  },
);

it("does not expose a lane removal command or shortcut in mixed compare", async () => {
  await mountCompare({ mixed: true });
  const commands = commandLabels();
  expect(commands).toContain("Blind review");
  expect(commands).not.toContain("Edit lanes");
  expect(commands).not.toContainEqual(
    expect.stringMatching(/(?:hide|remove) (?:a |the )?lane/i),
  );
  const actions = liveActionsFor("taskCompare");
  expect(actions.has("nextCandidate")).toBe(true);
  expect([...actions]).not.toContainEqual(
    expect.stringMatching(/(?:hide|remove).*lane/i),
  );

  const lane = laneMenu("Run 1");
  act(() => lane.focus());
  fireEvent.keyDown(lane, { key: "Delete" });
  fireEvent.keyDown(lane, { key: "Backspace" });
  expect(laneMenu("Run 1")).toBeVisible();
});

it.each(["sdk", "exec"])(
  "can hide and restore a lane in %s compare",
  async (kind) => {
    await mountCompare({ kind });
    const menu = await openLaneMenu("Run 2");
    fireEvent.click(menu.getByRole("menuitem", { name: "Hide lane" }));
    await waitFor(() => {
      expect(
        screen.queryByRole("button", {
          name: "Actions for Run 2",
          hidden: true,
        }),
      ).not.toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: "Lanes" }));
    const picker = within(document.querySelector("[data-lane-picker]"));
    const checkbox = picker.getByRole("checkbox", { name: "Lane Run 2" });
    expect(checkbox).not.toBeChecked();
    expect(
      picker.getByRole("checkbox", { name: `Production · ${SOURCE_REF}` }),
    ).toBeChecked();
    fireEvent.click(checkbox);
    expect(checkbox).toBeChecked();
    await screen.findByRole(
      "button",
      {
        name: "Actions for Run 2",
        hidden: true,
      },
      { timeout: 8000 },
    );
  },
);

it.each([360, 390, 768, 1440])(
  "keeps mapped Classic variants out of the mixed display at %i px",
  async (width) => {
    const { path, params } = await mountCompare({
      width,
      mixed: true,
      mappedClassic: true,
      hiddenBaseline: true,
      title: "1",
    });
    const header = screen.getByRole("banner");
    expect(within(header).getAllByText("Task 1")).toHaveLength(1);
    expect(screen.getAllByText(MIXED_LINE)).toHaveLength(1);
    expect(
      screen.queryByText(/Classic experiments have no Production traces/),
    ).toBeNull();
    expect(
      screen.queryByText(/Production comparison isn't available/),
    ).toBeNull();
    const runs = screen.getByRole("region", { name: "Runs" });
    const scroller = runs.querySelector("[data-lanes-scroller]");
    expect(scroller.querySelectorAll("[data-lane-track]")).toHaveLength(1);
    expect(within(scroller).queryByText("Baseline")).toBeNull();
    expect(scroller.querySelector('[aria-label="Baseline"]')).toBeNull();
    expect(
      within(runs).queryByText(
        /Classic 2|Saved result · not scored|Classic second variant/,
      ),
    ).toBeNull();
    if (width <= 420) {
      const pager = within(runs).getByRole("group", { name: "Steps lanes" });
      expect(within(pager).getByText("Lane 1 of 1")).toBeVisible();
      expect(within(pager).queryByRole("button")).toBeNull();
      expect(
        getComputedStyle(
          within(header).getByRole("button", { name: "Experiments" }),
        ).minHeight,
      ).toBe("44px");
      expect(
        getComputedStyle(within(header).getByText(MIXED_LINE)).overflowWrap,
      ).toBe("anywhere");
    }
    const search = within(runs).getByRole("textbox", { name: "Find in steps" });
    fireEvent.change(search, { target: { value: "Track" } });
    expect(
      within(scroller).getByRole("button", { name: /step 1.*Track parcel/i }),
    ).toBeVisible();
    expect(
      screen.queryByRole("button", { name: /^(Lanes|Add lane)/ }),
    ).toBeNull();
    expect(commandLabels()).not.toContain("Edit lanes");
    expect(screen.getByTestId("location")).toHaveTextContent(path);
    expect(taskGets()).toEqual([params]);
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  },
);

it("shows the same mixed notice when Classic is omitted and preserves the ordered request", async () => {
  const { params, path } = await mountCompare({
    mixed: true,
    hiddenBaseline: true,
  });
  expect(screen.getAllByText(MIXED_LINE)).toHaveLength(1);
  // The requested baseline is the omitted Classic run, so the remaining
  // native lane must not be promoted to Baseline (L-55).
  const scroller = screen
    .getByRole("region", { name: "Runs" })
    .querySelector("[data-lanes-scroller]");
  expect(
    within(scroller).getByRole("button", { name: "Actions for Run 1" }),
  ).toBeVisible();
  expect(within(scroller).queryByText("Baseline")).toBeNull();
  expect(scroller.querySelector('[aria-label="Baseline"]')).toBeNull();
  expect(screen.getByTestId("location")).toHaveTextContent(path);
  expect(taskGets()).toEqual([params]);
});

it("does not make a mixed comparison out of saved Classic evidence alone", async () => {
  const { params } = await mountCompare({
    width: 390,
    mixed: true,
    mappedClassic: true,
    noNative: true,
    title: "1",
  });
  expect(
    await within(screen.getByRole("banner")).findByText("Task 1"),
  ).toBeVisible();
  expect(screen.getAllByText(MIXED_LINE)).toHaveLength(1);
  expect(screen.queryByRole("textbox", { name: "Find in steps" })).toBeNull();
  expect(
    screen.queryByText(/Saved result · not scored|Answer from Classic/),
  ).toBeNull();
  expect(
    screen.queryByRole("button", { name: /^(Lanes|Add lane)/ }),
  ).toBeNull();
  expect(taskGets()).toEqual([params]);
});

it("preserves a mixed no-example row and its copy and Expected targets", async () => {
  const error = { statusCode: 404, result: { message: "Example not found" } };
  const { params, path } = await mountCompare({
    width: 360,
    mixed: true,
    error,
  });
  const copy = await screen.findByRole("button", {
    name: `Copy Task id ${ROW}`,
  });
  expect(getComputedStyle(copy).minWidth).toBe("44px");
  const expected = screen.getByRole("button", { name: /^Expected:/ });
  expect(getComputedStyle(expected).minHeight).toBe("44px");
  fireEvent.click(expected);
  expect(await screen.findByText(NO_EXAMPLE)).toBeVisible();
  await waitFor(() => expect(taskGets()).toEqual([params, params]));
  expect(screen.getByTestId("location")).toHaveTextContent(path);
  expect(screen.getAllByText(MIXED_LINE)).toHaveLength(1);
  expect(screen.queryByRole("region", { name: "Summary" })).toBeNull();
  expect(enqueueSnackbar).not.toHaveBeenCalled();
});

it("keeps a genuine mixed refusal retryable without inventing a result", async () => {
  const error = {
    statusCode: 500,
    result: { message: "Recorded request failed" },
  };
  const { params } = await mountCompare({ mixed: true, width: 390, error });
  const retry = await screen.findByRole("button", { name: /^Retry\b/ });
  expect(screen.getAllByText(MIXED_LINE)).toHaveLength(1);
  expect(screen.queryByRole("button", { name: /^Expected:/ })).toBeNull();
  expect(screen.queryByRole("region", { name: "Summary" })).toBeNull();
  expect(taskGets()).toEqual([params, params]);
  fireEvent.click(retry);
  await waitFor(() =>
    expect(taskGets()).toEqual([params, params, params, params]),
  );
});

it.each([
  [360, "light"],
  [390, "dark"],
  [768, "light"],
  [1440, "light"],
])(
  "wraps Classic titles and retains original answers at %i px in %s mode",
  async (width, mode) => {
    await mountCompare({
      classic: true,
      width,
      mode,
      alias: true,
      title: "Invoice instructions",
      mappedClassic: true,
      waitForLane: false,
    });
    const title = await within(screen.getByRole("banner")).findByText(
      "Invoice instructions",
    );
    expect(title.parentElement.textContent).toContain(
      "Classic · Invoice instructions",
    );
    expect(getComputedStyle(title.parentElement).overflowWrap).toBe("anywhere");
    // Only the generated marker changes; no Legacy label is left in the header.
    expect(screen.getByRole("banner")).not.toHaveTextContent(/Legacy/);
    if (width === 1440) {
      const caption = screen.getByRole("complementary", {
        name: "Current task",
      });
      expect(caption).toHaveTextContent("Classic · Invoice instructions");
      expect(caption).not.toHaveTextContent("Legacy");
    }
    expect(screen.getAllByText(CLASSIC_LINE)).toHaveLength(1);
    const runs = screen.getByRole("region", { name: "Runs" });
    expect(within(runs).getAllByText("Saved result · not scored")).toHaveLength(
      2,
    );
    expect(within(runs).getByText("Answer from Classic 1")).toBeVisible();
    expect(within(runs).getByText("Answer from Classic 2")).toBeVisible();
    expect(
      within(runs).getByText("Classic 1", { exact: true, selector: "p" }),
    ).toBeVisible();
    const secondLane = [...runs.querySelectorAll("[data-lane-header]")].find(
      (lane) =>
        lane.textContent.includes("Legacy guidance from the experiment"),
    );
    expect(secondLane).toBeVisible();
    expect(secondLane).toHaveTextContent("Classic 2");
    if (width <= 420) {
      expect(within(runs).getByText("Trial 1 of 2")).toBeVisible();
      expect(getComputedStyle(screen.getByTestId("tc-rate")).minHeight).toBe(
        "44px",
      );
    }
    expect(
      screen.queryByRole("button", { name: /^(Lanes|Add lane)/ }),
    ).toBeNull();
  },
);

it("uses distinct pending, partial and missing notice states", async () => {
  let release;
  const taskGate = new Promise((resolve) => {
    release = resolve;
  });
  await mountCompare({ classic: true, width: 390, partial: true, taskGate });
  expect(screen.getAllByText(PENDING_LINE)).toHaveLength(1);
  expect(screen.queryByText(PARTIAL_LINE)).toBeNull();
  await act(async () => release());
  expect(await screen.findByText(PARTIAL_LINE)).toBeVisible();
  expect(screen.queryByText(PENDING_LINE)).toBeNull();
  expect(screen.getByText("Answer from Classic 1")).toBeVisible();
  expect(screen.queryByText("Answer from Classic 2")).toBeNull();
  cleanup();
  client.clear();
  await mountCompare({ classic: true, width: 390, missing: true });
  expect(await screen.findByText(MISSING_LINE)).toBeVisible();
  expect(screen.queryByText(PARTIAL_LINE)).toBeNull();
  expect(screen.queryByRole("region", { name: "Summary" })).toBeNull();
});
