import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { SnackbarProvider } from "notistack";
import { MemoryRouter } from "react-router-dom";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { useCommandStore } from "src/sections/common/CommandPalette/commandRegistry";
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
const RUNS = [
  "241c0000-0000-4000-8000-000000000003",
  "241c0000-0000-4000-8000-000000000004",
];
const CLASSIC_RUNS = RUNS.map((id) => `legacy:${id}`);
const SOURCE_REF = "chat-1052";
const PRODUCTION = `session:${SOURCE_REF}`;
const NOTE =
  "Production comparison isn't available for classic experiments (they have no production traces).";
// The one Classic notice (SPEC §3 Step 24); TopBar is its only writer.
const PENDING_LINE =
  "Lanes aren't available for Classic experiments. Classic experiments have no Production traces.";
const SAVED_COPY =
  "Classic experiments show saved answers only. Analysis and Matrix need run records. Classic experiments have no Production traces.";
const UNAVAILABLE_COPY =
  "Classic experiments can't be lined up row by row here. Classic experiments have no Production traces.";
const NO_PRODUCTION = /Classic experiments have no Production traces/;
const TITLE = "Where is my parcel?";
const theme = createTheme({ palette: palette("light") });
const reply = (result) => ({ data: { status: true, result } });

async function mountCompare({
  runs = CLASSIC_RUNS,
  kind = "sdk",
  missingRow = false,
  sourceRef = SOURCE_REF,
} = {}) {
  vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
    media: query,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    matches: /min-width:\s*1440px/.test(query),
  }));
  const runOf = (id, index) => ({
    run_id: id,
    label: id === PRODUCTION ? "Production" : `Run ${index + 1}`,
    name: `Experiment ${index + 1}`,
    kind: id.startsWith("legacy:")
      ? "prompt"
      : id === PRODUCTION
        ? "production"
        : kind,
  });
  const results = runs.filter((id) => RUNS.includes(id)).map(runOf);
  get.mockImplementation(async (url, { params } = {}) => {
    if (url.endsWith("/task-compare/review/")) return reply({ rows: {} });
    if (url.endsWith("/task-compare/")) {
      if (missingRow) throw { statusCode: 404 };
      return reply({
        row: {
          id: ROW,
          label: "T1",
          title: TITLE,
          checks: [],
          source: sourceRef ? { ref: sourceRef } : null,
        },
        lanes: params.runs.split(",").map((id, index) => ({
          ...runOf(id, index),
          ran_row: true,
          selected_trial: 1,
          trials: [
            {
              trial: 1,
              outcome: "unknown",
              final_answer: `Answer ${index + 1}`,
            },
          ],
        })),
      });
    }
    if (url.endsWith("/runs/"))
      return reply({
        count: results.length,
        offset: 0,
        has_more: false,
        results,
      });
    if (url.endsWith("/results/"))
      return reply({ rows: [], count: 0, offset: 0, has_more: false });
    if (url.endsWith("/results/analysis/")) return reply({ root_causes: [] });
    if (url.endsWith("/capabilities/")) return { data: { features: {} } };
    throw new Error(`Unexpected request: ${url}`);
  });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  const search = new URLSearchParams({ runs: runs.join(","), row: ROW });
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
  const header = screen.getByRole("banner");
  if (missingRow) await screen.findByText(UNAVAILABLE_COPY);
  else await within(header).findByText(TITLE);
  return header;
}

afterEach(() => {
  vi.restoreAllMocks();
  get.mockReset();
});

it.each([
  {
    state: "saved answers",
    missingRow: false,
    sourceRef: null,
    statusCopy: SAVED_COPY,
  },
  {
    state: "no example",
    missingRow: true,
    sourceRef: null,
    statusCopy: UNAVAILABLE_COPY,
  },
])(
  "folds the Production note into the one header notice for classic compare with $state",
  async ({ missingRow, sourceRef, statusCopy }) => {
    const header = await mountCompare({ missingRow, sourceRef });
    expect(screen.queryByText(NOTE)).toBeNull();
    const notice = within(header).getByText(statusCopy);
    expect(notice).toBeVisible();
    expect(notice.closest("[data-lane-picker]")).toBeNull();
    expect(screen.getAllByText(NO_PRODUCTION)).toEqual([notice]);
    expect(
      within(header.nextElementSibling).queryByText(NO_PRODUCTION),
    ).toBeNull();
  },
);

it.each([
  { state: "saved answers", lanesLine: SAVED_COPY },
  { state: "no example", missingRow: true, lanesLine: UNAVAILABLE_COPY },
  {
    state: "mixed runs",
    runs: [RUNS[0], CLASSIC_RUNS[1]],
    lanesLine:
      "Classic experiments can't be shown as lanes, so they're left out of this comparison.",
  },
])(
  "replaces the Lanes picker with plain header text for classic compare with $state",
  async ({ missingRow, runs, lanesLine }) => {
    const header = await mountCompare({ missingRow, runs });
    const line = within(header).getByText(lanesLine);
    expect(screen.getAllByText(lanesLine)).toEqual([line]);
    expect(line).toBeVisible();
    expect(
      line.closest("button, a, [role], [tabindex], [data-action-bar]"),
    ).toBeNull();
    expect(header.querySelector("[data-lane-picker-btn]")).toBeNull();
    const labels = Object.values(useCommandStore.getState().sources)
      .flat()
      .map((command) => command.label);
    expect(labels).not.toContain("Edit lanes");
    expect(labels).not.toContain(lanesLine);
    expect(labels).toContain("Blind review");
  },
);

it.each(["sdk", "exec"])(
  "keeps the picker and the Production checkbox in %s compare",
  async (kind) => {
    const header = await mountCompare({ runs: [...RUNS, PRODUCTION], kind });
    expect(screen.queryByText(PENDING_LINE)).not.toBeInTheDocument();
    expect(screen.queryByText(/Classic experiments/)).not.toBeInTheDocument();
    fireEvent.click(within(header).getByRole("button", { name: "Lanes" }));
    const picker = within(document.querySelector("[data-lane-picker]"));
    expect(
      picker.getByRole("checkbox", { name: `Production · ${SOURCE_REF}` }),
    ).toBeChecked();
    expect(screen.queryByText(NOTE)).not.toBeInTheDocument();
    expect(picker.getByText("3 shown · up to 4")).toBeVisible();
  },
);
