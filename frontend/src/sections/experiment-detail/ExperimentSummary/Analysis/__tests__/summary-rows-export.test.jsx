/* eslint-disable react/prop-types */
// TH-4475 (DSX Summary): "All rows with eval results" opens the same
// results export as the Data tab's Download…, so the file carries the
// columns the page shows, not the legacy /experiments/v2/<id>/download/ file.
import React from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { endpoints } from "src/utils/axios";

const h = vi.hoisted(() => ({ get: vi.fn(), Null: () => null }));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: h.get },
}));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: () => {},
  handleOnDocsClicked: () => {},
  Events: {},
  PropertyName: {},
}));
vi.mock("src/components/iconify", () => ({ default: h.Null }));
vi.mock("src/sections/common/ux/toast", () => ({
  default: () => {},
  notify: () => {},
}));
vi.mock("src/sections/common/ux/useShortcuts", () => ({
  default: () => {},
  openShortcutSheet: () => {},
}));
vi.mock("src/sections/common/CommandPalette/commandRegistry", () => ({
  useRegisterCommands: () => {},
}));
vi.mock("src/sections/common/Runs/BaselinePicker", () => ({ default: h.Null }));
vi.mock("src/sections/common/Runs/RunPickerPopover", () => ({
  default: h.Null,
}));
vi.mock("src/sections/develop-detail/Review/StartReviewDialog", () => ({
  default: h.Null,
}));
vi.mock("src/sections/falcon-ai/helpers/openFalconAnalysis", () => ({
  openFalconAnalysis: () => {},
}));
vi.mock("src/api/develop/review", () => ({
  useExperimentReviewQueues: () => ({ data: [] }),
}));
vi.mock("src/sections/develop-detail/Review/useStartRegressionReview", () => ({
  useStartRegressionReview: () => ({
    existing: () => null,
    start: () => {},
    busy: false,
  }),
}));
vi.mock("src/api/develop/runs", () => ({
  useDatasetRuns: () => ({ data: { results: [] } }),
}));
// jsdom has no layout, so the real bar folds everything into hidden
// measuring copies: list the More menu's items directly.
vi.mock("src/sections/common/ux/oneview", async (original) => ({
  ...(await original()),
  ActionBar: ({ actions }) => (
    <div>
      {actions
        .find((a) => a.id === "more")
        .menu.map((m) => (
          <button
            key={m.id}
            disabled={Boolean(m.disabled)}
            onClick={() => m.run()}
          >
            {m.label}
          </button>
        ))}
    </div>
  ),
}));
vi.mock("../../../experiment-context", () => ({
  useExperimentDetailContext: () => ({ setChooseWinnerOpen: () => {} }),
}));

import SummaryToolbar from "../SummaryToolbar";

const theme = createTheme({ palette: palette("light") });
const analysis = {
  runs: [
    { run_id: "r1", label: "#1", experiment_name: "exp" },
    { run_id: "r2", label: "#2", experiment_name: "exp" },
  ],
  metrics: [],
  examples_total: 1,
  baseline_run_id: "r1",
};

beforeEach(() => {
  h.get.mockReset();
  h.get.mockImplementation(async () => ({
    data: {
      result: {
        total: 1,
        rows: [{ example_id: "e1" }],
        summary: { runs: [{ run_id: "r1" }, { run_id: "r2" }] },
      },
    },
  }));
  window.matchMedia =
    window.matchMedia ||
    ((query) => ({
      matches: false,
      media: query,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
    }));
});
afterEach(cleanup);

it("opens the results export for 'All rows with eval results' and never reads the legacy download", async () => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={["/experiments/exp-1/summary"]}>
          <Routes>
            <Route
              path="/experiments/:experimentId/summary"
              element={
                <SummaryToolbar
                  mode="experiment"
                  datasetId="ds-1"
                  analysis={analysis}
                  runIds={["r1", "r2"]}
                  baselineId="r1"
                />
              }
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
  fireEvent.click(
    await screen.findByRole("button", {
      name: "Download CSV: All rows with eval results",
    }),
  );
  const all = await screen.findByTestId("results-export-scope-all");
  await waitFor(() => expect(all.querySelector("input").checked).toBe(true));
  await waitFor(() => expect(h.get).toHaveBeenCalled());
  expect(h.get).not.toHaveBeenCalledWith(
    endpoints.develop.experiment.downloadExperiment("exp-1"),
    expect.anything(),
  );
  expect(h.get).toHaveBeenCalledWith(
    endpoints.develop.datasetRuns.results("ds-1"),
    expect.anything(),
  );
});
