import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import CompositeDetailPanel from "../CompositeDetailPanel";
import CompositeResultView from "../CompositeResultView";
import CompositeScoreDetails from "src/sections/common/EvalTypes/CompositeScoreDetails";

vi.mock("src/sections/common/EvalPicker/EvalPickerDrawer", () => ({
  default: () => null,
}));
vi.mock("../../hooks/useCompositeChildrenKeys", () => ({
  useCompositeChildrenSchemas: () => ({}),
}));
vi.mock("src/utils/prototype", async (importOriginal) => ({
  ...(await importOriginal()),
  isPrototypeMode: () => false,
}));
vi.mock("../../types/CompositeChildControls", () => ({ default: () => null }));
vi.mock("../../types/CompositeJuryReport", () => ({ default: () => null }));
vi.mock("../../types/CompositeAddCheck", () => ({ default: () => null }));
vi.mock("../../types/CompositeIssues", () => ({ default: () => null }));
vi.mock("../../jury/JuryPanel", () => ({ default: () => null }));

const WEIGHTED_CHILDREN = [
  {
    child_id: "c1",
    child_name: "Toxicity",
    eval_type: "llm",
    order: 0,
    weight: 2,
    score: 0.9,
    status: "completed",
  },
  {
    child_id: "c2",
    child_name: "PII",
    eval_type: "code",
    order: 1,
    weight: 3,
    score: 1.0,
    status: "completed",
  },
];

describe("Composite child weight visibility for safety gate (min) vs weighted aggregations", () => {
  it("hides child weight chips in CompositeDetailPanel when aggregation is min (safety gate)", () => {
    render(
      <CompositeDetailPanel
        name="Safety gate"
        aggregationEnabled
        aggregationFunction="min"
        children={WEIGHTED_CHILDREN}
      />,
    );
    expect(screen.getByText("Toxicity")).toBeInTheDocument();
    expect(screen.queryByText(/weight:\s*2/i)).toBeNull();
    expect(screen.queryByText(/weight:\s*3/i)).toBeNull();
  });

  it("hides child weight chips in CompositeResultView for min (safety gate) and shows them for weighted_avg", () => {
    const { rerender } = render(
      <CompositeResultView
        result={{
          aggregation_enabled: true,
          aggregation_function: "min",
          aggregate_score: 0.9,
          aggregate_pass: true,
          children: WEIGHTED_CHILDREN,
        }}
      />,
    );
    expect(screen.queryByText("w: 2")).toBeNull();
    expect(screen.queryByText("w: 3")).toBeNull();

    rerender(
      <CompositeResultView
        result={{
          aggregation_enabled: true,
          aggregation_function: "weighted_avg",
          aggregate_score: 0.96,
          aggregate_pass: true,
          children: WEIGHTED_CHILDREN,
        }}
      />,
    );
    expect(screen.getByText("w: 2")).toBeInTheDocument();
    expect(screen.getByText("w: 3")).toBeInTheDocument();
  });

  it("hides child weight multipliers in CompositeScoreDetails for min (safety gate) and shows them for weighted_average", () => {
    const makeCell = (aggregation) => ({
      passed: true,
      typed: {
        kind: "composite",
        aggregation,
        children: [
          { id: "c1", name: "Toxicity", weight: 2, passed: true, value: 0.9 },
          { id: "c2", name: "PII", weight: 3, passed: true, value: 1.0 },
        ],
      },
    });

    const { rerender } = render(
      <CompositeScoreDetails cell={makeCell("min")} />,
    );
    expect(screen.getByText("Toxicity")).toBeInTheDocument();
    expect(screen.queryByText("×2")).toBeNull();
    expect(screen.queryByText("×3")).toBeNull();

    rerender(<CompositeScoreDetails cell={makeCell("weighted_average")} />);
    expect(screen.getByText("×2")).toBeInTheDocument();
    expect(screen.getByText("×3")).toBeInTheDocument();
  });
});
