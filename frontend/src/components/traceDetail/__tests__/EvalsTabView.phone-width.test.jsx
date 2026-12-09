import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";

import EvalsTabView from "../EvalsTabView";

// On a 390px phone the trace drawer's span Evals tab is about 225px wide.
// Its columns are percentages of that, so the 15% Score column was narrower
// than a "Pass" badge (drawn over Span), "View span" ran off the right edge,
// and the search box would not shrink, pushing "Add Evals" off screen. On a
// phone rows with View span stack (name, span, result, action) and the search
// box gives up width. From sm up nothing changes.

const PHONE = "@media(max-width:599.95px)";

const passed = {
  id: "e1",
  eval_name: "answer-check-mwxltg6q-phone",
  output_type: "pass_fail",
  result: true,
  score: 100,
  spanName: "openai.chat",
  spanId: "span-1",
};

describe("span Evals tab on a phone", () => {
  it("stacks rows that have View span on phones instead of scrolling them sideways", () => {
    render(
      <EvalsTabView
        evals={[passed]}
        onSelectSpan={vi.fn()}
        onAddEvals={vi.fn()}
      />,
    );
    const headerRow = screen.getByTestId("evals-col-header-name").parentElement;
    const dataRow = screen.getByTestId("evals-col-name-e1").parentElement;

    expect(rulesOf(headerRow)[PHONE]?.display).toBe("none");
    expect(rulesOf(dataRow)[PHONE]).toMatchObject({
      display: "grid",
      "min-width": "0",
    });
    // Desktop rows keep their percentage layout with no minimum width.
    for (const row of [headerRow, dataRow]) {
      expect(rulesOf(row).base["min-width"]).toBeUndefined();
    }
    expect(screen.getByText("View span")).toBeInTheDocument();
  });

  it("lets the search box shrink so Add Evals stays on screen", () => {
    render(
      <EvalsTabView
        evals={[passed]}
        onSelectSpan={vi.fn()}
        onAddEvals={vi.fn()}
      />,
    );
    const input = screen.getByPlaceholderText("Search evals...");

    expect(rulesOf(input)[PHONE]?.["min-width"]).toBe("0");
    expect(rulesOf(input.parentElement)[PHONE]?.["min-width"]).toBe("0");
    expect(rulesOf(input).base["min-width"]).toBeUndefined();
    expect(rulesOf(input.parentElement).base["min-width"]).toBeUndefined();
    expect(screen.getByTestId("evals-tab-add-evals")).toHaveTextContent(
      "Add Evals",
    );
  });
});
