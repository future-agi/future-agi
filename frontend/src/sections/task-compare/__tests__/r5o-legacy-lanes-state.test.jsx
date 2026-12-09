import React from "react";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { MemoryRouter, useLocation } from "react-router-dom";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { palette } from "src/theme/palette";
import { handleError } from "src/utils/queryErrorHandler";
import { afterEach, expect, it, vi } from "vitest";
import TaskCompareWorkspace from "../TaskCompareWorkspace";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get },
}));

const DATASET = "241c0000-0000-4000-8000-000000000001";
const ROW = "241c0000-0000-4000-8000-000000000002";
const RUNS = [
  "legacy:241c0000-0000-4000-8000-000000000003",
  "legacy:241c0000-0000-4000-8000-000000000004",
];
const PATH = `/dashboard/develop/${DATASET}`;
const theme = createTheme({ palette: palette("light") });
const ROW_TITLE = "Where is my parcel?";
// The one Classic notice (SPEC §3 Step 24); TopBar is its only writer.
const MISSING_LINE =
  "Classic experiments can't be lined up row by row here. Classic experiments have no Production traces.";
const PARTIAL_LINE =
  "Some Classic answers aren't available for this task. Classic experiments have no Production traces.";
const COPY = /lined up row by row here|Some Classic answers aren't available/;
const ANSWERS = ["In transit to Seattle", "Out for delivery in Seattle"];
const reply = (result) => ({ data: { status: true, result } });

async function mount(saved, { missingRow = false } = {}) {
  vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
    media: query,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    matches: /min-width:\s*1440px/.test(query),
  }));
  get.mockImplementation(async (url) => {
    if (missingRow && url.includes("/task-compare/")) {
      throw { statusCode: 404, result: { message: "Row not found" } };
    }
    if (url.endsWith("/task-compare/review/")) return reply({ rows: {} });
    if (url.endsWith("/task-compare/")) {
      return reply({
        row: {
          id: ROW,
          label: "T1",
          title: ROW_TITLE,
          input_text: ROW_TITLE,
          expected_summary: "Say where the parcel is.",
          checks: [],
        },
        lanes: RUNS.map((id, i) => ({
          run_id: id,
          label: "Legacy",
          name: `Completed experiment ${i + 1}`,
          kind: "prompt",
          color_index: i,
          experiment_id: id.slice(7),
          sibling_run_ids: [id],
          dataset_version: null,
          ran_row: saved[i],
          not_run_reason: saved[i]
            ? null
            : "Experiment did not include this row",
          selected_trial: 1,
          trials: saved[i]
            ? [
                {
                  trial: 1,
                  outcome: "unknown",
                  final_answer: ANSWERS[i],
                  output: ANSWERS[i],
                  trace_id: null,
                  steps: [],
                  story: [],
                  scores: {},
                  checks: [],
                  no_trace_reason: "No trace was recorded",
                },
              ]
            : [],
        })),
      });
    }
    if (url.endsWith("/runs/"))
      return reply({ count: 0, offset: 0, has_more: false, results: [] });
    if (url.endsWith("/capabilities/")) return { data: { features: {} } };
    throw new Error(`Unexpected request: ${url}`);
  });
  const client = new QueryClient({
    queryCache: new QueryCache({ onError: handleError }),
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  const search = new URLSearchParams({ runs: RUNS.join(","), row: ROW });
  const { container } = render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={client}>
        <AuthContext.Provider value={{ user: { name: "Reviewer" } }}>
          <SnackbarProvider>
            <MemoryRouter initialEntries={[`${PATH}/compare/tasks?${search}`]}>
              <TaskCompareWorkspace datasetId={DATASET} />
              <LocationProbe />
            </MemoryRouter>
          </SnackbarProvider>
        </AuthContext.Provider>
      </QueryClientProvider>
    </ThemeProvider>,
  );
  if (missingRow) {
    await screen.findAllByText(
      /couldn’t load this task|couldn't load this task|Classic experiments can't be lined up/i,
    );
  } else {
    await within(screen.getByRole("banner")).findByText(ROW_TITLE);
  }
  return within(container);
}

function LocationProbe() {
  const { pathname, search } = useLocation();
  return (
    <div hidden data-testid="location">
      {pathname}
      {search}
    </div>
  );
}

// No inline return link in the body: the header's existing Experiments
// back button is the one way back, and it still goes to Experiments.
function expectOneExperimentsReturn(workspace) {
  expect
    .soft(workspace.queryByRole("link", { name: "Experiments" }))
    .toBeNull();
  const back = within(screen.getByRole("banner")).getAllByRole("button", {
    name: "Experiments",
  });
  expect(back).toHaveLength(1);
  fireEvent.click(back[0]);
  expect(screen.getByTestId("location")).toHaveTextContent(
    `${PATH}?tab=experiments`,
  );
}

function expectSettled(workspace) {
  expect
    .soft(
      workspace.queryAllByText(
        /didn’t run|didn't run|did not include this row/i,
      ),
    )
    .toHaveLength(0);
  expect
    .soft(
      screen.getByTestId("task-compare").querySelectorAll(".MuiSkeleton-root"),
    )
    .toHaveLength(0);
}

afterEach(() => {
  vi.restoreAllMocks();
  get.mockReset();
});

it("shows both saved answers from completed legacy experiments and settles the task rail", async () => {
  const workspace = await mount([true, true]);
  expectSettled(workspace);
  expect.soft(workspace.queryByText(COPY)).not.toBeInTheDocument();
  for (const answer of ANSWERS) {
    expect.soft(workspace.queryByText(answer)).toBeVisible();
  }
  const rail = workspace.queryByRole("complementary", { name: "Current task" });
  expect.soft(rail).toHaveTextContent(ROW_TITLE);
});

it("links to Experiments once when neither completed legacy experiment has a mapped answer", async () => {
  const workspace = await mount([false, false]);
  expectSettled(workspace);
  expect.soft(workspace.queryAllByText(COPY)).toHaveLength(1);
  expect.soft(workspace.queryByText(MISSING_LINE)).toBeVisible();
  expectOneExperimentsReturn(workspace);
});

it("keeps a saved legacy answer when the other lane cannot be lined up", async () => {
  const workspace = await mount([true, false]);
  expectSettled(workspace);
  expect.soft(workspace.queryByText(ANSWERS[0])).toBeVisible();
  expect.soft(workspace.queryAllByText(COPY)).toHaveLength(1);
  expect.soft(workspace.queryByText(PARTIAL_LINE)).toBeVisible();
  expectOneExperimentsReturn(workspace);
});

it("offers the Experiments link when a classic table row has no mapped example", async () => {
  const workspace = await mount([], { missingRow: true });
  expectSettled(workspace);
  expect.soft(workspace.queryAllByText(COPY)).toHaveLength(1);
  expect.soft(workspace.queryByText(MISSING_LINE)).toBeVisible();
  expect.soft(screen.queryAllByText("Row not found")).toHaveLength(0);
  expectOneExperimentsReturn(workspace);
});
