import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";

import EvalsTabView from "../EvalsTabView";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const row = {
  id: "row-1",
  eval_name: "Reply check",
  output_type: "pass_fail",
  result: true,
  explanation: "The reply names the **order number**.",
  spanId: "span-1",
};

const openExplanation = (overrides = {}) => {
  render(<EvalsTabView evals={[{ ...row, ...overrides }]} />);
  fireEvent.click(screen.getByTestId(`evals-col-name-${row.id}`));
  return within(screen.getByTestId("eval-explanation-header"));
};

const originalClipboard = Object.getOwnPropertyDescriptor(
  navigator,
  "clipboard",
);

describe("Evals tab expanded explanation", () => {
  afterEach(() => {
    if (originalClipboard)
      Object.defineProperty(navigator, "clipboard", originalClipboard);
    else delete navigator.clipboard;
  });

  it.each([
    [{}, "Pass"],
    [{ output_type: "score", score: 72 }, "72%"],
    [
      { output_type: "choice", score_items: ["Well grounded"] },
      "Well grounded",
    ],
  ])("repeats the result from the Score cell for %j", (overrides, label) => {
    const header = openExplanation(overrides);

    expect(header.getByText("Explanation")).toBeVisible();
    expect(header.getByTestId("eval-explanation-result")).toHaveTextContent(
      label,
    );
    expect(screen.getByTestId("eval-score-cell")).toHaveTextContent(label);
  });

  it.each([
    ["judge_model", "judge-one"],
    ["eval_model", "judge-two"],
    ["evaluator_model", "judge-three"],
  ])("names the judge from %s when the row has it", (field, model) => {
    const header = openExplanation({ [field]: ` ${model} ` });

    expect(header.getByTestId("eval-explanation-model")).toHaveTextContent(
      `Judged by ${model}`,
    );
  });

  it("omits the judge and result when the row does not identify them", () => {
    const header = openExplanation({ result: null, judge_model: "  " });

    expect(header.queryByTestId("eval-explanation-model")).toBeNull();
    expect(header.queryByTestId("eval-explanation-result")).toBeNull();
  });

  it("does not name the span's plain model as the judge", () => {
    const header = openExplanation({ model: "agent-model" });

    expect(header.queryByTestId("eval-explanation-model")).toBeNull();
    expect(header.queryByText(/Judged by/)).toBeNull();
  });

  it("copies the original explanation and confirms it without closing the row", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    const header = openExplanation();

    const copy = header.getByRole("button", { name: "Copy explanation" });
    fireEvent.click(copy);

    expect(writeText).toHaveBeenCalledWith(row.explanation);
    expect(await within(copy).findByText("Copied")).toBeInTheDocument();
    expect(screen.getByText("order number")).toBeVisible();
  });
});
