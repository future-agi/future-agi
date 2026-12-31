import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

// The real colours are CSS variables, which jsdom does not compute.
vi.mock("src/utils/utils", async (importOriginal) => ({
  ...(await importOriginal()),
  interpolateColorBasedOnScore: (score) =>
    score > 0 ? "rgb(0, 128, 0)" : "rgb(255, 0, 0)",
}));

import ToolEvaluationCellRenderer from "../CellRenderers/ToolEvaluationCellRenderer";

const background = (value, status) => {
  render(
    <ToolEvaluationCellRenderer
      value={{ type: "Pass/Fail", value, status, reason: "", error: false }}
    />,
  );
  return window.getComputedStyle(screen.getByText(value)).backgroundColor;
};

describe("the tool evaluation cell", () => {
  it("colours a pass and a fail, but not a tool call that was not checked", () => {
    expect(background("Passed", "completed")).toBe("rgb(0, 128, 0)");
    expect(background("Failed", "completed")).toBe("rgb(255, 0, 0)");
    expect(background("Skipped", "skipped")).toBe("rgba(0, 0, 0, 0)");
  });
});
