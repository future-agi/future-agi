import { describe, expect, it } from "vitest";
import {
  countProviderRequests,
  hasRecentKeyActivity,
  isRequestLoggingExplicitlyOn,
  isRequestLoggingOff,
  resolveGatewayRequestCounter,
} from "../requestCounter";

describe("gateway requestCounter helpers", () => {
  it("distinguishes explicit logging-off, explicit logging-on, and unknown states", () => {
    expect(isRequestLoggingOff({ request_logging: false }, "raw_050")).toBe(true);
    expect(isRequestLoggingOff({ storage_mode: "off" }, undefined)).toBe(true);
    expect(isRequestLoggingOff(undefined, "off")).toBe(true);
    expect(isRequestLoggingOff(undefined, undefined)).toBe(false);

    expect(isRequestLoggingExplicitlyOn({ request_logging: true }, undefined)).toBe(true);
    expect(isRequestLoggingExplicitlyOn(undefined, "raw_050")).toBe(true);
    expect(isRequestLoggingExplicitlyOn(undefined, undefined)).toBe(false);
    expect(isRequestLoggingExplicitlyOn({ request_logging: false }, "raw_050")).toBe(false);
  });

  it("sums provider requests from both array and map shapes and detects key activity", () => {
    expect(
      countProviderRequests({
        providers: [{ request_count: 3 }, { requests: 4 }, { request_count: -1 }],
      }),
    ).toBe(7);
    expect(
      countProviderRequests({
        providers: { openai: { request_count: 2 }, anthropic: { requests: 5 } },
      }),
    ).toBe(7);
    expect(hasRecentKeyActivity([{ id: "k1", lastUsedAt: null }])).toBe(false);
    expect(
      hasRecentKeyActivity([{ id: "k1", last_used_at: "2026-12-20T00:00:00Z" }]),
    ).toBe(true);
  });

  it("flags logsNotArriving only when logging is explicitly on, logCount is 0, and gateway activity exists", () => {
    const missingFromCounter = resolveGatewayRequestCounter({
      logCount: 0,
      overviewTotalRequests: 5,
      logging: { request_logging: true, storage_mode: "raw_050" },
    });
    expect(missingFromCounter.logsNotArriving).toBe(true);
    expect(missingFromCounter.observedRequestCount).toBe(5);
    expect(missingFromCounter.effectiveRequestCount).toBe(5);

    const missingFromKey = resolveGatewayRequestCounter({
      logCount: 0,
      overviewTotalRequests: 0,
      apiKeys: [{ id: "k1", lastUsedAt: "2026-12-20T00:00:00Z" }],
      storageMode: "indexed_100",
    });
    expect(missingFromKey.logsNotArriving).toBe(true);
    expect(missingFromKey.hasKeyActivity).toBe(true);

    // When logging is explicitly off, logsNotArriving stays false (logging-off banner takes precedence).
    const loggingOff = resolveGatewayRequestCounter({
      logCount: 0,
      overviewTotalRequests: 5,
      logging: { request_logging: false, storage_mode: "off" },
    });
    expect(loggingOff.loggingOff).toBe(true);
    expect(loggingOff.logsNotArriving).toBe(false);

    // When config is unknown, never flash a false logsNotArriving warning.
    const unknownConfig = resolveGatewayRequestCounter({
      logCount: 0,
      overviewTotalRequests: 10,
    });
    expect(unknownConfig.logsNotArriving).toBe(false);

    // Once logs arrive, logsNotArriving clears.
    const arrived = resolveGatewayRequestCounter({
      logCount: 2,
      overviewTotalRequests: 5,
      logging: { request_logging: true, storage_mode: "raw_050" },
    });
    expect(arrived.logsNotArriving).toBe(false);
    expect(arrived.effectiveRequestCount).toBe(5);
  });
});
