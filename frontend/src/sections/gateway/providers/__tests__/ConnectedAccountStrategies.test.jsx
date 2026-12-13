import { describe, expect, it } from "vitest";
import { STRATEGY_LABELS } from "../ConnectedAccountTestResult";

describe("ConnectedAccountTestResult strategy labels", () => {
  it("maps all six server-supported account pool strategies", () => {
    expect(Object.keys(STRATEGY_LABELS).sort()).toEqual([
      "cache_sticky_balanced",
      "least_utilized",
      "oauth_first_api_fallback",
      "prefix_sticky",
      "priority_fallback",
      "round_robin",
    ]);
  });
});
