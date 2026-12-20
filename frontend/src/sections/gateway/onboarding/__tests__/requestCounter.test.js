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

  it("reconciles stored log counts, live gateway counters, and API key activity", () => {
    const fromCounter = resolveGatewayRequestCounter({
      logCount: 0,
      overviewTotalRequests: 5,
      overviewErrorRate: 0,
      logging: { request_logging: true, storage_mode: "raw_050" },
    });
    expect(fromCounter.loggingOn).toBe(true);
    expect(fromCounter.loggingOff).toBe(false);
    expect(fromCounter.observedRequestCount).toBe(5);
    expect(fromCounter.observedSuccessfulCount).toBe(5);
    expect(fromCounter.effectiveRequestCount).toBe(5);

    const fromKey = resolveGatewayRequestCounter({
      logCount: 0,
      overviewTotalRequests: 0,
      apiKeys: [{ id: "k1", lastUsedAt: "2026-12-20T00:00:00Z" }],
      storageMode: "indexed_100",
    });
    expect(fromKey.hasKeyActivity).toBe(true);
    expect(fromKey.effectiveRequestCount).toBe(0);

    const loggingOff = resolveGatewayRequestCounter({
      logCount: 0,
      overviewTotalRequests: 5,
      logging: { request_logging: false, storage_mode: "off" },
    });
    expect(loggingOff.loggingOff).toBe(true);
    expect(loggingOff.effectiveRequestCount).toBe(5);

    const arrived = resolveGatewayRequestCounter({
      logCount: 2,
      overviewTotalRequests: 5,
      overviewErrorCount: 3,
      logging: { request_logging: true, storage_mode: "raw_050" },
    });
    expect(arrived.observedErrorCount).toBe(3);
    expect(arrived.observedSuccessfulCount).toBe(2);
    expect(arrived.effectiveRequestCount).toBe(5);
  });

  it("splits all-error traffic into zero successful requests", () => {
    const allErrorsByCount = resolveGatewayRequestCounter({
      logCount: 0,
      overviewTotalRequests: 5,
      overviewErrorCount: 5,
      apiKeys: [{ id: "k1", lastUsedAt: "2026-12-20T00:00:00Z" }],
      logging: { request_logging: true, storage_mode: "raw_050" },
    });
    expect(allErrorsByCount.observedRequestCount).toBe(5);
    expect(allErrorsByCount.observedErrorCount).toBe(5);
    expect(allErrorsByCount.observedSuccessfulCount).toBe(0);

    const allErrorsByRate = resolveGatewayRequestCounter({
      logCount: 0,
      overviewTotalRequests: 4,
      overviewErrorRate: 100,
      providerData: { providers: [{ request_count: 4, error_rate: 100 }] },
      apiKeys: [{ id: "k1", lastUsedAt: "2026-12-20T00:00:00Z" }],
      logging: { request_logging: true, storage_mode: "raw_050" },
    });
    expect(allErrorsByRate.observedErrorCount).toBe(4);
    expect(allErrorsByRate.observedSuccessfulCount).toBe(0);
  });

  it("does NOT complete GettingStarted step 3 when logging is off and all requests failed", () => {
    const allErrorsOff = resolveGatewayRequestCounter({
      logCount: 0,
      overviewTotalRequests: 3,
      overviewErrorRate: 100,
      apiKeys: [{ id: "k1", lastUsedAt: "2026-12-20T00:00:00Z" }],
      logging: { request_logging: false, storage_mode: "off" },
    });
    const stepsAllFailed = onboardingSteps({
      readiness: { source: "ready", key: "ready", managed: "not-ready" },
      requestQuery: {
        data: 0,
        isError: false,
        isPending: false,
        isLoading: false,
      },
      gatewaySuccessfulRequestCount: allErrorsOff.observedSuccessfulCount,
      loggingOff: allErrorsOff.loggingOff,
    });
    const requestStepFailed = stepsAllFailed.find((s) => s.id === "request");
    expect(requestStepFailed.done).toBe(false);
    expect(requestStepFailed.status).toBe("not-ready");

    // Once at least one request succeeded, step 3 completes when logging is off.
    const partialSuccessOff = resolveGatewayRequestCounter({
      logCount: 0,
      overviewTotalRequests: 3,
      overviewErrorCount: 2,
      logging: { request_logging: false, storage_mode: "off" },
    });
    const stepsWithSuccess = onboardingSteps({
      readiness: { source: "ready", key: "ready", managed: "not-ready" },
      requestQuery: {
        data: 0,
        isError: false,
        isPending: false,
        isLoading: false,
      },
      gatewaySuccessfulRequestCount: partialSuccessOff.observedSuccessfulCount,
      loggingOff: partialSuccessOff.loggingOff,
    });
    const requestStepDone = stepsWithSuccess.find((s) => s.id === "request");
    expect(requestStepDone.done).toBe(true);
    expect(requestStepDone.status).toBe("ready");
  });
});
