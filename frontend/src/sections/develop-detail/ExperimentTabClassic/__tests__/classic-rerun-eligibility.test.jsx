/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import ExperimentTab from "../ExperimentTab";
import {
  CLASSIC_RERUN_MESSAGES,
  getClassicRerunEligibility,
} from "../classicExperimentColumns";

const { http, capabilityState } = vi.hoisted(() => ({
  http: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
  capabilityState: { rerunAbsent: false },
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: http };
});

vi.mock("src/launch/launchSwitch", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    isLaunchBuild: () => true,
    SHOW_UNRELEASED_PARTS: false,
  };
});

vi.mock("src/launch/absentPathGuard", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    absentTemplateOf: (url) =>
      capabilityState.rerunAbsent && String(url).includes("re-run")
        ? "/model-hub/experiments/v2/re-run/"
        : null,
  };
});

vi.mock("src/components/tooltip", () => ({
  default: ({ title, children }) => (
    <span data-tooltip={typeof title === "string" ? title : ""}>{children}</span>
  ),
}));

vi.mock("src/components/data-table", () => ({
  DataTable: ({ data = [], columns = [] }) => (
    <table>
      <tbody>
        {data.map((row) => (
          <tr key={row.id} data-testid={`row-${row.id}`}>
            {columns.map((col) => {
              const value = col.accessorKey ? row[col.accessorKey] : undefined;
              return (
                <td key={col.id}>
                  {col.cell
                    ? col.cell({
                        row: { original: row },
                        getValue: () => value,
                      })
                    : value}
                </td>
              );
            })}
          </tr>
        ))}
      </tbody>
    </table>
  ),
  DataTablePagination: () => null,
}));

const DATASET = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";

const renderTab = (rows) => {
  http.get.mockResolvedValue({
    data: { count: rows.length, results: rows },
  });
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <AuthContext.Provider value={{ role: "Admin" }}>
        <MemoryRouter initialEntries={[`/dashboard/develop/${DATASET}`]}>
          <Routes>
            <Route
              path="/dashboard/develop/:dataset"
              element={
                <ExperimentTab experimentSearch="" setRowSelected={vi.fn()} />
              }
            />
          </Routes>
        </MemoryRouter>
      </AuthContext.Provider>
    </QueryClientProvider>,
  );
};

describe("classic experiment rerun eligibility and capability checks", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    capabilityState.rerunAbsent = false;
    http.post.mockResolvedValue({ data: {} });
  });

  it.each(["Completed", "Failed", "Cancelled"])(
    "enables rerun for eligible %s experiment when capability is available",
    async (status) => {
      const id = `exp-${status.toLowerCase()}`;
      renderTab([
        {
          id,
          name: `${status} exp`,
          status,
          dataset: DATASET,
          models_count: 1,
          eval_templates_count: 2,
        },
      ]);

      const row = await screen.findByTestId(`row-${id}`);
      const btn = within(row).getByTestId("classic-experiment-rerun");
      expect(btn).toBeEnabled();
      fireEvent.click(btn);

      await waitFor(() => expect(http.post).toHaveBeenCalledTimes(1));
      expect(http.post).toHaveBeenCalledWith(
        "/model-hub/experiments/v2/re-run/",
        { experiment_ids: [id] },
      );
    },
  );

  it.each(["Completed", "Failed", "Cancelled"])(
    "disables rerun with explanation for %s experiment when server capability is unavailable",
    async (status) => {
      capabilityState.rerunAbsent = true;
      const id = `exp-nocap-${status.toLowerCase()}`;
      renderTab([{ id, name: `${status} exp`, status, dataset: DATASET }]);

      const row = await screen.findByTestId(`row-${id}`);
      const btn = within(row).getByTestId("classic-experiment-rerun");
      expect(btn).toBeDisabled();
      expect(btn.closest("[data-tooltip]")?.getAttribute("data-tooltip")).toBe(
        CLASSIC_RERUN_MESSAGES.capabilityUnavailable,
      );
      fireEvent.click(btn);
      expect(http.post).not.toHaveBeenCalled();
    },
  );

  it("disables rerun for server-ineligible completed, failed, and cancelled runs", async () => {
    renderTab([
      {
        id: "exp-completed-ineligible",
        name: "External uploaded",
        status: "Completed",
        dataset: DATASET,
        experiment_type: "external",
      },
      {
        id: "exp-failed-ineligible",
        name: "Server blocked failed",
        status: "Failed",
        dataset: DATASET,
        can_rerun: false,
        rerun_disabled_reason: "Prompt config was deleted.",
      },
      {
        id: "exp-cancelled-empty",
        name: "Empty cancelled",
        status: "Cancelled",
        dataset: DATASET,
        models_count: 0,
        agents_count: 0,
        eval_templates_count: 0,
      },
    ]);

    const completedBtn = within(
      await screen.findByTestId("row-exp-completed-ineligible"),
    ).getByTestId("classic-experiment-rerun");
    expect(completedBtn).toBeDisabled();
    expect(
      completedBtn.closest("[data-tooltip]")?.getAttribute("data-tooltip"),
    ).toBe(CLASSIC_RERUN_MESSAGES.externalRun);

    const failedBtn = within(
      screen.getByTestId("row-exp-failed-ineligible"),
    ).getByTestId("classic-experiment-rerun");
    expect(failedBtn).toBeDisabled();
    expect(
      failedBtn.closest("[data-tooltip]")?.getAttribute("data-tooltip"),
    ).toBe("Prompt config was deleted.");

    const cancelledBtn = within(
      screen.getByTestId("row-exp-cancelled-empty"),
    ).getByTestId("classic-experiment-rerun");
    expect(cancelledBtn).toBeDisabled();
    expect(
      cancelledBtn.closest("[data-tooltip]")?.getAttribute("data-tooltip"),
    ).toBe(CLASSIC_RERUN_MESSAGES.noRunnableConfig);

    fireEvent.click(completedBtn);
    fireEvent.click(failedBtn);
    fireEvent.click(cancelledBtn);
    expect(http.post).not.toHaveBeenCalled();
  });

  it("evaluates non-terminal statuses as not eligible for rerun", () => {
    expect(
      getClassicRerunEligibility(
        { status: "Running" },
        { capabilityAvailable: true },
      ),
    ).toEqual({ isTerminal: false, eligible: false, reason: null });
  });
});
