import React from "react";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { MemoryRouter } from "react-router-dom";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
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
const ROW_TITLE = "Where is my parcel?";
const EXPECTED = "Say where the parcel is.";
const COPY_ID = { name: new RegExp(`^Copy task id ${ROW}$`, "i") };
const EXPECTED_TRIGGER = { name: /^Expected:/i };
const theme = createTheme({ palette: palette("light") });
const reply = (result) => ({ data: { status: true, result } });

async function mount({ width = 1440, missingRow = false } = {}) {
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
  get.mockImplementation(async (url) => {
    if (url.endsWith("/task-compare/review/")) return reply({ rows: {} });
    if (url.endsWith("/task-compare/")) {
      if (missingRow) {
        throw { statusCode: 404, result: { message: "Row not found" } };
      }
      return reply({
        row: {
          id: ROW,
          label: "T1",
          title: ROW_TITLE,
          input_text: ROW_TITLE,
          expected_summary: EXPECTED,
          checks: [],
        },
        lanes: [],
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
  const path = `/dashboard/develop/${DATASET}/compare/tasks?${search}`;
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
  const header = within(screen.getByRole("banner"));
  if (missingRow) {
    await screen.findByText(
      "Classic experiments can't be lined up row by row here. Classic experiments have no Production traces.",
    );
  } else {
    await header.findByText(ROW_TITLE);
  }
  return header;
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  get.mockReset();
});

it.each([1440, 390])(
  "keeps the task ID and Expected available without an example at %i px",
  async (width) => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    const header = await mount({ width, missingRow: true });
    const copyId = header.queryByRole("button", COPY_ID);
    const expected = header.queryByRole("button", EXPECTED_TRIGGER);

    expect.soft(copyId, "Copy task ID control").toBeInTheDocument();
    expect.soft(expected, "Expected trigger").toBeInTheDocument();

    if (copyId) {
      await act(async () => fireEvent.click(copyId));
      expect(writeText).toHaveBeenCalledWith(ROW);
    }
    if (expected) {
      fireEvent.click(expected);
      expect(
        await screen.findByText(
          "This row has no example, so there is nothing expected to show.",
        ),
      ).toBeVisible();
    }
  },
);

it("shows the task ID and expected summary for a normal row", async () => {
  const header = await mount();
  expect(header.getByRole("button", COPY_ID)).toBeVisible();
  fireEvent.click(header.getByRole("button", EXPECTED_TRIGGER));
  expect(await screen.findByText(EXPECTED)).toBeVisible();
});
