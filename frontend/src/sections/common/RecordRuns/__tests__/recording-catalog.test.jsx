import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { palette } from "src/theme/palette";
import { datasetRunsParams, useDatasetRuns } from "src/api/develop/runs";
import { R1_CONFIG_INCLUDE, runConfigsKey } from "src/api/develop/r2";
import LeaderboardFooter from "src/sections/develop-detail/ExperimentTab/LeaderboardFooter";
import useQuickTests from "src/sections/experiment-detail/iterate/useQuickTests";
import NotRecordedLink from "../NotRecordedLink";
import useNotRecordedRuns from "../useNotRecordedRuns";

const h = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), notify: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get: h.get, post: h.post },
  endpoints: {
    develop: {
      datasetRuns: { list: (id) => `/model-hub/datasets/${id}/runs/` },
      kh: {
        recordRun: (experiment, run) =>
          `/model-hub/experiments/v2/${experiment}/runs/${run}/record/`,
      },
    },
  },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/sections/common/ux/toast", () => ({ default: h.notify }));

const URL = "/model-hub/datasets/dataset/runs/";
const params = datasetRunsParams({
  include: `${R1_CONFIG_INCLUDE},quick_tests`,
});
const older = {
  run_id: "older",
  experiment_id: "experiment",
  label: "#1A",
  name: "Saved run",
  listed: false,
  recorded: false,
  expires_at: null,
};
const newer = Array.from({ length: 500 }, (_, index) => ({
  run_id: `newer-${index}`,
  experiment_id: `experiment-${index}`,
  label: `#${index + 2}A`,
  listed: true,
  recorded: true,
  status: "completed",
}));
const quick = {
  run_id: "quick",
  experiment_id: "quick-experiment",
  listed: false,
  kind: "quick_test",
};
const page = (rows, offset = 0, limit = 500) => {
  const results = rows.slice(offset, offset + limit);
  const hasMore = offset + results.length < rows.length;
  return {
    data: {
      status: true,
      result: {
        count: rows.length,
        results,
        offset,
        has_more: hasMore,
        next: hasMore ? offset + results.length : null,
        pinned_run_id: null,
        metric_defs: [],
        scope: { complete: !hasMore, loaded: results.length },
      },
    },
  };
};

let client;
let rows;
// eslint-disable-next-line react/prop-types
function Wrapper({ children }) {
  return (
    <QueryClientProvider client={client}>
      <ThemeProvider theme={createTheme({ palette: palette("light") })}>
        <MemoryRouter>{children}</MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>
  );
}

// Use the real ordinary catalog query and real footer (both inclusive readers).
function LoadedLeaderboard() {
  const query = useDatasetRuns("dataset");
  if (!query.isSuccess) return null;
  return (
    <LeaderboardFooter
      view={{
        datasetId: "dataset",
        runs: query.data.results,
        allRuns: query.data.results,
        query,
      }}
    />
  );
}

beforeEach(() => {
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity } },
  });
  rows = [...newer, older];
  h.get.mockReset();
  h.get.mockImplementation((_url, { params: p }) =>
    Promise.resolve(page(rows, p.offset ?? 0, p.limit)),
  );
  h.post.mockReset();
  h.post.mockImplementation(() => {
    rows = rows.map((run) =>
      run.run_id === older.run_id
        ? { ...run, recorded: true, listed: true }
        : run,
    );
    return Promise.resolve({
      data: {
        status: true,
        result: {
          run_id: older.run_id,
          label: older.label,
          recorded: true,
          listed: true,
        },
      },
    });
  });
  h.notify.mockReset();
});
afterEach(() => {
  cleanup();
  client.clear();
});

describe("Recording catalog completeness", () => {
  it.each([
    ["recording", useNotRecordedRuns],
    ["quick tests", useQuickTests],
  ])(
    "%s populates the shared cache with every page",
    async (_name, useRuns) => {
      rows = [...newer, older, quick];
      const { result } = renderHook(() => useRuns("dataset"), {
        wrapper: Wrapper,
      });
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(result.current.data).toEqual(
        useRuns === useQuickTests ? [quick] : [older],
      );
      expect(
        h.get.mock.calls.map(([url, config]) => [url, config.params]),
      ).toEqual([
        [URL, { ...params, offset: 0 }],
        [URL, { ...params, offset: 500 }],
      ]);
      expect(h.get.mock.calls[0][1].signal).toBeInstanceOf(AbortSignal);
      expect(h.get.mock.calls[1][1].signal).toBe(h.get.mock.calls[0][1].signal);
      const cached = client.getQueryData(runConfigsKey("dataset", params));
      expect(cached.data.result).toEqual({
        count: 502,
        results: rows,
        offset: 0,
        has_more: false,
        next: null,
        pinned_run_id: null,
        metric_defs: [],
        scope: { complete: true, loaded: 502 },
      });
      // A later recording observer must be safe even when quick tests fetched first.
      const recording = renderHook(() => useNotRecordedRuns("dataset"), {
        wrapper: Wrapper,
      });
      await waitFor(() =>
        expect(recording.result.current.data).toEqual([older]),
      );
      expect(h.get).toHaveBeenCalledTimes(2);
    },
  );

  it("records the older run behind five hundred newer recorded runs", async () => {
    render(<NotRecordedLink datasetId="dataset" />, { wrapper: Wrapper });
    expect(await screen.findByTestId("not-recorded-link")).toHaveTextContent(
      "1 not recorded · Show",
    );
    fireEvent.click(screen.getByTestId("not-recorded-toggle"));
    const row = await screen.findByTestId("not-recorded-row");
    expect(row).toHaveAttribute("data-run-id", "older");
    fireEvent.click(
      within(row).getByRole("button", { name: "Record it", exact: true }),
    );
    await waitFor(() =>
      expect(h.post).toHaveBeenCalledExactlyOnceWith(
        "/model-hub/experiments/v2/experiment/runs/older/record/",
      ),
    );
    await waitFor(() =>
      expect(screen.queryByTestId("not-recorded-link")).toBeNull(),
    );
    expect(h.get.mock.calls.map(([, config]) => config.params.offset)).toEqual([
      0, 500, 0, 500,
    ]);
    expect(h.notify).toHaveBeenCalledExactlyOnceWith(
      "#1A recorded · now on the leaderboard",
      { variant: "success", key: "record-older" },
    );
    expect(
      client
        .getQueryData(runConfigsKey("dataset", params))
        .data.result.results.at(-1),
    ).toEqual({ ...older, recorded: true, listed: true });
  });

  it("does not expose a first-page count when the next page fails", async () => {
    rows = [older, ...newer];
    h.get.mockImplementation((_url, { params: p }) =>
      p.offset === 500
        ? Promise.reject(new Error("Continuation unavailable"))
        : Promise.resolve(page(rows, p.offset ?? 0, p.limit)),
    );
    render(<NotRecordedLink datasetId="dataset" />, { wrapper: Wrapper });
    expect(await screen.findByTestId("not-recorded-error")).toHaveTextContent(
      "Couldn't load runs not recorded.",
    );
    expect(screen.queryByTestId("not-recorded-toggle")).toBeNull();
    expect(
      client.getQueryData(runConfigsKey("dataset", params)),
    ).toBeUndefined();
    expect(h.get.mock.calls.map(([, config]) => config.params.offset)).toEqual([
      0, 500,
    ]);
  });
});

describe("Recording catalog states", () => {
  it("shows pending until a successful empty read finishes", async () => {
    let finish;
    h.get.mockImplementation(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    render(<NotRecordedLink datasetId="dataset" />, { wrapper: Wrapper });
    // No loading sentence: the footer says nothing until the read answers.
    expect(screen.queryByTestId("not-recorded-loading")).toBeNull();
    expect(screen.queryByText(/Loading runs not recorded/)).toBeNull();
    expect(screen.queryByTestId("not-recorded-link")).toBeNull();
    finish(page([]));
    await waitFor(() =>
      expect(
        client.getQueryState(runConfigsKey("dataset", params)).status,
      ).toBe("success"),
    );
    expect(screen.queryByTestId("not-recorded-error")).toBeNull();
    expect(screen.queryByTestId("not-recorded-link")).toBeNull();
    expect(client.getQueryState(runConfigsKey("dataset", params)).status).toBe(
      "success",
    );
  });

  it("keeps a successful leaderboard visible and retries its failed inclusive read", async () => {
    let failInclusive = true;
    let finishRetry;
    h.get.mockImplementation((_url, { params: p }) => {
      if (!p.include?.includes("quick_tests"))
        return Promise.resolve(page([newer[0]]));
      if (failInclusive)
        return Promise.reject({
          message: "Network unavailable",
          transportCode: "ERR_NETWORK",
        });
      return new Promise((resolve) => {
        finishRetry = resolve;
      });
    });
    render(<LoadedLeaderboard />, { wrapper: Wrapper });
    const error = await screen.findByTestId("not-recorded-error");
    expect(screen.getByTestId("leaderboard-footer")).toHaveTextContent(
      "1 run · 1 experiment",
    );
    expect(error).toHaveTextContent("Couldn't load runs not recorded.");
    expect(screen.queryByTestId("not-recorded-link")).toBeNull();
    failInclusive = false;
    const retry = within(error).getByRole("button", {
      name: "Retry",
      exact: true,
    });
    fireEvent.click(retry);
    // While the retry is out the footer shows neither the error nor a loading line.
    await waitFor(() =>
      expect(screen.queryByTestId("not-recorded-error")).toBeNull(),
    );
    expect(screen.queryByText(/Loading runs not recorded/)).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Retry", exact: true }),
    ).toBeNull();
    finishRetry(page([older]));
    expect(await screen.findByTestId("not-recorded-link")).toHaveTextContent(
      "1 not recorded · Show",
    );
    expect(screen.queryByTestId("not-recorded-error")).toBeNull();
    expect(screen.queryByTestId("not-recorded-loading")).toBeNull();
    expect(screen.getByTestId("leaderboard-footer")).toHaveTextContent(
      "1 run · 1 experiment",
    );
    fireEvent.click(screen.getByTestId("not-recorded-toggle"));
    expect(await screen.findByTestId("not-recorded-row")).toHaveAttribute(
      "data-run-id",
      "older",
    );
    expect(
      h.get.mock.calls.filter(([, config]) => !config.params.include),
    ).toHaveLength(1);
    expect(
      h.get.mock.calls.filter(([, config]) =>
        config.params.include?.includes("quick_tests"),
      ),
    ).toHaveLength(2);
  });

  it("reports a failed refresh even after a successful empty read", async () => {
    rows = [];
    render(<NotRecordedLink datasetId="dataset" />, { wrapper: Wrapper });
    await waitFor(() =>
      expect(
        client.getQueryState(runConfigsKey("dataset", params)).status,
      ).toBe("success"),
    );
    h.get.mockRejectedValue(new Error("Refresh unavailable"));
    await client.invalidateQueries({
      queryKey: runConfigsKey("dataset", params),
    });
    expect(await screen.findByTestId("not-recorded-error")).toHaveTextContent(
      "Couldn't load runs not recorded.",
    );
    expect(screen.queryByTestId("not-recorded-link")).toBeNull();
    expect(
      within(screen.getByTestId("not-recorded-error")).getByRole("button", {
        name: "Retry",
        exact: true,
      }),
    ).toBeEnabled();
  });
});
