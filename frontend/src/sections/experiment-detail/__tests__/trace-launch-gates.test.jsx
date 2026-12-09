import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Outlet, Route, Routes } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import ExperimentBar from "../ExperimentBar";
import ExperimentTraces from "../traces/ExperimentTraces";
import TracesView from "../traces/TracesView";

const h = vi.hoisted(() => ({ get: vi.fn(), detail: vi.fn() }));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: h.get },
}));
vi.mock("src/api/develop/runs", () => ({
  useExperimentDetail: (...args) => {
    h.detail(...args);
    return {
      data: { runs: [{ run_id: "run-a", label: "First run" }] },
      refetch: vi.fn(),
    };
  },
}));
vi.mock("src/api/develop/r2", () => ({
  useRunConfigs: () => ({ data: { results: [] } }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));

let client;
const launch = (claimed, showUnreleased = true) =>
  setLaunchOverrideForTest({
    launch: true,
    experimentsBasic: true,
    showUnreleased,
    madeReal: new Set(claimed ? ["exp.results.traces"] : []),
  });

function mount(children, path = "/experiment/experiment-a/data") {
  return render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={[path]}>{children}</MemoryRouter>
      </QueryClientProvider>
    </HelmetProvider>,
  );
}

function host() {
  return mount(
    <Routes>
      <Route
        path="/dashboard/develop/experiment/:experimentId"
        element={
          <>
            <ExperimentBar />
            <Outlet />
          </>
        }
      >
        <Route path="data" element={null} />
        <Route path="traces" element={<ExperimentTraces />} />
      </Route>
    </Routes>,
    "/dashboard/develop/experiment/experiment-a/data",
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  h.get.mockResolvedValue({
    data: {
      result: {
        run_id: "run-a",
        traces: [],
        not_joined: [],
        items_with_trace: 0,
        offset: 0,
        limit: 100,
        has_more: false,
      },
    },
  });
  launch(false);
});
afterEach(() => {
  cleanup();
  client.clear();
  setLaunchOverrideForTest(null);
});

describe("experiment trace launch gates", () => {
  it.each([false, true])(
    "hides an unclaimed tab with unreleased visibility %s and never reads traces",
    (showUnreleased) => {
      launch(false, showUnreleased);
      host();
      expect(screen.queryByRole("tab", { name: "Traces" })).toBeNull();
      expect(h.get).not.toHaveBeenCalled();
    },
  );

  it("does not mount an unclaimed trace page from a direct link", () => {
    mount(
      <Routes>
        <Route
          path="/experiment/:experimentId/traces"
          element={<ExperimentTraces />}
        />
      </Routes>,
      "/experiment/experiment-a/traces?run=run-a",
    );
    expect(h.detail).not.toHaveBeenCalled();
    expect(h.get).not.toHaveBeenCalled();
    expect(screen.queryByTestId("run-traces")).toBeNull();
    expect(screen.queryByText("Traces")).toBeNull();
  });

  it("does not mount an unclaimed trace child directly", () => {
    mount(<TracesView runId="run-a" />);
    expect(h.get).not.toHaveBeenCalled();
    expect(screen.queryByTestId("run-traces")).toBeNull();
  });

  it("opens a claimed tab and reads the served run trace path", async () => {
    launch(true);
    host();
    fireEvent.click(screen.getByRole("tab", { name: "Traces" }));
    expect(
      await screen.findByText("This run has no traces yet."),
    ).toBeVisible();
    expect(h.get).toHaveBeenCalledTimes(1);
    const url = new URL(h.get.mock.calls[0][0], "http://app.test");
    expect(url.pathname).toBe("/model-hub/experiment-runs/run-a/traces/");
    expect([...url.searchParams.keys()].sort()).toEqual(["limit", "offset"]);
    expect(url.searchParams.get("limit")).toBe("100");
    expect(url.searchParams.get("offset")).toBe("0");
  });

  it("keeps the trace tab off the compare host even when claimed", () => {
    launch(true);
    mount(<ExperimentBar basePath="/dashboard/develop/dataset-a/compare" />);
    expect(screen.queryByRole("tab", { name: "Traces" })).toBeNull();
    expect(h.get).not.toHaveBeenCalled();
  });
});
