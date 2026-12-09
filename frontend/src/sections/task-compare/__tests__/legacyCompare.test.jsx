import React from "react";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { handleError } from "src/utils/queryErrorHandler";
import { beforeEach, describe, expect, it, vi } from "vitest";
import TaskCompareWorkspace from "../TaskCompareWorkspace";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { get } };
});

const DATASET = "1e700000-0000-4000-8000-000000000001";
const ROW = "1e700000-0000-4000-8000-000000000002";
const RUNS = [
  "1e700000-0000-4000-8000-000000000003",
  "1e700000-0000-4000-8000-000000000004",
];
const LEGACY_RUNS = RUNS.map((id) => `legacy:${id}`);
const PATH = `/dashboard/develop/${DATASET}`;
const ANALYSIS_PATH = `/model-hub/datasets/${DATASET}/results/analysis/`;
const INVALID_RUNS = "runs must contain UUIDs.";
const theme = createTheme({ palette: palette("light") });
const reply = (result) => ({ data: { status: true, result } });
const analysisCalls = () =>
  get.mock.calls.filter(([url]) => url === ANALYSIS_PATH);

function CurrentLocation() {
  const { pathname, search } = useLocation();
  return <div data-testid="destination">{pathname + search}</div>;
}

function mount(runIds, from) {
  const isClassic = runIds.every((id) => id.startsWith("legacy:"));
  get.mockImplementation(async (url, { params } = {}) => {
    if (url === ANALYSIS_PATH) {
      if (!params.runs.split(",").every((id) => RUNS.includes(id))) {
        throw {
          statusCode: 400,
          result: {
            runs: [INVALID_RUNS],
            baseline: ["Ensure this field has no more than 36 characters."],
          },
        };
      }
      return reply({ root_causes: [] });
    }
    if (url.endsWith("/task-compare/review/")) return reply({ rows: {} });
    if (url.endsWith("/task-compare/")) {
      return reply({
        row: { row_id: ROW, label: "T1", title: "Delivery question" },
        lanes: runIds.map((id, i) => ({
          run_id: id,
          name: `Experiment ${i + 1}`,
          label: isClassic ? "Legacy" : `#${i + 1}A`,
          kind: isClassic ? "prompt" : "code",
          ran_row: true,
          trials: [
            { trial: 1, outcome: "unknown", final_answer: `Answer ${i + 1}` },
          ],
        })),
      });
    }
    if (url.endsWith("/runs/")) {
      return reply({ count: 0, offset: 0, has_more: false, results: [] });
    }
    if (url.endsWith("/capabilities/")) return { data: { features: {} } };
    throw new Error(`Unexpected request: ${url}`);
  });
  const client = new QueryClient({
    queryCache: new QueryCache({ onError: handleError }),
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  const search = new URLSearchParams({
    runs: runIds.join(","),
    row: ROW,
    inspect: "answers",
  });
  if (from) search.set("from", from);
  render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={client}>
        <AuthContext.Provider value={{ user: { name: "Reviewer" } }}>
          <SnackbarProvider>
            <MemoryRouter initialEntries={[`${PATH}/compare/tasks?${search}`]}>
              <Routes>
                <Route
                  path={`${PATH}/compare/tasks`}
                  element={<TaskCompareWorkspace datasetId={DATASET} />}
                />
                <Route path="*" element={<CurrentLocation />} />
              </Routes>
            </MemoryRouter>
          </SnackbarProvider>
        </AuthContext.Provider>
      </QueryClientProvider>
    </ThemeProvider>,
  );
}

beforeEach(() => {
  get.mockReset();
});

describe("classic Side by side compare", () => {
  it("renders the saved answers without requesting analysis or showing an error toast", async () => {
    mount(LEGACY_RUNS);
    expect(await screen.findByText("Delivery question")).toBeVisible();
    expect(
      (await screen.findAllByText("Answer 1")).some((el) => el.textContent),
    ).toBe(true);
    await act(async () => {});
    expect.soft(analysisCalls()).toHaveLength(0);
    expect
      .soft(screen.queryByText(new RegExp(INVALID_RUNS)))
      .not.toBeInTheDocument();
  });

  it.each([undefined, `${PATH}/compare/matrix?row=${ROW}`])(
    "returns to Experiments instead of a Matrix with no runs (origin: %s)",
    async (from) => {
      mount(LEGACY_RUNS, from);
      expect(await screen.findByText("Delivery question")).toBeVisible();
      expect(
        screen.queryByRole("button", { name: "Matrix", exact: true }),
      ).not.toBeInTheDocument();
      expect(
        within(screen.getByRole("banner")).getByText(
          /^Classic experiments show saved answers only\. Analysis and Matrix need run records\./,
        ),
      ).toBeVisible();
      fireEvent.click(
        screen.getByRole("button", { name: "Experiments", exact: true }),
      );
      expect(screen.getByTestId("destination")).toHaveTextContent(
        `${PATH}?tab=experiments`,
      );
    },
  );

  it("still requests analysis for an execution pair and keeps its Matrix origin", async () => {
    const from = `${PATH}/compare/matrix?runs=${RUNS.join(",")}`;
    mount(RUNS, from);
    expect(await screen.findByText("Delivery question")).toBeVisible();
    await waitFor(() => expect(analysisCalls()).toHaveLength(1));
    expect(analysisCalls()[0][1].params).toMatchObject({
      runs: RUNS.join(","),
      baseline: RUNS[0],
      include: "root_causes",
    });
    fireEvent.click(
      screen.getByRole("button", { name: "Matrix", exact: true }),
    );
    expect(screen.getByTestId("destination")).toHaveTextContent(from);
  });
});
