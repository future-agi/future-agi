// The compare Matrix's Cost vs quality panel rounds its amounts the way the
// rest of the compare page does: `$0.0013 per solved task`, never the long
// float `$0.00133333333333`.
import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";
import ParetoStrip from "../ParetoStrip";

afterEach(cleanup);

const point = (id, label, costPerRow, quality, p50) => ({
  id,
  label,
  cost: costPerRow,
  costPerRow,
  quality,
  pass: Math.round(quality * 20),
  n: 20,
  p50,
});

const p3 = point("r3", "#3", 0.0012, 0.9, 1234.5);
const p4 = point("r4", "#4", 0.0016, 0.5, 914.4);
const model = { x: "cost", points: [p3, p4], frontier: [p3] };

describe("Spend vs quality panel on the compare Matrix", () => {
  it("rounds the best-value spend per solved task to $0.0013", () => {
    render(
      <ParetoStrip
        model={model}
        colors={{ r3: { solid: "#7B5CF5" }, r4: { solid: "#E5484D" } }}
        runsById={{}}
        open
        x="cost"
        y="pass_at_1"
        onAxis={() => {}}
        onPick={() => {}}
        onToggle={() => {}}
      />,
    );
    const line = screen.getByTestId("pareto-best-value-text");
    expect(line).toHaveTextContent("$0.0013 per solved task");
    expect(line.textContent).not.toMatch(/0\.00133/);
  });
});
