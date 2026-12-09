// Classic Side by side never shows raw UUIDs or legacy ids as its page title,
// lane header label, or copy-link toast (A6: raw ids are never content).
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { palette } from "src/theme/palette";
import { afterEach, describe, expect, it, vi } from "vitest";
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
const COL = "3f2a9c1e-7b4d-4e8a-9f0b-1c2d3e4f5a6b";
const CLASSIC = ["003", "004"].map(
  (suffix) => `legacy:241c0000-0000-4000-8000-000000000${suffix}`,
);
const NATIVE = [
  {
    run_id: "241c0000-0000-4000-8000-000000000005",
    experiment_id: DATASET,
    label: "Native 1",
    name: "Support prompt native",
    kind: "sdk",
  },
];
const TASK_TITLE = "Invoice instructions · task 1";
const MISSING_NOTICE =
  "Classic experiments can't be lined up row by row here. Classic experiments have no Production traces.";
const PATH = `/dashboard/develop/${DATASET}`;
const reply = (result) => ({ data: { status: true, result } });

function mount({
  runIds = CLASSIC,
  rowLabel = ROW,
  title = TASK_TITLE,
  lanes,
} = {}) {
  vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
    media: query,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    matches: [...query.matchAll(/\((min|max)-width:\s*([\d.]+)px\)/g)].every(
      ([, bound, px]) => (bound === "min" ? 1440 >= +px : 1440 <= +px),
    ),
  }));
  const nativeRuns = NATIVE.filter(({ run_id }) => runIds.includes(run_id));
  const payloadLanes =
    lanes ??
    nativeRuns.map((run) => ({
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
    }));

  get.mockImplementation(async (url) => {
    if (url.endsWith("/task-compare/review/")) return reply({ rows: {} });
    if (url.endsWith("/task-compare/")) {
      return reply({
        row: { id: ROW, label: rowLabel, title, checks: [] },
        lanes: payloadLanes,
      });
    }
    if (url.endsWith("/runs/")) return reply({ results: nativeRuns });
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
    <ThemeProvider theme={createTheme({ palette: palette("light") })}>
      <QueryClientProvider client={client}>
        <AuthContext.Provider value={{ user: { name: "Reviewer" } }}>
          <SnackbarProvider>
            <MemoryRouter initialEntries={[`${PATH}/compare/tasks?${search}`]}>
              <Routes>
                <Route
                  path={`${PATH}/compare/tasks`}
                  element={<TaskCompareWorkspace datasetId={DATASET} />}
                />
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
  vi.unstubAllGlobals();
  get.mockReset();
  enqueueSnackbar.mockReset();
});

describe("Classic Side by side titles never show raw ids", () => {
  it("strips a raw row id from the mixed Classic Side by side page title", async () => {
    mount({ runIds: [CLASSIC[0], NATIVE[0].run_id] });
    expect(
      await screen.findByRole("button", { name: "Actions for Support prompt native" }),
    ).toBeVisible();
    const title = screen.getByTestId("tc-task-title");
    expect(title.textContent).toBe(TASK_TITLE);
    expect(title.textContent).not.toMatch(/241c0000-/i);
  });

  it("uses Task when mixed Classic Side by side has raw ids for both label and title", async () => {
    mount({ runIds: [CLASSIC[0], NATIVE[0].run_id], title: ROW });
    expect(
      await screen.findByRole("button", { name: "Actions for Support prompt native" }),
    ).toBeVisible();
    const title = screen.getByTestId("tc-task-title");
    expect(title.textContent).toBe("Task");
    expect(title.textContent).not.toMatch(/241c0000-/i);
  });

  it("unwraps a snapshot json title with raw column ids in Classic Side by side", async () => {
    mount({
      runIds: CLASSIC,
      title: JSON.stringify({ [COL]: "Where is my parcel?" }),
    });
    expect(await screen.findByText(MISSING_NOTICE)).toBeVisible();
    const title = screen.getByTestId("tc-task-title");
    expect(title.textContent).toBe("Where is my parcel?");
    expect(title.textContent).not.toMatch(/3f2a9c1e/i);
  });

  it("keeps experiment names without raw lane ids when a lane label is a raw id", async () => {
    mount({
      runIds: CLASSIC,
      lanes: [
        {
          run_id: CLASSIC[0],
          label: CLASSIC[0],
          name: "Support prompt classic",
          kind: "prompt",
          ran_row: true,
          selected_trial: 1,
          trials: [
            { trial: 1, outcome: "unknown", final_answer: "Classic reply 1" },
          ],
        },
        {
          run_id: CLASSIC[1],
          label: "Legacy",
          name: "Support prompt classic v2",
          kind: "prompt",
          ran_row: true,
          selected_trial: 1,
          trials: [
            { trial: 1, outcome: "unknown", final_answer: "Classic reply 2" },
          ],
        },
      ],
    });
    expect(
      await screen.findByRole("button", {
        name: "Actions for Support prompt classic",
      }),
    ).toBeVisible();
    const runs = screen.getByRole("region", { name: "Runs" });
    expect(runs.textContent).toContain("Support prompt classic");
    expect(runs.textContent).not.toMatch(/241c0000-/i);
  });

  it("omits raw row ids from the copy link notice in Classic Side by side", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    mount({ runIds: [CLASSIC[0], NATIVE[0].run_id] });
    expect(
      await screen.findByRole("button", { name: "Actions for Support prompt native" }),
    ).toBeVisible();
    const header = within(screen.getByRole("banner"));
    // jsdom lays the header out at width 0, so the action bar folds Copy link
    // into More actions; open that menu and use its Copy link item.
    fireEvent.click(header.getByRole("button", { name: "More actions" }));
    await act(async () => {
      fireEvent.click(await screen.findByRole("menuitem", { name: "Copy link" }));
    });
    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalled());
    expect(enqueueSnackbar.mock.calls[0][0]).toContain(TASK_TITLE);
    expect(enqueueSnackbar.mock.calls[0][0]).not.toMatch(/241c0000-/i);
  });
});
