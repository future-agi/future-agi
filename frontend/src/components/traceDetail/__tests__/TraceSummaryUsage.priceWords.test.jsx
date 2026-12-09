import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import TraceSummaryUsage from "../TraceSummaryUsage";

const PARTIAL = { coverage_unknown: true, request_count: 3 };
const ZERO_NOTE = "received calls priced at $0";

const renderUsage = (totalCost, coverage, totalTokens = 240) =>
  render(
    <TraceSummaryUsage
      summary={{ total_tokens: totalTokens, total_cost: totalCost }}
      coverage={coverage}
    />,
  );

describe("trace summary price words", () => {
  it.each([
    ["complete capture", undefined, "-"],
    ["partial capture", PARTIAL, "Observed cost: -"],
  ])("keeps the missing price label under %s", (_capture, coverage, label) => {
    renderUsage(null, coverage);
    expect(screen.getByText(label, { exact: true })).toBeVisible();
    expect(screen.queryByText(ZERO_NOTE)).not.toBeInTheDocument();
  });

  it("keeps the received-calls note on one line with the price", () => {
    renderUsage("0.00", PARTIAL);
    const group = screen.getByTestId("trace-summary-price");
    const note = within(group).getByText(ZERO_NOTE);
    expect(within(group).getByText("Observed cost: $0.00")).toBeVisible();
    const style = window.getComputedStyle(group);
    expect(style.display).toBe("inline-flex");
    expect(style.whiteSpace).toBe("nowrap");
    expect(note).toHaveAttribute(
      "title",
      expect.stringMatching(/not received/),
    );
  });

  it("adds no note to a non-zero observed price", () => {
    renderUsage(0.000042000000000000004, PARTIAL);
    expect(screen.getByText("Observed cost: $0.000042")).toBeVisible();
    expect(screen.queryByText(ZERO_NOTE)).not.toBeInTheDocument();
  });

  it.each([
    ["recorded zero", 0, "$0.00"],
    ["missing price", null, "-"],
  ])(
    "keeps a %s distinct when a trace has zero tokens",
    (_case, price, label) => {
      renderUsage(price, undefined, 0);
      expect(screen.getByText("0 tokens", { exact: true })).toBeVisible();
      expect(screen.getByText(label, { exact: true })).toBeVisible();
      expect(screen.queryByText(ZERO_NOTE)).not.toBeInTheDocument();
    },
  );

  it("keeps zero observed tokens separate from the price note", () => {
    renderUsage(0, PARTIAL, 0);
    expect(screen.getByText("0 observed tokens")).toBeVisible();
    expect(screen.getByText(ZERO_NOTE)).toBeVisible();
  });

  it("keeps the original placeholders when figures are not recorded", () => {
    renderUsage(null, PARTIAL, null);
    expect(
      screen.getByText("- observed tokens", { exact: true }),
    ).toBeVisible();
    expect(screen.getByText("Observed cost: -", { exact: true })).toBeVisible();
  });
});
