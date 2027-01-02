import React from "react";
import { render } from "src/utils/test-utils";
import { describe, expect, it, vi } from "vitest";
import { AGENT_TYPES } from "src/sections/agents/constants";
import CallDetails from "../CallDetails";
import SystemMetrics from "../SystemMetrics";

describe("PerformanceMetrics card top spacing", () => {
  it("does not add extra positive top margin inside CallDetails", () => {
    const { container } = render(
      <CallDetails
        data={{ total_calls: 12, connected_calls: 10 }}
        expanded={false}
        handleSetFilter={vi.fn()}
        agentType={AGENT_TYPES.VOICE}
      />,
    );

    const stack = container.querySelector(".MuiStack-root");
    expect(stack).not.toBeNull();
    const marginTop = parseFloat(window.getComputedStyle(stack).marginTop || "0");
    expect(marginTop).toBeLessThanOrEqual(0);
  });

  it("does not add extra positive top margin inside SystemMetrics", () => {
    const { container } = render(
      <SystemMetrics
        data={{ avg_call_duration: "45", avg_latency: "320" }}
        expanded={false}
      />,
    );

    const grid = container.querySelector(".MuiGrid-container");
    expect(grid).not.toBeNull();
    // jsdom does not resolve MUI's negative Grid spacing (it reads 0), so assert
    // only that the removed positive `my` override is gone.
    const marginTop = parseFloat(window.getComputedStyle(grid).marginTop || "0");
    expect(marginTop).toBeLessThanOrEqual(0);
  });
});
