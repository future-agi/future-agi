import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { SnackbarProvider } from "notistack";
import { MemoryRouter } from "react-router-dom";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { palette } from "src/theme/palette";
import { afterEach, expect, it, vi } from "vitest";
import LanePicker from "../LanePicker";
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
const SOURCE_REF = "chat-1052";
const NOTE =
  "Production comparison isn't available for classic experiments (they have no production traces).";
const SAVED_LINE =
  "Classic experiments show saved answers only. Analysis and Matrix need run records. Classic experiments have no Production traces.";
const ANSWER = "Saved answer from experiment";
const theme = createTheme({ palette: palette("light") });
const reply = (result) => ({ data: { status: true, result } });

async function mountLegacyWithSource() {
  vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
    media: query,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    matches: /min-width:\s*1440px/.test(query),
  }));
  get.mockImplementation(async (url) => {
    if (url.endsWith("/task-compare/review/")) return reply({ rows: {} });
    if (url.endsWith("/task-compare/")) {
      return reply({
        row: {
          id: ROW,
          label: "T1",
          title: "Where is my parcel?",
          checks: [],
          source: { ref: SOURCE_REF },
        },
        lanes: RUNS.map((id, i) => {
          const n = i + 1;
          return {
            run_id: id,
            label: `Legacy ${n}`,
            name: `Completed experiment ${n}`,
            kind: "prompt",
            color_index: n - 1,
            ran_row: true,
            selected_trial: 1,
            trials: [
              { trial: 1, outcome: "unknown", final_answer: `${ANSWER} ${n}` },
            ],
          };
        }),
      });
    }
    if (url.endsWith("/runs/"))
      return reply({ count: 0, offset: 0, has_more: false, results: [] });
    if (url.endsWith("/results/"))
      return reply({ rows: [], count: 0, offset: 0, has_more: false });
    if (url.endsWith("/capabilities/")) return { data: { features: {} } };
    throw new Error(`Unexpected request: ${url}`);
  });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  const search = new URLSearchParams({ runs: RUNS.join(","), row: ROW });
  render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={client}>
        <AuthContext.Provider value={{ user: { name: "Reviewer" } }}>
          <SnackbarProvider>
            <MemoryRouter
              initialEntries={[
                `/dashboard/develop/${DATASET}/compare/tasks?${search}`,
              ]}
            >
              <TaskCompareWorkspace datasetId={DATASET} />
            </MemoryRouter>
          </SnackbarProvider>
        </AuthContext.Provider>
      </QueryClientProvider>
    </ThemeProvider>,
  );
  await screen.findByText(`${ANSWER} 1`);
}

function openPicker() {
  fireEvent.click(screen.getByRole("button", { name: "Lanes" }));
  return within(document.querySelector("[data-lane-picker]"));
}

function expectShown(picker, count) {
  expect(picker.getByText(`${count} shown · up to 4`)).toBeVisible();
  expect(
    picker.queryAllByRole("checkbox", {
      checked: true,
      name: /^(Lane |Production)/,
    }),
  ).toHaveLength(count);
}

afterEach(() => {
  vi.restoreAllMocks();
  get.mockReset();
});

it("explains why Production cannot be shown for a classic task with a source", async () => {
  await mountLegacyWithSource();
  expect(screen.queryByText(NOTE)).not.toBeInTheDocument();
  expect(
    within(screen.getByRole("banner")).getByText(SAVED_LINE),
  ).toBeVisible();
  expect(
    screen.getAllByText(/Classic experiments have no Production traces/),
  ).toHaveLength(1);
  expect(
    screen.queryByRole("button", { name: "Lanes" }),
  ).not.toBeInTheDocument();
  expect(
    screen.queryByRole("checkbox", { name: /^Production/ }),
  ).not.toBeInTheDocument();
});

it.each(["sdk", "exec"])(
  "keeps the Production checkbox for %s runs",
  (kind) => {
    const productionId = `session:${SOURCE_REF}`;
    render(
      <ThemeProvider theme={theme}>
        <LanePicker
          runs={[{ run_id: "run-1", label: "R1", name: "First run", kind }]}
          laneIds={["run-1", productionId]}
          onChange={vi.fn()}
          sort="matrix"
          sourceRef={SOURCE_REF}
          productionId={productionId}
        />
      </ThemeProvider>,
    );
    const picker = openPicker();
    expect(picker.getByRole("checkbox", { name: /^Production/ })).toBeChecked();
    expect(picker.queryByText(NOTE)).not.toBeInTheDocument();
    expectShown(picker, 2);
  },
);
