import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { SnackbarProvider } from "notistack";
import { MemoryRouter } from "react-router-dom";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { palette } from "src/theme/palette";
import { afterEach, expect, it, vi } from "vitest";
import TaskCompareWorkspace from "../TaskCompareWorkspace";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get },
}));

const id = (n) => `241c0000-0000-4000-8000-00000000000${n}`;
const dataset = id(1);
const runs = [2, 3].map((n, i) => ({
  run_id: id(n),
  kind: "execution",
  label: `#${i + 1}A`,
  name: `Run ${i + 1}`,
}));
const rows = [
  { title: "Parcel status", output: "In transit" },
  { title: "Parcel follow-up", output: "In transit" },
  { title: "Parcel photo", output: { kind: "image", url: "/parcel.png" } },
  { title: "Parcel call", output: { kind: "call", call_id: "parcel-call" } },
].map((row, i) => ({ ...row, id: id(4 + i), label: `T${i + 1}` }));
const unscored = "Ran · not scored";
const theme = createTheme({ palette: palette("light") });
const reply = (result) => ({ data: { status: true, result } });
let client;

function mount() {
  get.mockImplementation(async (url, { params } = {}) => {
    if (url.endsWith("/task-compare/review/")) return reply({ rows: {} });
    if (url.endsWith("/task-compare/")) {
      const { output, ...row } = rows.find((r) => r.id === params.row);
      return reply({
        row,
        lanes: runs.map((run) => ({
          ...run,
          ran_row: true,
          selected_trial: 1,
          trials: [
            {
              trial: 1,
              outcome: "unknown",
              output,
              checks: [{ key: "helpfulness", passed: null }],
              scores: { helpfulness: { status: "error", passed: null } },
            },
          ],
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
        rows: rows.map(({ id: row_id, label, title }) => ({
          row_id,
          label,
          title,
          cells: Object.fromEntries(
            runs.map(({ run_id }) => [
              run_id,
              { trials: [null], trace_summary: [{ status: "completed" }] },
            ]),
          ),
        })),
        total: rows.length,
        pagination: { page: 0, has_more: false },
        scope: { complete: true },
      });
    if (url.endsWith("/results/analysis/")) return reply({ root_causes: [] });
    if (url.endsWith("/capabilities/")) return { data: { features: {} } };
    throw new Error(`Unexpected request: ${url}`);
  });
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const search = new URLSearchParams({
    runs: runs.map((r) => r.run_id).join(","),
    row: rows[0].id,
    rail: "all",
  });
  render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={client}>
        <AuthContext.Provider value={{ user: { name: "Reviewer" } }}>
          <SnackbarProvider>
            <MemoryRouter
              initialEntries={[
                `/dashboard/develop/${dataset}/compare/tasks?${search}`,
              ]}
            >
              <TaskCompareWorkspace datasetId={dataset} />
            </MemoryRouter>
          </SnackbarProvider>
        </AuthContext.Provider>
      </QueryClientProvider>
    </ThemeProvider>,
  );
}

afterEach(() => {
  cleanup();
  client?.clear();
  localStorage.clear();
  get.mockReset();
});

const taskPage = () => within(screen.getByRole("banner"));
const runArea = () => within(screen.getByRole("region", { name: "Runs" }));

function expectBothVerdicts() {
  const verdicts = runArea().queryAllByText(unscored);
  expect(verdicts).toHaveLength(runs.length);
  verdicts.forEach((verdict) => expect(verdict).toBeVisible());
}

it.each([
  ["Graph", rows[1]],
  ["media answers", rows[2]],
  ["Call", rows[3]],
])(
  "keeps the same unscored verdicts when a second task opens in %s",
  async (view, row) => {
    mount();
    await taskPage().findByText(rows[0].title);
    expectBothVerdicts();

    const rowButton = await screen.findByRole("button", {
      name: `${row.label} · ${row.title}`,
    });
    for (const run of runs) {
      const label = `${run.label} · ${unscored}`;
      expect(within(rowButton).getByLabelText(label)).toBeInTheDocument();
      expect(
        within(
          screen.getByRole("button", {
            name: `${rows[0].label} · ${rows[0].title}`,
          }),
        ).getByLabelText(label),
      ).toBeInTheDocument();
    }
    fireEvent.click(rowButton);
    await taskPage().findByText(row.title);

    if (view === "Graph") {
      expectBothVerdicts();
      fireEvent.click(runArea().getByRole("button", { name: "Graph" }));
      expect(runArea().getByTestId("tc-graph")).toBeVisible();
    } else if (view === "media answers") {
      expect(runArea().getByTestId("tc-media-answers")).toBeVisible();
    } else {
      expect(
        runArea().getByRole("button", { name: "Call", pressed: true }),
      ).toBeVisible();
    }
    expectBothVerdicts();
  },
);
