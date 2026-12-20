/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { madeRealSurfaceIds } from "src/launch/madeReal";

const http = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  delete: vi.fn(),
}));

const authState = vi.hoisted(() => ({ role: "Viewer" }));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: http };
});

vi.mock("src/sections/develop-detail/DataTab/dataAccessGate", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, isDevelopEndpointOffered: () => false };
});

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: authState.role }),
}));

vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: vi.fn(),
  Events: {},
  PropertyName: {},
}));

vi.mock("../../ExperimentTab/ExperimentTab", () => ({ default: () => null }));
vi.mock("../OtherExperimentsGroup", () => ({ default: () => null }));
vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, enqueueSnackbar: vi.fn() };
});

vi.mock("src/components/tooltip", () => ({
  default: ({ title, children }) => (
    <span data-tooltip={title || ""}>{children}</span>
  ),
}));

vi.mock("src/components/data-table", () => ({
  DataTable: ({ columns, data }) => (
    <div>
      {data.map((row) => (
        <div key={row.id} data-testid={`row-${row.id}`}>
          {columns.map((c) => (
            <span key={c.id}>
              {c.cell
                ? c.cell({
                    getValue: () => row[c.accessorKey],
                    row: { original: row },
                  })
                : row[c.accessorKey]}
            </span>
          ))}
        </div>
      ))}
    </div>
  ),
  DataTablePagination: () => null,
}));

import ExperimentTabSwitch from "../ExperimentTabSwitch";

const DATASET = "11111111-1111-4111-8111-111111111111";
const DONE = "22222222-2222-4222-8222-222222222222";
const RUNNING = "33333333-3333-4333-8333-333333333333";

const renderClassic = (role) => {
  authState.role = role;
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <AuthContext.Provider value={{ role }}>
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={[`/dashboard/develop/${DATASET}`]}>
          <Routes>
            <Route
              path="/dashboard/develop/:dataset"
              element={<ExperimentTabSwitch />}
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    </AuthContext.Provider>,
  );
};

describe("Classic experiments list Viewer gate", () => {
  beforeEach(() => {
    setLaunchOverrideForTest({
      launch: true,
      experimentsBasic: true,
      madeReal: madeRealSurfaceIds(),
    });
    http.get.mockReset();
    http.post.mockReset();
    http.get.mockResolvedValue({
      data: {
        count: 2,
        results: [
          { id: DONE, name: "done-exp", status: "Completed", dataset: DATASET },
          { id: RUNNING, name: "running-exp", status: "Running", dataset: DATASET },
        ],
      },
    });
  });

  afterEach(() => {
    setLaunchOverrideForTest(null);
  });

  it("disables Rerun and Stop with Viewer tooltips when forced onto the classic path", async () => {
    renderClassic("Viewer");
    const rerunBtn = await screen.findByTestId("classic-experiment-rerun");
    const stopBtn = await screen.findByTestId("classic-experiment-stop");

    expect(rerunBtn).toBeDisabled();
    expect(stopBtn).toBeDisabled();
    expect(rerunBtn.closest("[data-tooltip]")?.getAttribute("data-tooltip")).toBe(
      "Viewers can't rerun experiments. Ask a workspace admin for Member access.",
    );
    expect(stopBtn.closest("[data-tooltip]")?.getAttribute("data-tooltip")).toBe(
      "Viewers can't stop experiments. Ask a workspace admin for Member access.",
    );

    fireEvent.click(rerunBtn);
    fireEvent.click(stopBtn);
    expect(http.post).not.toHaveBeenCalled();
  });

  it("keeps Rerun and Stop enabled for Owner on the classic path", async () => {
    renderClassic("Owner");
    const rerunBtn = await screen.findByTestId("classic-experiment-rerun");
    const stopBtn = await screen.findByTestId("classic-experiment-stop");

    await waitFor(() => {
      expect(rerunBtn).not.toBeDisabled();
      expect(stopBtn).not.toBeDisabled();
    });
    expect(rerunBtn.closest("[data-tooltip]")?.getAttribute("data-tooltip")).toBe(
      "Rerun Experiment",
    );
    expect(stopBtn.closest("[data-tooltip]")?.getAttribute("data-tooltip")).toBe(
      "Stop Experiment",
    );
  });
});
