import { describe, expect, it } from "vitest";

import { INTERACTIVE_REQUEST_TIMEOUT_MS } from "src/config/runtime_limits";

import {
  keepPreviousGraphDataForMonitor,
  keepPreviousMonitorGraphData,
  MONITOR_GRAPH_CLIENT_TIMEOUT_MS,
  monitorGraphDisplayState,
  monitorGraphRequestConfig,
  selectMonitorGraphBucketSeconds,
} from "./monitor_graph_read";

describe("monitor graph bounded reads", () => {
  it("forwards cancellation, applies client timeout, and selects range-appropriate bucket_seconds", () => {
    const controller = new AbortController();
    const dateFilter = {
      dateFilter: ["2026-08-01T00:00:00Z", "2026-08-02T00:00:00Z"],
    };

    expect(
      monitorGraphRequestConfig({ signal: controller.signal, dateFilter }),
    ).toEqual({
      signal: controller.signal,
      timeout: MONITOR_GRAPH_CLIENT_TIMEOUT_MS,
      params: {
        start_date: "2026-08-01T00:00:00.000Z",
        end_date: "2026-08-02T00:00:00.000Z",
        bucket_seconds: 900,
      },
    });
    expect(MONITOR_GRAPH_CLIENT_TIMEOUT_MS).toBe(
      INTERACTIVE_REQUEST_TIMEOUT_MS,
    );
  });

  it("adapts bucket granularity across short, Today (24h), 7D, 30D, and 90D ranges", () => {
    expect(
      selectMonitorGraphBucketSeconds(
        "2026-08-01T00:00:00Z",
        "2026-08-01T02:00:00Z",
      ),
    ).toBe(300); // 2h -> 5m buckets
    expect(
      selectMonitorGraphBucketSeconds(
        "2026-08-01T00:00:00Z",
        "2026-08-02T00:00:00Z",
      ),
    ).toBe(900); // Today (24h) -> 15m buckets
    expect(
      selectMonitorGraphBucketSeconds(
        "2026-08-01T00:00:00Z",
        "2026-08-08T00:00:00Z",
      ),
    ).toBe(7200); // 7D -> 2h buckets (coarser than Today)
    expect(
      selectMonitorGraphBucketSeconds(
        "2026-08-01T00:00:00Z",
        "2026-08-31T00:00:00Z",
      ),
    ).toBe(43200); // 30D -> 12h buckets
    expect(
      selectMonitorGraphBucketSeconds(
        "2026-06-01T00:00:00Z",
        "2026-08-30T00:00:00Z",
      ),
    ).toBe(86400); // 90D -> 1d buckets
    expect(selectMonitorGraphBucketSeconds(undefined, undefined)).toBeUndefined();
  });

  it("converts local preset strings and Date bounds to UTC ISO instants", () => {
    const previousZone = process.env.TZ;
    process.env.TZ = "America/Los_Angeles";
    try {
      expect(new Date("2026-12-23T08:00:00Z").getTimezoneOffset()).toBe(480);
      expect(
        monitorGraphRequestConfig({
          dateFilter: {
            dateFilter: ["2026-12-23 00:00:00", "2026-12-24 00:00:00"],
          },
        }).params,
      ).toEqual({
        start_date: "2026-12-23T08:00:00.000Z",
        end_date: "2026-12-24T08:00:00.000Z",
        bucket_seconds: 900,
      });

      const start = new Date("2026-12-23T08:00:00.000Z");
      const end = new Date("2026-12-24T08:00:00.000Z");
      expect(
        monitorGraphRequestConfig({
          dateFilter: { dateFilter: [start, end] },
        }).params,
      ).toEqual({
        start_date: "2026-12-23T08:00:00.000Z",
        end_date: "2026-12-24T08:00:00.000Z",
        bucket_seconds: 900,
      });
    } finally {
      if (previousZone === undefined) delete process.env.TZ;
      else process.env.TZ = previousZone;
    }
  });

  it("omits bucket_seconds when date bounds are absent", () => {
    expect(monitorGraphRequestConfig({})).toEqual({
      signal: undefined,
      timeout: MONITOR_GRAPH_CLIENT_TIMEOUT_MS,
      params: {
        start_date: undefined,
        end_date: undefined,
      },
    });
  });

  it("keeps the previous query payload while a new key is loading", () => {
    const previous = { data: { result: [{ timestamp: "old", value: 1 }] } };

    expect(keepPreviousMonitorGraphData(previous)).toBe(previous);
  });

  it("keeps prior data visible with an explicit error after transport failure", () => {
    const retainedData = [{ timestamp: "old", value: 1 }];

    expect(
      monitorGraphDisplayState({
        latestData: undefined,
        retainedData,
        isError: true,
      }),
    ).toEqual({
      data: retainedData,
      showError: true,
      showGraph: true,
    });
  });

  it("never turns a first transport failure into an empty graph", () => {
    expect(
      monitorGraphDisplayState({
        latestData: undefined,
        retainedData: undefined,
        isError: true,
      }),
    ).toEqual({
      data: undefined,
      showError: true,
      showGraph: false,
    });
  });

  it("keeps previous placeholder data only for the same monitor id", () => {
    const previous = { result: [{ timestamp: "2026-11-11T12:00:00Z", value: 1000 }] };
    const placeholderForB = keepPreviousGraphDataForMonitor("alert-b");

    expect(
      placeholderForB(previous, { queryKey: ["alert-graph", "alert-b", "24h"] }),
    ).toBe(previous);
    expect(
      placeholderForB(previous, { queryKey: ["alert-graph", "alert-a", "24h"] }),
    ).toBeUndefined();
    expect(placeholderForB(previous, undefined)).toBeUndefined();
    expect(
      keepPreviousGraphDataForMonitor(null)(previous, {
        queryKey: ["alert-graph", null, "24h"],
      }),
    ).toBeUndefined();
  });
});
