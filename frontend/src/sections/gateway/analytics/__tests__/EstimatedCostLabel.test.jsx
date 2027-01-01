import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";

import CostTotal from "../../components/CostTotal";
import { BillingSection } from "../../logs/RequestRoutingDetails";
import { overviewCost } from "../../utils/analyticsHelpers";
import {
  ESTIMATED_COST_HINT,
  costTotal,
  estimatedNote,
  isEstimatedCost,
} from "../../utils/formatters";

describe("estimated cost display", () => {
  it("marks totals with estimated_cost_requests > 0 as estimates", () => {
    const partial = costTotal("1.25", {
      unpriced: 0,
      estimated: 2,
      requests: 10,
      cell: true,
    });
    expect(partial.text).toBe("$1.25 (est.)");
    expect(partial.title).toContain(estimatedNote(2, 10));
    expect(partial.title).toContain("part of this total is an estimate");
    expect(partial.title).toMatch(/blocking budgets count.*conservatively/i);
    expect(partial.title).not.toMatch(/not counted in gateway budgets/i);

    const all = costTotal("1.25", {
      unpriced: 0,
      estimated: 5,
      requests: 5,
      cell: true,
    });
    expect(all.text).toBe("$1.25 (est.)");
    expect(all.title).toContain("this total is an estimate");
    expect(all.title).toMatch(/blocking budgets count.*conservatively/i);
    expect(all.title).not.toMatch(/not counted in gateway budgets/i);
  });

  it("leaves totals unchanged when estimated_cost_requests is 0 or absent", () => {
    const plain = costTotal("1.25", { unpriced: 0, requests: 10, cell: true });
    const zeroEst = costTotal("1.25", {
      unpriced: 0,
      estimated: 0,
      requests: 10,
      cell: true,
    });
    expect(zeroEst).toEqual(plain);
    expect(zeroEst.text).not.toContain("(est.)");
  });

  it("forwards estimated_cost_requests from overviewCost to CostTotal", () => {
    const props = overviewCost({
      total_cost: {
        value: "2.50",
        unpriced_requests: 0,
        estimated_cost_requests: 3,
      },
      total_requests: { value: 12 },
    });
    render(<CostTotal {...props} cell />);
    const el = screen.getByText("$2.50 (est.)");
    expect(el).toHaveAttribute(
      "title",
      expect.stringContaining("3 of 12 requests used an estimated cost"),
    );
  });

  it("identifies single requests with cost_source=unpriced and positive cost as estimates", () => {
    expect(
      isEstimatedCost({ cost: "0.04", metadata: { cost_source: "unpriced" } }),
    ).toBe(true);
    expect(
      isEstimatedCost({ cost: 0, metadata: { cost_source: "unpriced" } }),
    ).toBe(false);
    expect(
      isEstimatedCost({ cost: "0.04", metadata: { cost_source: "catalog" } }),
    ).toBe(false);
  });

  it("labels an estimated request honestly for blocking budgets", () => {
    render(
      <BillingSection
        log={{
          cost: "0.04",
          metadata: { billing_mode: "byok", cost_source: "unpriced" },
        }}
      />,
    );
    expect(screen.getByText(/\(estimate\)/)).toBeInTheDocument();
    const alert = screen.getByTestId("unpriced-cost-alert");
    expect(alert).toHaveTextContent(
      /estimate from the control plane catalogue.*counted conservatively/i,
    );
    expect(alert).not.toHaveTextContent(/did not count it/i);
    expect(ESTIMATED_COST_HINT).toMatch(
      /blocking budgets count.*conservatively/i,
    );
    expect(ESTIMATED_COST_HINT).not.toMatch(/did not count it/i);
  });
});
