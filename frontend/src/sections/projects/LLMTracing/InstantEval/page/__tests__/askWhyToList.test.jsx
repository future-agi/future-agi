import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

// One click from Ask's rail to the list of change explanations, through
// the real path resolver and the real list page: only the HTTP answer is
// faked. This fails until the backend change that adds the list read has
// regenerated the contract on this branch's base.

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureAllowed: () => ({
    allowed: true,
    reasonCode: null,
    isLoading: false,
    isError: false,
  }),
  useFeatureDenied: () => false,
}));
vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useSafeAuthContext: () => ({ role: "workspace_member" }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isCloud: false }),
}));
vi.mock("../../useInstantEval", async (importOriginal) => ({
  ...(await importOriginal()),
  useInstantEvalHistory: () => ({
    runs: [],
    isLoading: false,
    isError: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

import axios from "src/utils/axios";
import { getContractedApiMethods } from "src/api/contracts/api-surface";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import { setInsightsHubOverride } from "src/sections/insights-hub/insightsHubFlag";
import { setWhyExplainerOverride } from "src/sections/insights-hub/why/whyExplainerFlag";
import WhyListPage from "src/sections/insights-hub/why/WhyListPage";
import AskRail from "../AskRail";

const theme = createTheme({ palette: palette("light") });
const PROJECT = "p1";
const LIST_READ = "/tracer/why/explanations/";

const SAVED = {
  id: "e1",
  project_id: PROJECT,
  status: "completed",
  stage: "done",
  metric: { type: "system_metric", id: "error_rate" },
  label: "error rate",
  window: {},
  headline: "Prompt v2.4 · 30 of 31 points",
  family: "agent",
  confidence: "likely",
  truth_status: "still_true",
  truth_checked_at: null,
  recovered_at: null,
  snapshot_at: "2026-12-02T00:00:00+00:00",
  created_at: "2026-12-01T23:50:00+00:00",
};

function renderAskThenList() {
  const client = new QueryClient({
    defaultOptions: { queries: { retryDelay: 0 } },
  });
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={["/ask"]}>
          <Routes>
            <Route
              path="/ask"
              element={
                <InsightsHubContext.Provider
                  value={{
                    inHub: true,
                    projectId: PROJECT,
                    hasReports: true,
                    setProject() {},
                  }}
                >
                  <AskRail
                    projectId={PROJECT}
                    configsById={{}}
                    onToggle={vi.fn()}
                    onNew={vi.fn()}
                    onOpen={vi.fn()}
                  />
                </InsightsHubContext.Provider>
              }
            />
            <Route
              path="/dashboard/insights/:observeId/reports/why"
              element={<WhyListPage />}
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  setInsightsHubOverride(true);
  setWhyExplainerOverride(true);
  vi.mocked(axios.get).mockReset();
  vi.mocked(axios.get).mockImplementation(async (url) => {
    if (url === LIST_READ) {
      return { data: { status: true, result: { explanations: [SAVED] } } };
    }
    throw new Error(`Unexpected read: ${url}`);
  });
});

afterEach(() => {
  setInsightsHubOverride(null);
  setWhyExplainerOverride(null);
});

describe("From Ask to the list of change explanations", () => {
  // The faked answer is a GET, so the contract must list a GET for the
  // path, not only the POST that starts an explanation.
  it("lists a GET for the list read", () => {
    expect(getContractedApiMethods(LIST_READ)).toContain("get");
  });

  it("opens the list from the rail's template and shows a saved one", async () => {
    renderAskThenList();
    fireEvent.click(screen.getByTestId("why-template"));
    const [row] = await screen.findAllByTestId("why-list-row");
    expect(row).toHaveTextContent("Why did error rate change?");
    expect(axios.get).toHaveBeenCalledWith(LIST_READ, {
      params: { project_id: PROJECT },
      signal: expect.anything(),
    });
  });
});
