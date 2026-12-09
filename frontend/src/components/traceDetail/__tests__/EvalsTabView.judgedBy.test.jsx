import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";

import EvalsTabView from "../EvalsTabView";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const row = {
  id: "row-1",
  eval_name: "Reply check",
  output_type: "pass_fail",
  result: true,
  explanation: "The reply answers the question.",
  spanId: "span-1",
};

const openExplanation = (overrides) => {
  render(<EvalsTabView evals={[{ ...row, ...overrides }]} />);
  fireEvent.click(screen.getByTestId(`evals-col-name-${row.id}`));
  return within(screen.getByTestId("eval-explanation-header"));
};

describe("Evals tab judge attribution", () => {
  it("shows the judge model named by trace detail", () => {
    const header = openExplanation({ judge_model: "mock-judge-1" });

    expect(header.getByTestId("eval-explanation-model")).toHaveTextContent(
      "Judged by mock-judge-1",
    );
  });

  it.each([
    ["null", { judge_model: null }],
    ["absent", {}],
  ])("omits judge attribution when judge_model is %s", (_state, overrides) => {
    const header = openExplanation(overrides);

    expect(
      header.queryByTestId("eval-explanation-model"),
    ).not.toBeInTheDocument();
    expect(header.queryByText(/Judged by/)).not.toBeInTheDocument();
  });
});
