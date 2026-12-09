import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { madeRealSurfaceIds } from "src/launch/madeReal";
import { traceSummaryLabel } from "src/sections/common/Trace/traceChipModel";

const http = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: http,
}));

import PathsView from "../PathsView";

const renderPaths = (runIds = ["run-a", "run-b"]) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({
          defaultOptions: { queries: { retry: false, gcTime: 0 } },
        })
      }
    >
      <MemoryRouter
        initialEntries={["/dashboard/develop/experiment/e1/paths?pmode=graph"]}
      >
        <PathsView
          datasetId="d1"
          experimentId="e1"
          runIds={runIds}
          baselineId={runIds[1]}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );

afterEach(() => {
  cleanup();
  setLaunchOverrideForTest(null);
  vi.clearAllMocks();
});

describe("PathsView empty-state controls & matrix 0-steps display", () => {
  it("disables Compare, view switch, Filter, and settings when a run has no paths", async () => {
    setLaunchOverrideForTest({
      launch: false,
      experimentsBasic: true,
      madeReal: madeRealSurfaceIds(),
    });
    http.get.mockResolvedValue({
      data: {
        result: {
          run_id: "run-a",
          paths: [],
          total_tries: 0,
        },
      },
    });

    renderPaths();

    await waitFor(() =>
      expect(screen.getByText(/has no paths/i)).toBeVisible(),
    );
    expect(screen.getByTestId("paths-compare")).toBeDisabled();
    expect(screen.getByRole("button", { name: "Graph" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Sankey" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Table" })).toBeDisabled();
    expect(screen.getByText("Filter").closest("button")).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Columns and graph labels" }),
    ).toBeDisabled();
  });

  it("never renders '0 steps' in matrix trace summary label", () => {
    expect(traceSummaryLabel({ steps: 0, tool_calls: 0, llm_calls: 0 })).toBe(
      "Trace",
    );
    expect(traceSummaryLabel({ steps: 0 })).toBe("Trace");
    expect(traceSummaryLabel({ steps: 3, tool_calls: 1 })).toBe(
      "3 steps · 1 tool call",
    );
  });
});
