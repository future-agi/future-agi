import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, waitFor } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import SQLQueryWidget from "./SQLQueryWidget";
import { sqlApi } from "./api";

vi.mock("./api", () => ({
  errorMessage: (error) => error.message,
  sqlApi: {
    runSaved: vi.fn(),
    result: vi.fn(),
    cancel: vi.fn(async (_, id) => ({ id, state: "cancelled" })),
  },
}));

vi.mock("./QueryResults", () => ({
  default: ({ job }) => <div>{job?.id || "empty"}</div>,
}));

const baseWidget = {
  id: "widget-sql-1",
  chart_config: {},
  query_config: {
    source: "sql",
    project_id: "project-1",
    saved_query_id: "saved-1",
  },
};

function makeSucceededJob(id, finishedAt) {
  return {
    id,
    state: "succeeded",
    project_id: "project-1",
    created_at: finishedAt,
    finished_at: finishedAt,
    result: {
      columns: [{ name: "count", type: "UInt64" }],
      rows: [[1]],
      row_count: 1,
      truncated: false,
      elapsed_ms: 5,
    },
  };
}

function renderWithTheme(ui) {
  return render(<ThemeProvider theme={createTheme()}>{ui}</ThemeProvider>);
}

describe("SQLQueryWidget dashboard refresh settlement", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("waits for the new SQL run on manual refresh before settling with the new finished_at", async () => {
    const onQuerySettled = vi.fn();
    let resolveRefreshRun;

    sqlApi.runSaved
      .mockResolvedValueOnce(
        makeSucceededJob("job-1", "2026-12-23T10:00:00.000Z"),
      )
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveRefreshRun = resolve;
          }),
      );

    const { rerender } = renderWithTheme(
      <SQLQueryWidget
        widget={baseWidget}
        dashboardId="dash-1"
        refreshRequestId={0}
        onQuerySettled={onQuerySettled}
      />,
    );

    await waitFor(() => {
      expect(onQuerySettled).toHaveBeenCalledWith(
        expect.objectContaining({
          dashboardId: "dash-1",
          widgetId: "widget-sql-1",
          refreshRequestId: 0,
          manualRefresh: false,
          exact: true,
          pollingPaused: false,
          updatedAt: "2026-12-23T10:00:00.000Z",
        }),
      );
    });

    onQuerySettled.mockClear();

    rerender(
      <ThemeProvider theme={createTheme()}>
        <SQLQueryWidget
          widget={baseWidget}
          dashboardId="dash-1"
          refreshRequestId={1}
          onQuerySettled={onQuerySettled}
        />
      </ThemeProvider>,
    );

    // The refresh run is still in flight: must NOT settle immediately with job-1's timestamp.
    expect(sqlApi.runSaved).toHaveBeenCalledTimes(2);
    expect(onQuerySettled).not.toHaveBeenCalled();

    resolveRefreshRun(makeSucceededJob("job-2", "2026-12-23T10:05:00.000Z"));

    await waitFor(() => {
      expect(onQuerySettled).toHaveBeenCalledTimes(1);
      expect(onQuerySettled).toHaveBeenCalledWith(
        expect.objectContaining({
          dashboardId: "dash-1",
          widgetId: "widget-sql-1",
          refreshRequestId: 1,
          manualRefresh: true,
          exact: true,
          pollingPaused: false,
          updatedAt: "2026-12-23T10:05:00.000Z",
        }),
      );
    });
  });

  it("reports a failed manual refresh instead of settling on the prior succeeded job", async () => {
    const onQuerySettled = vi.fn();
    let rejectRefreshRun;

    sqlApi.runSaved
      .mockResolvedValueOnce(
        makeSucceededJob("job-1", "2026-12-23T10:00:00.000Z"),
      )
      .mockImplementationOnce(
        () =>
          new Promise((_, reject) => {
            rejectRefreshRun = reject;
          }),
      );

    const { rerender } = renderWithTheme(
      <SQLQueryWidget
        widget={baseWidget}
        dashboardId="dash-1"
        refreshRequestId={0}
        onQuerySettled={onQuerySettled}
      />,
    );

    await waitFor(() => {
      expect(onQuerySettled).toHaveBeenCalledTimes(1);
    });
    onQuerySettled.mockClear();

    rerender(
      <ThemeProvider theme={createTheme()}>
        <SQLQueryWidget
          widget={baseWidget}
          dashboardId="dash-1"
          refreshRequestId={1}
          onQuerySettled={onQuerySettled}
        />
      </ThemeProvider>,
    );

    expect(onQuerySettled).not.toHaveBeenCalled();

    rejectRefreshRun(new Error("Upstream SQL execution failed"));

    await waitFor(() => {
      expect(onQuerySettled).toHaveBeenCalledTimes(1);
      expect(onQuerySettled).toHaveBeenCalledWith(
        expect.objectContaining({
          dashboardId: "dash-1",
          widgetId: "widget-sql-1",
          refreshRequestId: 1,
          manualRefresh: true,
          exact: false,
          pollingPaused: false,
          updatedAt: undefined,
        }),
      );
    });
  });

  it("reports manualRefresh=false on subsequent date-range re-runs after a manual refresh", async () => {
    const onQuerySettled = vi.fn();

    sqlApi.runSaved
      .mockResolvedValueOnce(
        makeSucceededJob("job-1", "2026-12-23T10:00:00.000Z"),
      )
      .mockResolvedValueOnce(
        makeSucceededJob("job-2", "2026-12-23T10:05:00.000Z"),
      )
      .mockResolvedValueOnce(
        makeSucceededJob("job-3", "2026-12-23T10:10:00.000Z"),
      );

    const { rerender } = renderWithTheme(
      <SQLQueryWidget
        widget={baseWidget}
        dashboardId="dash-1"
        refreshRequestId={0}
        globalDateRange={{
          start: "2026-12-22T00:00:00.000Z",
          end: "2026-12-23T00:00:00.000Z",
        }}
        onQuerySettled={onQuerySettled}
      />,
    );

    await waitFor(() => {
      expect(onQuerySettled).toHaveBeenCalledTimes(1);
    });
    onQuerySettled.mockClear();

    // First manual refresh
    rerender(
      <ThemeProvider theme={createTheme()}>
        <SQLQueryWidget
          widget={baseWidget}
          dashboardId="dash-1"
          refreshRequestId={1}
          globalDateRange={{
            start: "2026-12-22T00:00:00.000Z",
            end: "2026-12-23T00:00:00.000Z",
          }}
          onQuerySettled={onQuerySettled}
        />
      </ThemeProvider>,
    );

    await waitFor(() => {
      expect(onQuerySettled).toHaveBeenCalledWith(
        expect.objectContaining({
          refreshRequestId: 1,
          manualRefresh: true,
          updatedAt: "2026-12-23T10:05:00.000Z",
        }),
      );
    });
    onQuerySettled.mockClear();

    // Subsequent date-range change while refreshRequestId stays 1
    rerender(
      <ThemeProvider theme={createTheme()}>
        <SQLQueryWidget
          widget={baseWidget}
          dashboardId="dash-1"
          refreshRequestId={1}
          globalDateRange={{
            start: "2026-12-21T00:00:00.000Z",
            end: "2026-12-23T00:00:00.000Z",
          }}
          onQuerySettled={onQuerySettled}
        />
      </ThemeProvider>,
    );

    await waitFor(() => {
      expect(onQuerySettled).toHaveBeenCalledTimes(1);
      expect(onQuerySettled).toHaveBeenCalledWith(
        expect.objectContaining({
          refreshRequestId: 0,
          manualRefresh: false,
          exact: true,
          updatedAt: "2026-12-23T10:10:00.000Z",
        }),
      );
    });
  });
});
