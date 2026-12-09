// The judge that produced an eval result is named on its row, without
// expanding it: also on an errored row, whose expanded area carries the
// cause and no explanation header.
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";

import EvalsTabView from "../EvalsTabView";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const passRow = {
  id: "row-pass",
  eval_name: "Answer is grounded",
  output_type: "Pass/Fail",
  result: true,
  score: 100,
  explanation: "The answer cites the policy.",
  spanId: "span-child",
};

const errorRow = {
  id: "row-error",
  eval_name: "Answer is grounded",
  output_type: "Pass/Fail",
  result: null,
  score: null,
  status: "errored",
  error: true,
  error_message:
    "No input received for any of 'output'. Please check your inputs.",
  spanId: "span-root",
};

const nameCell = (id) => within(screen.getByTestId(`evals-col-name-${id}`));

describe("Evals tab row names its judge", () => {
  it("shows Judged by on a collapsed passing row", () => {
    render(
      <EvalsTabView evals={[{ ...passRow, judge_model: "gpt-4o-mini" }]} />,
    );

    expect(
      nameCell("row-pass").getByText("Judged by gpt-4o-mini", { exact: true }),
    ).toBeVisible();
    expect(
      screen.queryByTestId("eval-explanation-header"),
    ).not.toBeInTheDocument();
  });

  it("shows Judged by on an errored row", () => {
    render(
      <EvalsTabView evals={[{ ...errorRow, judge_model: "gpt-4o-mini" }]} />,
    );

    expect(
      nameCell("row-error").getByText("Judged by gpt-4o-mini", { exact: true }),
    ).toBeVisible();
  });

  it.each([
    ["absent", {}],
    ["null", { judge_model: null }],
    ["blank", { judge_model: "   " }],
  ])("shows no judge when judge_model is %s", (_state, overrides) => {
    render(
      <EvalsTabView
        evals={[
          { ...passRow, ...overrides },
          { ...errorRow, ...overrides },
        ]}
      />,
    );

    expect(screen.queryByText(/Judged by/)).not.toBeInTheDocument();
  });
});
