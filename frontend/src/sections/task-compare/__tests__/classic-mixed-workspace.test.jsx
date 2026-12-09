import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { palette } from "src/theme/palette";
import { afterEach, expect, it, vi } from "vitest";
import TaskCompareWorkspace from "../TaskCompareWorkspace";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get },
}));

const DATASET = "241c0000-0000-4000-8000-000000000001";
const ROW = "241c0000-0000-4000-8000-000000000002";
const CLASSIC = ["003", "004"].map(
  (suffix) => `legacy:241c0000-0000-4000-8000-000000000${suffix}`,
);
const NATIVE = ["005", "006"].map((suffix, i) => ({
  run_id: `241c0000-0000-4000-8000-000000000${suffix}`,
  experiment_id: DATASET,
  label: `Native ${i + 1}`,
  kind: "sdk",
}));
const TASK_TITLE = "Invoice instructions · task 1";
const MISSING_NOTICE =
  "Classic experiments can't be lined up row by row here. Classic experiments have no Production traces.";
const MIXED_NOTICE =
  "Classic experiments can't be shown as lanes, so they're left out of this comparison.";
const REPORT = /\d+ of \d+ steps? match/;
const PATH = `/dashboard/develop/${DATASET}`;
const reply = (result) => ({ data: { status: true, result } });

function Dataset() {
  const { search } = useLocation();
  return new URLSearchParams(search).get("tab") === "experiments" ? (
    <h1>Dataset experiments</h1>
  ) : null;
}

function mount({
  width = 1440,
  mode = "light",
  runIds = CLASSIC,
  title = TASK_TITLE,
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
  const runs = NATIVE.filter(({ run_id }) => runIds.includes(run_id));
  get.mockImplementation(async (url) => {
    if (url.endsWith("/task-compare/review/")) return reply({ rows: {} });
    if (url.endsWith("/task-compare/")) {
      return reply({
        row: { id: ROW, label: ROW, title, checks: [] },
        lanes: runs.map((run) => ({
          ...run,
          ran_row: true,
          selected_trial: 1,
          trials: [
            {
              trial: 1,
              outcome: "unknown",
              steps: [
                {
                  n: 1,
                  type: "tool_call",
                  name: "Find invoice",
                  output: "Sent",
                },
              ],
            },
          ],
        })),
      });
    }
    if (url.endsWith("/runs/")) return reply({ results: runs });
    if (url.endsWith("/results/")) {
      return reply({ rows: [], total: 0, scope: { complete: true } });
    }
    if (url.endsWith("/results/analysis/")) return reply({ root_causes: [] });
    if (url.endsWith("/capabilities/")) return { data: { features: {} } };
    throw new Error(`Unexpected request: ${url}`);
  });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  const search = new URLSearchParams({ runs: runIds.join(","), row: ROW });
  render(
    <ThemeProvider theme={createTheme({ palette: palette(mode) })}>
      <QueryClientProvider client={client}>
        <AuthContext.Provider value={{ user: { name: "Reviewer" } }}>
          <SnackbarProvider>
            <MemoryRouter initialEntries={[`${PATH}/compare/tasks?${search}`]}>
              <Routes>
                <Route
                  path={`${PATH}/compare/tasks`}
                  element={<TaskCompareWorkspace datasetId={DATASET} />}
                />
                <Route path={PATH} element={<Dataset />} />
              </Routes>
            </MemoryRouter>
          </SnackbarProvider>
        </AuthContext.Provider>
      </QueryClientProvider>
    </ThemeProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  get.mockReset();
});

it.each([
  [1440, "light"],
  [1440, "dark"],
  [390, "light"],
])(
  "shows a named Classic empty state at %i px in %s mode",
  async (width, mode) => {
    mount({ width, mode });
    const header = within(screen.getByRole("banner"));
    expect(await header.findByText(MISSING_NOTICE)).toBeVisible();
    expect(screen.getAllByText(MISSING_NOTICE)).toHaveLength(1);
    expect
      .soft(header.getByTestId("tc-task-title").textContent)
      .toBe(TASK_TITLE);

    const body = within(screen.getByRole("region", { name: "Runs" }));
    expect
      .soft(
        body.queryByRole("heading", {
          name: "No lanes for these Classic experiments",
        }),
      )
      .toBeVisible();
    expect
      .soft(
        body.queryByText(
          "Go back to Experiments to choose another comparison.",
        ),
      )
      .toBeVisible();
    expect(body.queryByText(/Production traces/)).not.toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", { name: "Experiments", exact: true }),
    );
    expect(
      await screen.findByRole("heading", { name: "Dataset experiments" }),
    ).toBeVisible();
  },
);

it("uses Task when the Classic title and label are both identifiers", async () => {
  mount({ title: ROW });
  expect(await screen.findByText(MISSING_NOTICE)).toBeVisible();
  expect(screen.getByTestId("tc-task-title").textContent).toBe("Task");
});

it("shows the native steps without a match count in a one-lane comparison", async () => {
  mount({ runIds: [CLASSIC[0], NATIVE[0].run_id] });
  expect(
    await screen.findByRole("button", { name: "Actions for Native 1" }),
  ).toBeVisible();
  expect(screen.getByText(MIXED_NOTICE)).toBeVisible();
  expect(
    screen.getByRole("button", { name: /step 1.*Find invoice/i }),
  ).toBeVisible();
  expect(screen.queryByText(REPORT)).not.toBeInTheDocument();
});

it("keeps the match count in a two-lane comparison", async () => {
  mount({ runIds: NATIVE.map(({ run_id }) => run_id) });
  expect(await screen.findByText(REPORT)).toBeVisible();
});
