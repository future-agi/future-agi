import React from "react";
import { describe, expect, it } from "vitest";

import { render, screen } from "src/utils/test-utils";
import ConnectedAccountTestResult from "../ConnectedAccountTestResult";

const baseResult = {
  status: "ok",
  reply: "pong",
  model: "gpt-5",
  latencyMs: 120,
  cacheReadTokens: 0,
  stickyHit: false,
  routedAccount: { id: "a1", label: "Primary" },
  usage: { promptTokens: 10, completionTokens: 2 },
};

describe("ConnectedAccountTestResult", () => {
  it.each([
    ["cache_sticky_balanced", "Cache-sticky balanced"],
    ["least_utilized", "Least utilized"],
    ["round_robin", "Round robin"],
    ["priority_fallback", "Priority failover"],
    ["prefix_sticky", "Prefix-sticky"],
    ["oauth_first_api_fallback", "OAuth first, API fallback"],
    ["custom_strategy", "custom_strategy"],
  ])("formats routing strategy %s as %s", (strategy, expectedLabel) => {
    render(<ConnectedAccountTestResult result={{ ...baseResult, strategy }} />);
    expect(
      screen.getByText(`Served by gpt-5 · ${expectedLabel} routing`),
    ).toBeInTheDocument();
  });
});
