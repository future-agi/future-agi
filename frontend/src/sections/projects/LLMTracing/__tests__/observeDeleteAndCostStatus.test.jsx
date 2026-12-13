import React from "react";
import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { endpoints } from "src/utils/axios";
import CostCell from "../Renderers/CostCell";
import TraceSummaryUsage from "src/components/traceDetail/TraceSummaryUsage";

describe("Observe trace delete endpoint wiring", () => {
  it("defines endpoints.project.deleteTraces on the real endpoints map", () => {
    const pid = "11111111-2222-3333-4444-555555555555";
    expect(typeof endpoints.project.deleteTraces).toBe("function");
    expect(endpoints.project.deleteTraces(pid)).toContain(
      `/tracer/project/${pid}/traces/delete/`
    );
  });
});

describe("Observe CostCell and TraceSummaryUsage explicit $0 vs unknown vs partial", () => {
  it("renders $0.00 for known-free explicit zero usage (never Unknown)", () => {
    render(
      <CostCell
        value={0}
        data={{
          cost: 0,
          total_tokens: 121,
          cost_status: "known",
          price_known: true,
        }}
      />
    );
    expect(screen.queryByTestId("cost-cell-unknown")).toBeNull();
    expect(screen.getByText(/\$0\.00/)).toBeTruthy();
  });

  it("renders Unknown when backend marks cost_status=unknown", () => {
    render(
      <CostCell
        value={null}
        data={{
          cost: null,
          total_tokens: 121,
          cost_status: "unknown",
          price_known: false,
        }}
      />
    );
    expect(screen.getByTestId("cost-cell-unknown")).toBeTruthy();
  });

  it("renders partial marker when backend marks cost_status=partial", () => {
    render(
      <CostCell
        value={0.037}
        data={{
          cost: 0.037,
          total_tokens: 242,
          cost_status: "partial",
          price_known: false,
        }}
      />
    );
    expect(screen.getByTestId("cost-cell-partial").textContent).toContain("+ unknown");
  });

  it("TraceSummaryUsage keeps $0.00 for known-free and shows Unknown/partial for backend signals", () => {
    const { rerender } = render(
      <TraceSummaryUsage
        summary={{
          total_tokens: 121,
          total_cost: 0,
          cost_status: "known",
          price_known: true,
        }}
      />
    );
    expect(screen.getByTestId("trace-summary-price").textContent).not.toContain("Unknown");

    rerender(
      <TraceSummaryUsage
        summary={{
          total_tokens: 121,
          total_cost: null,
          cost_status: "unknown",
          price_known: false,
        }}
      />
    );
    expect(screen.getByTestId("trace-summary-price").textContent).toContain("Unknown price");

    rerender(
      <TraceSummaryUsage
        summary={{
          total_tokens: 242,
          total_cost: 0.037,
          cost_status: "partial",
          price_known: false,
        }}
      />
    );
    expect(screen.getByTestId("trace-summary-price").textContent).toContain("+ unknown");
  });
});
