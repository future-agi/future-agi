import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  focusManager,
  onlineManager,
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
import { SnackbarProvider } from "notistack";
import { MemoryRouter } from "react-router-dom";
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
const ROW = "241c0000-0000-4000-8000-000000000002";
const RUNS = [
  "241c0000-0000-4000-8000-000000000003",
  "241c0000-0000-4000-8000-000000000004",
];
const ROW_TITLE = "Where is my parcel?";
const ANALYSIS_URL = `/model-hub/datasets/${DATASET}/results/analysis/`;
const SERVER_CONFLICT =
  "Immutable run evidence is incomplete or incompatible with analysis.";
const CONFLICT = {
  statusCode: 409,
  message: SERVER_CONFLICT,
  result: SERVER_CONFLICT,
};
const NOTE =
  "Analysis isn't available for these runs: their recorded evidence is incomplete.";
const theme = createTheme({ palette: palette("light") });
const reply = (result) => ({ data: { status: true, result } });

let client;

function setupWorkspace({
  kind = "execution",
  error,
  width = 390,
  beforeTaskResponse,
  queries = { retry: 1, retryDelay: 0, gcTime: Infinity },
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
  const runs = RUNS.map((id, i) => ({
    run_id: id,
    label: `#1${i === 0 ? "A" : "B"}`,
    name: `Run ${i + 1}`,
    kind,
  }));
  get.mockImplementation(async (url, { params } = {}) => {
    if (url === ANALYSIS_URL && params.include === "root_causes") {
      if (error) throw error;
      return reply({ root_causes: [] });
    }
    if (url.endsWith("/task-compare/review/")) return reply({ rows: {} });
    if (url.endsWith("/task-compare/")) {
      beforeTaskResponse?.();
      return reply({
        row: { id: ROW, label: "T1", title: ROW_TITLE, checks: [] },
        lanes: runs.map((run) => ({
          ...run,
          ran_row: true,
          selected_trial: 1,
          trials: [{ trial: 1, outcome: "pass", final_answer: "In transit" }],
        })),
      });
    }
    if (url.endsWith("/runs/"))
      return reply({
        results: runs,
        count: runs.length,
        offset: 0,
        has_more: false,
      });
    if (url.endsWith("/results/"))
      return reply({
        rows: [],
        total: 0,
        pagination: { page: 0, has_more: false },
        scope: { complete: true },
      });
    if (url.endsWith("/capabilities/")) return { data: { features: {} } };
    throw new Error(`Unexpected request: ${url}`);
  });
  client = new QueryClient({
    queryCache: new QueryCache({ onError: handleError }),
    defaultOptions: { queries },
  });
  const search = new URLSearchParams({ runs: RUNS.join(","), row: ROW });
  const path = `/dashboard/develop/${DATASET}/compare/tasks?${search}`;
  return () =>
    render(
      <ThemeProvider theme={theme}>
        <QueryClientProvider client={client}>
          <AuthContext.Provider value={{ user: { name: "Reviewer" } }}>
            <SnackbarProvider>
              <MemoryRouter initialEntries={[path]}>
                <TaskCompareWorkspace datasetId={DATASET} />
              </MemoryRouter>
            </SnackbarProvider>
          </AuthContext.Provider>
        </QueryClientProvider>
      </ThemeProvider>,
    );
}

async function mount(options = {}) {
  setupWorkspace(options)();
  const { error } = options;
  await within(screen.getByRole("banner")).findByText(ROW_TITLE);
  await waitFor(() => {
    const query = client.getQueryCache().find({
      predicate: (q) => q.isActive() && q.queryKey.includes("root_causes"),
    });
    expect(query?.state.status).toBe(error ? "error" : "success");
    expect(query.state.error).toBe(error ?? null);
  });
}

const analysisAttempts = () =>
  get.mock.calls.filter(([url]) => url === ANALYSIS_URL).length;

afterEach(() => {
  cleanup();
  client?.clear();
  vi.restoreAllMocks();
  get.mockReset();
  enqueueSnackbar.mockReset();
});

it.each([360, 390])(
  "shows the execution analysis conflict directly under the header at %i px",
  async (width) => {
    await mount({ error: CONFLICT, width });
    const note = await screen.findByText(NOTE);
    expect(note).toBeVisible();
    expect(note).toHaveAttribute("role", "status");
    expect(note.previousElementSibling).toBe(screen.getByRole("banner"));
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  },
);

it("does not send an execution analysis conflict to the toast", async () => {
  await mount({ error: CONFLICT });
  expect(enqueueSnackbar).not.toHaveBeenCalled();
});

it("does not retry an execution analysis conflict", async () => {
  await mount({ error: CONFLICT });
  expect(analysisAttempts()).toBe(1);
});

it("still retries and toasts a server failure from the analysis read", async () => {
  await mount({ error: { statusCode: 500, result: "Analysis failed" } });
  expect(analysisAttempts()).toBe(2);
  expect(enqueueSnackbar).toHaveBeenCalledExactlyOnceWith(
    "Something went wrong",
    {
      variant: "error",
    },
  );
  expect(screen.queryByText(NOTE)).not.toBeInTheDocument();
});

it("still toasts a different analysis conflict and shows no inline line", async () => {
  const other = "These runs share no evaluator.";
  await mount({ error: { statusCode: 409, message: other, result: other } });
  expect(enqueueSnackbar).toHaveBeenCalled();
  expect(screen.queryByText(NOTE)).not.toBeInTheDocument();
});

it("shows no notice when SDK analysis succeeds", async () => {
  await mount({ kind: "sdk" });
  expect(analysisAttempts()).toBe(1);
  expect(screen.queryByText(NOTE)).not.toBeInTheDocument();
  expect(enqueueSnackbar).not.toHaveBeenCalled();
});

const appQueries = {
  staleTime: 5_000,
  gcTime: 60_000,
  refetchOnWindowFocus: true,
  refetchOnMount: true,
  refetchOnReconnect: true,
  retry: 1,
  retryDelay: 0, // Keep the app's one retry, without its timer delay.
};
const analysisParams = {
  runs: RUNS.join(","),
  baseline: RUNS[0],
  include: "root_causes",
};
const analysisKey = [
  "develop",
  "analysis",
  DATASET,
  "root_causes",
  analysisParams,
];
const getParams = (path) =>
  get.mock.calls
    .filter(([url]) => url === path)
    .map(([, { params }]) => params);
const retryButton = { name: /^Retry\b/i };

async function expectSettledAnalysis(error, attempts) {
  await waitFor(() => {
    expect(client.getQueryState(analysisKey)).toMatchObject({
      status: "error",
      fetchStatus: "idle",
    });
    expect(client.getQueryState(analysisKey).error).toBe(error);
    expect(getParams(ANALYSIS_URL)).toEqual(
      Array(attempts).fill(analysisParams),
    );
  });
}

async function expectQuietRefusal(attempts) {
  await expectSettledAnalysis(CONFLICT, attempts);
  await waitFor(() => {
    const notes = screen.getAllByText(NOTE, { exact: true });
    expect(notes).toHaveLength(1);
    expect(notes[0]).toBeVisible();
    expect(notes[0]).toHaveAttribute("role", "status");
    expect(screen.queryByRole("button", retryButton)).not.toBeInTheDocument();
  });
  expect(enqueueSnackbar).not.toHaveBeenCalled();
}

it.each([360, 390])(
  "a13 G-d refreshes the quiet refusal on remount, focus and reconnect at %i px",
  async (width) => {
    const renderWorkspace = setupWorkspace({
      error: CONFLICT,
      width,
      queries: appQueries,
    });
    try {
      const first = renderWorkspace();
      await expectQuietRefusal(1);
      first.unmount();
      expect(screen.queryByText(NOTE)).not.toBeInTheDocument();
      expect(client.getQueryState(analysisKey)?.error).toBe(CONFLICT);

      renderWorkspace(); // Remount the workspace using the same warm client.
      await expectQuietRefusal(2);

      act(() => focusManager.setFocused(false));
      expect(getParams(ANALYSIS_URL)).toHaveLength(2);
      await act(async () => focusManager.setFocused(true));
      await expectQuietRefusal(3);

      act(() => onlineManager.setOnline(false));
      expect(getParams(ANALYSIS_URL)).toHaveLength(3);
      await act(async () => onlineManager.setOnline(true));
      await expectQuietRefusal(4);
    } finally {
      cleanup();
      focusManager.setFocused(undefined);
      onlineManager.setOnline(true);
    }
  },
);

it.each([
  [
    "unrelated 409",
    { statusCode: 409, result: "These runs share no evaluator." },
    [["These runs share no evaluator.", { variant: "error" }]],
  ],
  [
    "server failure",
    { statusCode: 500, result: "Analysis failed" },
    [["Something went wrong", { variant: "error" }]],
  ],
  [
    "evidence wording at 503",
    { ...CONFLICT, statusCode: 503 },
    [["Something went wrong", { variant: "error" }]],
  ],
  [
    "unrelated 400",
    { statusCode: 400, result: "Supply a baseline from the selected runs." },
    [["Supply a baseline from the selected runs.", { variant: "error" }]],
  ],
  ["network failure without a result", new Error("Network Error"), []],
  [
    "mixed comparison refusal",
    { statusCode: 409, result: "Mixed comparison is not supported." },
    [
      [
        "These runs can't be lined up row by row: they use different dataset versions, trial plans or evaluators. Compare runs that share all three.",
        {
          variant: "error",
          key: "results-mixed-runs-refusal",
          preventDuplicate: true,
        },
      ],
    ],
  ],
])("a13 G-d keeps retry and reporting for %s", async (_name, error, toasts) => {
  setupWorkspace({ error, queries: appQueries })();
  await within(screen.getByRole("banner")).findByText(ROW_TITLE);
  await expectSettledAnalysis(error, 2);
  expect(enqueueSnackbar.mock.calls).toEqual(toasts);
  expect(screen.queryByText(NOTE)).not.toBeInTheDocument();
  expect(screen.queryByRole("button", retryButton)).not.toBeInTheDocument();
});

it("a13 G-d manual Task error Retry repeats the Task read and recovers", async () => {
  const taskUrl = `/model-hub/datasets/${DATASET}/task-compare/`;
  const taskParams = { runs: RUNS.join(","), row: ROW };
  const failTask = () => {
    throw {
      statusCode: 500,
      message: "Task read failed",
      result: "Task read failed",
    };
  };
  const beforeTaskResponse = vi
    .fn()
    .mockImplementationOnce(failTask)
    .mockImplementationOnce(failTask);
  setupWorkspace({ beforeTaskResponse, queries: appQueries })();

  const retry = await screen.findByRole("button", retryButton);
  expect(screen.getByText("Couldn't load this task.")).toBeVisible();
  expect(getParams(taskUrl)).toEqual([taskParams, taskParams]);
  expect(enqueueSnackbar).toHaveBeenCalledExactlyOnceWith(
    "Something went wrong",
    { variant: "error" },
  );

  fireEvent.click(retry);
  await within(screen.getByRole("banner")).findByText(ROW_TITLE);
  expect(getParams(taskUrl)).toEqual([taskParams, taskParams, taskParams]);
  expect(screen.queryByRole("button", retryButton)).not.toBeInTheDocument();
  expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
});
