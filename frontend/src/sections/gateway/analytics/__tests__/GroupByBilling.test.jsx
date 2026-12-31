import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";

import CostAnalytics from "../CostAnalytics";

// The analytics API groups by billing mode as well as provider, naming the
// groups "Future AGI credits", "Own key" (and "unknown" for requests that
// recorded none): agentcc/services/analytics.py _annotate_tag_group. The
// Usage, Cost and Errors tabs share one Group by list, which offers it.

const mockUseAnalyticsCost = vi.fn();

vi.mock("../hooks/useAnalyticsCost", () => ({
  useAnalyticsCost: (...args) => mockUseAnalyticsCost(...args),
}));

vi.mock("react-apexcharts", () => ({
  default: (props) => <div data-testid={`chart-${props.type}`} />,
}));

const group = (name, totalCost, percentage, requests) => ({
  name,
  total_cost: totalCost,
  percentage,
  request_count: requests,
  priced_request_count: requests,
  unpriced_request_count: 0,
  unpriced_requests: 0,
  total_tokens: requests * 100,
  avg_cost_per_request: (Number(totalCost) / requests).toFixed(6),
});

describe("Group by billing mode", () => {
  beforeEach(() => {
    mockUseAnalyticsCost.mockReset();
    mockUseAnalyticsCost.mockReturnValue({
      isLoading: false,
      data: {
        // get_cost_breakdown's own fields.
        group_by: "billing_mode",
        total_cost: "3.000000",
        priced_request_count: 7,
        unpriced_request_count: 0,
        unpriced_requests: 0,
        breakdown: [
          group("Future AGI credits", "2.000000", 66.67, 3),
          group("Own key", "1.000000", 33.33, 4),
        ],
      },
    });
  });

  it("Cost offers Billing and asks the API for group_by billing_mode", () => {
    render(<CostAnalytics start="2026-10-01" end="2026-10-22" />);

    fireEvent.click(screen.getByRole("button", { name: "Billing mode" }));

    expect(mockUseAnalyticsCost).toHaveBeenLastCalledWith(
      expect.objectContaining({ groupBy: "billing_mode" }),
    );
    expect(screen.getByText("Cost by Billing mode")).toBeInTheDocument();
  });
});
