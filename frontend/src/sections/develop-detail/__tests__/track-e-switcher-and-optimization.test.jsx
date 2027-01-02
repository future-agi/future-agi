/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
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
import { CAPABILITIES_QUERY_KEY } from "src/hooks/useCapabilities";
import { AuthContext } from "src/auth/context/jwt/auth-context";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  role: "Owner",
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: (...args) => mocks.get(...args),
      post: (...args) => mocks.post(...args),
      put: (...args) => mocks.put(...args),
    },
  };
});
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: mocks.role }),
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/components/tooltip", () => ({
  default: ({ title, children }) => (
    <span data-tooltip={title || ""}>{children}</span>
  ),
}));
vi.mock("src/components/ag-grid/AgGridReact", () => ({
  AgGridReact: () => <div data-testid="ag-grid-stub" />,
}));
vi.mock("src/utils/ag-grid-setup", () => ({}));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/sections/common/Access/useDatasetAccess", () => ({
  default: () => ({
    can: { view: true, edit: true, run: true, manage: true, download: true },
    status: "ready",
    reason: () => null,
  }),
}));
vi.mock("recharts", () => {
  const C = ({ children }) => children;
  const E = () => null;
  return {
    ResponsiveContainer: C,
    LineChart: C,
    CartesianGrid: E,
    Legend: E,
    Line: E,
    Tooltip: E,
    XAxis: E,
    YAxis: E,
  };
});

import DatasetSelectDropDown from "../DatasetSelectDropDown";
import DatasetOptimizationRunList from "../DatasetOptimization/DatasetOptimizationRunList";
import DatasetOptimizationDetail from "../DatasetOptimization/DatasetOptimizationDetail";
import DatasetOptimizationTrialDetail from "../DatasetOptimization/DatasetOptimizationTrialDetail";
import DatasetOptimizationHeaderComponent from "../DatasetOptimization/DatasetOptimizationHeaderComponent";
import OptimizationTrialRuns from "../DatasetOptimization/OptimizationTrialRuns";

const theme = createTheme({ palette: palette("light") });

function wrapWithApp(
  ui,
  { role = "Owner", route = "/dashboard/develop/ds-1", licensed = true } = {},
) {
  mocks.role = role;
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  client.setQueryData(CAPABILITIES_QUERY_KEY, {
    data: {
      deployment_flavor: "self_hosted_ee_image",
      features: { optimization: { allowed: licensed } },
    },
  });
  return render(
    <AuthContext.Provider value={{ authenticated: true, role }}>
      <ThemeProvider theme={theme}>
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={[route]}>
            <Routes>
              <Route path="/dashboard/develop/:dataset" element={ui} />
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>
    </AuthContext.Provider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
});
afterEach(() => cleanup());

describe("Track E DatasetSelectDropDown fixes", () => {
  it("does not call fetchOptions while closed and resets searchText after closing", () => {
    const fetchOptions = vi.fn(() => ({
      data: [{ id: "ds-2", name: "Support" }],
      isLoading: false,
      error: null,
    }));
    const anchor = document.createElement("button");
    document.body.appendChild(anchor);
    const ref = { current: anchor };

    const { rerender } = render(
      <ThemeProvider theme={theme}>
        <DatasetSelectDropDown
          ref={ref}
          open={false}
          onClose={vi.fn()}
          onSelect={vi.fn()}
          fetchOptions={fetchOptions}
          labelText="All datasets"
        />
      </ThemeProvider>,
    );
    expect(fetchOptions).not.toHaveBeenCalled();

    rerender(
      <ThemeProvider theme={theme}>
        <DatasetSelectDropDown
          ref={ref}
          open
          onClose={vi.fn()}
          onSelect={vi.fn()}
          fetchOptions={fetchOptions}
          labelText="All datasets"
        />
      </ThemeProvider>,
    );
    expect(fetchOptions).toHaveBeenCalled();
    const input = screen.getByPlaceholderText("Search");
    fireEvent.change(input, { target: { value: "foo" } });
    expect(input).toHaveValue("foo");

    rerender(
      <ThemeProvider theme={theme}>
        <DatasetSelectDropDown
          ref={ref}
          open={false}
          onClose={vi.fn()}
          onSelect={vi.fn()}
          fetchOptions={fetchOptions}
          labelText="All datasets"
        />
      </ThemeProvider>,
    );
    rerender(
      <ThemeProvider theme={theme}>
        <DatasetSelectDropDown
          ref={ref}
          open
          onClose={vi.fn()}
          onSelect={vi.fn()}
          fetchOptions={fetchOptions}
          labelText="All datasets"
        />
      </ThemeProvider>,
    );
    expect(screen.getByPlaceholderText("Search")).toHaveValue("");
    anchor.remove();
  });
});

describe("Track E Optimization Tab error states & Viewer gates", () => {
  it("shows explicit error UI on 403 in RunList instead of the create CTA", async () => {
    mocks.get.mockRejectedValue({
      response: {
        status: 403,
        data: { detail: "Dataset optimization requires Enterprise Edition." },
      },
    });
    wrapWithApp(
      <DatasetOptimizationRunList
        datasetId="ds-1"
        onCreateClick={vi.fn()}
        onSelectOptimization={vi.fn()}
      />,
    );
    expect(
      await screen.findByText("Optimization is unavailable"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Dataset optimization requires Enterprise Edition."),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Run Optimization" }),
    ).toBeNull();
  });

  it("shows explicit error Alert in Detail view on 404 instead of fake completed badge", async () => {
    mocks.get.mockRejectedValue({
      response: { status: 404, data: { detail: "Not found." } },
    });
    const onBack = vi.fn();
    wrapWithApp(
      <DatasetOptimizationDetail optimizationId="opt-404" onBack={onBack} />,
    );
    expect(await screen.findByRole("alert")).toHaveTextContent("Not found.");
    expect(screen.queryByText(/completed/i)).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: "Back to Optimization Runs" }),
    );
    expect(onBack).toHaveBeenCalledTimes(1);
  });

  it("shows explicit error Alert in TrialDetail view on 404", async () => {
    mocks.get.mockRejectedValue({
      response: { status: 404, data: { detail: "Trial missing" } },
    });
    const onBack = vi.fn();
    wrapWithApp(
      <DatasetOptimizationTrialDetail
        optimizationId="opt-1"
        trialId="trial-404"
        onBack={onBack}
        onBackToList={vi.fn()}
      />,
    );
    expect(await screen.findByRole("alert")).toHaveTextContent("Trial missing");
    fireEvent.click(screen.getByRole("button", { name: "Back to Run" }));
    expect(onBack).toHaveBeenCalledTimes(1);
  });

  it("lets an unlicensed owner stop a run but blocks reruns", () => {
    wrapWithApp(
      <>
        <DatasetOptimizationHeaderComponent
          optimization={{ id: "opt-1", status: "running" }}
          isLoading={false}
        />
        <DatasetOptimizationHeaderComponent
          optimization={{ id: "opt-2", status: "completed" }}
          isLoading={false}
        />
      </>,
      { licensed: false },
    );
    expect(
      screen.getByRole("button", { name: "Stop Optimization" }),
    ).toBeEnabled();
    expect(
      screen.getByRole("button", {
        name: /Rerun Optimization.*Enterprise license required/,
      }),
    ).toBeDisabled();
  });

  it("disables Stop, Rerun, and Promote best for Viewers", async () => {
    wrapWithApp(
      <>
        <DatasetOptimizationHeaderComponent
          optimization={{
            id: "opt-1",
            optimiserName: "My Opt",
            optimiserType: "gepa",
            model: "gpt-4o",
            status: "running",
          }}
          isLoading={false}
        />
        <DatasetOptimizationHeaderComponent
          optimization={{
            id: "opt-2",
            optimiserName: "Done Opt",
            optimiserType: "gepa",
            model: "gpt-4o",
            status: "completed",
          }}
          isLoading={false}
        />
        <OptimizationTrialRuns
          optimization={{
            status: "completed",
            table: [{ id: "t1", prompt: "Better prompt" }],
            w6: {
              experiment_id: "exp-1",
              experiment_name: "Exp 1",
              dataset_id: "ds-1",
              algorithm: "gepa",
              budget: 2,
              rows: 2,
              prompt: { id: "p1", name: "Support", version: "v1" },
              baseline: {
                run_id: "r0",
                label: "Base",
                score: 0.4,
                status: "completed",
              },
              trials: [
                {
                  trial: 1,
                  trial_id: "t1",
                  run_id: "r1",
                  label: "T1",
                  score: 0.8,
                  best_so_far: 0.8,
                  is_best: true,
                  status: "completed",
                  lessons: [],
                },
              ],
            },
          }}
        />
      </>,
      { role: "Viewer" },
    );

    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: "Stop Optimization" }),
      ).toBeDisabled();
      expect(
        screen.getByRole("button", { name: "Rerun Optimization" }),
      ).toBeDisabled();
      expect(screen.getByTestId("optimization-promote")).toBeDisabled();
    });
  });
});
