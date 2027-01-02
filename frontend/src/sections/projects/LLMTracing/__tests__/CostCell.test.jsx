import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import CostCell from "../Renderers/CostCell";

vi.mock("src/components/iconify", () => ({ default: () => null }));

describe("CostCell precision", () => {
  it.each([
    [3e-8, "$0.00000003"],
    [2.37e-5, "$0.0000237"],
    [0, "$0.00"],
    [null, "-"],
  ])(
    "renders %s without confusing positive usage with zero",
    (value, expected) => {
      render(<CostCell value={value} data={{}} />);
      expect(screen.getByText(expected, { exact: true })).toBeInTheDocument();
    },
  );
});

// The trace list API returns a trace's cost as the float sum of its spans'
// costs (0 + 0.1 + 0.2 + 0.3 = 0.6000000000000001). The grid reads it by the
// trace drawer's rule (formatCost: twelve significant digits), so grid and
// drawer agree and binary noise never reaches the cell.
describe("CostCell drops float noise from summed costs", () => {
  const receivedCallsOnly = {
    _captureCoverage: {
      scope: "observed_requests",
      source_summary_present: true,
      request_count: 3,
      coverage_unknown: true,
    },
  };
  it.each([
    ["0.1 + 0.2 + 0.3", 0.1 + 0.2 + 0.3, {}, "$0.60"],
    [
      "0.1 + 0.2 + 0.3 counting only received calls",
      0.1 + 0.2 + 0.3,
      receivedCallsOnly,
      "$0.60*",
    ],
    ["0.1 + 0.2", 0.1 + 0.2, {}, "$0.30"],
  ])("renders %s as money", (_name, value, data, expected) => {
    const { container } = render(<CostCell value={value} data={data} />);
    expect(container.textContent).toBe(expected);
  });
});

// The trace list API reports price availability apart from the amount
// (cost_status / price_known). Three traces for a model with no catalog price:
// an explicit $0.037, an explicit 0 (known free) and no cost at all.
describe("CostCell tells unpriced usage from known free usage", () => {
  const tokens = {
    prompt_tokens: 100,
    completion_tokens: 21,
    total_tokens: 121,
  };
  it.each([
    [
      "explicit amount",
      { ...tokens, cost: 0.037, cost_status: "known", price_known: true },
      "$0.037",
    ],
    [
      "explicit zero",
      { ...tokens, cost: 0, cost_status: "known", price_known: true },
      "$0.00",
    ],
    [
      "no price",
      { ...tokens, cost: null, cost_status: "unknown", price_known: false },
      "Unknown",
    ],
  ])("renders the %s row", (_name, row, expected) => {
    const { container } = render(<CostCell value={row.cost} data={row} />);
    expect(container.textContent).toBe(expected);
  });

  it("explains the unknown price on hover", () => {
    render(
      <CostCell
        value={null}
        data={{
          ...tokens,
          cost: null,
          cost_status: "unknown",
          price_known: false,
        }}
      />,
    );
    const cell = screen.getByTestId("cost-cell-unknown-price");
    expect(cell).toHaveAttribute(
      "aria-label",
      "Price unknown for this model. This usage is unpriced, not free.",
    );
  });

  it("never guesses an unknown price from a zero cost with tokens", () => {
    const { container } = render(<CostCell value={0} data={{ ...tokens }} />);
    expect(container.textContent).toBe("$0.00");
  });

  it("keeps a dash for a missing cost without a price signal", () => {
    const { container } = render(
      <CostCell value={null} data={{ ...tokens }} />,
    );
    expect(container.textContent).toBe("-");
  });
});
