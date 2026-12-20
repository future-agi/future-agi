import { describe, expect, it } from "vitest";
import {
  countProviderRequests,
  hasRecentKeyActivity,
  isRequestLoggingExplicitlyOn,
  isRequestLoggingOff,
  resolveGatewayRequestCounter,
  summarizeProviderRequests,
} from "../requestCounter";
import { onboardingSteps } from "../steps";

describe("gateway requestCounter helpers", () => {
  it("distinguishes explicit logging-off, explicit logging-on, and unknown states", () => {
    expect(isRequestLoggingOff({ request_logging: false }, "raw_050")).toBe(
      true,
    );
    expect(isRequestLoggingOff({ storage_mode: "off" }, undefined)).toBe(true);
    expect(isRequestLoggingOff(undefined, "off")).toBe(true);
    expect(isRequestLoggingOff(undefined, undefined)).toBe(false);

    expect(
      isRequestLoggingExplicitlyOn({ request_logging: true }, undefined),
    ).toBe(true);
    expect(isRequestLoggingExplicitlyOn(undefined, "raw_050")).toBe(true);
    expect(isRequestLoggingExplicitlyOn(undefined, undefined)).toBe(false);
    expect(
      isRequestLoggingExplicitlyOn({ request_logging: false }, "raw_050"),
    ).toBe(false);
  });

  it("sums provider requests from both array and map shapes, splits errors, and detects key activity", () => {
    expect(
      countProviderRequests({
        providers: [
          { request_count: 3, error_count: 1 },
          { requests: 4, error_rate: 50 },
          { request_count: -1 },
        ],
      }),
    ).toBe(7);
    expect(
      summarizeProviderRequests({
        providers: {
          openai: { request_count: 2, error_count: 2 },
          anthropic: { requests: 5, error_rate: 20 },
        },
      }),
    ).toEqual({ totalCount: 7, errorCount: 3, successfulCount: 4 });
    expect(hasRecentKeyActivity([{ id: "k1", lastUsedAt: null }])).toBe(false);
    expect(
      hasRecentKeyActivity([
        { id: "k1", last_used_at: "2026-12-20T00:00:00Z" },
      ]),
    ).toBe(true);
  });

  it("flags logsNotArriving when logging is explicitly on, stored logs are 0, and gateway activity exists", () => {
    const missingFromCounter = resolveGatewayRequestCounter({
      logCount: 0,
      overviewTotalRequests: 5,
      overviewErrorRate: 0,
      logging: { request_logging: true, storage_mode: "raw_050" },
    });
    expect(missingFromCounter.logsNotArriving).toBe(true);
    expect(missingFromCounter.observedRequestCount).toBe(5);
    expect(missingFromCounter.observedSuccessfulCount).toBe(5);
    expect(missingFromCounter.effectiveRequestCount).toBe(5);

    const missingFromKey = resolveGatewayRequestCounter({
      logCount: 0,
      overviewTotalRequests: 0,
      apiKeys: [{ id: "k1", lastUsedAt: "2026-12-20T00:00:00Z" }],
      storageMode: "indexed_100",
    });
    expect(missingFromKey.logsNotArriving).toBe(true);
    expect(missingFromKey.hasKeyActivity).toBe(true);

    // Explicit totalLogCount=0 still flags missing logs even when requests failed.
    const missingTotalLogs = resolveGatewayRequestCounter({
      logCount: 0,
      totalLogCount: 0,
      overviewTotalRequests: 4,
      overviewErrorCount: 4,
      logging: { request_logging: true, storage_mode: "raw_050" },
    });
    expect(missingTotalLogs.logsNotArriving).toBe(true);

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
      overviewErrorCount: 3,
      logging: { request_logging: true, storage_mode: "raw_050" },
    });
    expect(arrived.logsNotArriving).toBe(false);
    expect(arrived.effectiveRequestCount).toBe(5);
  });

  it("does NOT false-alarm logsNotArriving when logging is on and all requests failed (error_count == total)", () => {
    const allErrorsByCount = resolveGatewayRequestCounter({
      logCount: 0,
      overviewTotalRequests: 6,
      overviewErrorCount: 6,
      apiKeys: [{ id: "k1", lastUsedAt: "2026-12-20T00:00:00Z" }],
      logging: { request_logging: true, storage_mode: "raw_050" },
    });
    expect(allErrorsByCount.observedRequestCount).toBe(6);
    expect(allErrorsByCount.observedErrorCount).toBe(6);
    expect(allErrorsByCount.observedSuccessfulCount).toBe(0);
    expect(allErrorsByCount.logsNotArriving).toBe(false);

    const allErrorsByRate = resolveGatewayRequestCounter({
      logCount: 0,
      overviewTotalRequests: 4,
      overviewErrorRate: 100,
      providerData: {
        providers: [{ request_count: 4, error_rate: 100 }],
      },
      apiKeys: [{ id: "k1", lastUsedAt: "2026-12-20T00:00:00Z" }],
      logging: { request_logging: true, storage_mode: "raw_050" },
    });
    expect(allErrorsByRate.observedSuccessfulCount).toBe(0);
    expect(allErrorsByRate.logsNotArriving).toBe(false);

    const allErrorsWithTotalLogRows = resolveGatewayRequestCounter({
      logCount: 0,
      totalLogCount: 6,
      overviewTotalRequests: 6,
      overviewErrorCount: 6,
      apiKeys: [{ id: "k1", lastUsedAt: "2026-12-20T00:00:00Z" }],
      logging: { request_logging: true, storage_mode: "raw_050" },
    });
    expect(allErrorsWithTotalLogRows.logsNotArriving).toBe(false);
  });

  it("does NOT mark GettingStarted step 3 done when logging is off and only failed attempts occurred", () => {
    const allFailedOff = resolveGatewayRequestCounter({
      logCount: 0,
      overviewTotalRequests: 5,
      overviewErrorCount: 5,
      apiKeys: [{ id: "k1", lastUsedAt: "2026-12-20T00:00:00Z" }],
      logging: { request_logging: false, storage_mode: "off" },
    });
    expect(allFailedOff.observedSuccessfulCount).toBe(0);

    const stepsAllFailed = onboardingSteps({
      providerCount: 1,
      keyCount: 1,
      requestCount: 0,
      gatewaySuccessfulRequestCount: allFailedOff.observedSuccessfulCount,
      loggingOff: allFailedOff.loggingOff,
    });
    const requestStepFailed = stepsAllFailed.find((s) => s.id === "request");
    expect(requestStepFailed.done).toBe(false);
    expect(requestStepFailed.status).toBe("not-ready");

    const partialSuccessOff = resolveGatewayRequestCounter({
      logCount: 0,
      overviewTotalRequests: 5,
      overviewErrorCount: 3,
      logging: { request_logging: false, storage_mode: "off" },
    });
    expect(partialSuccessOff.observedSuccessfulCount).toBe(2);

    const stepsWithSuccess = onboardingSteps({
      providerCount: 1,
      keyCount: 1,
      requestCount: 0,
      gatewaySuccessfulRequestCount: partialSuccessOff.observedSuccessfulCount,
      loggingOff: partialSuccessOff.loggingOff,
    });
    const requestStepDone = stepsWithSuccess.find((s) => s.id === "request");
    expect(requestStepDone.done).toBe(true);
    expect(requestStepDone.status).toBe("ready");
  });
});
