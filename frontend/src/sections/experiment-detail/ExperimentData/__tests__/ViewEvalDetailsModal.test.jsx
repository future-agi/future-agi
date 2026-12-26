import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import ViewEvalDetailsModal from "../ViewEvalDetailsModal";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/custom-audio/AudioErrorCard", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/ErrorLocalizeCard", () => ({
  default: () => null,
}));

describe("ViewEvalDetailsModal", () => {
  // The comparison's row window passes the stored cell: its text value and its
  // value_infos, whose output is the evaluator's (evaluations/engine/
  // formatting.py). A cell without an output is read as a score, as before.
  it.each([
    ["3", "choices", "3"],
    ["28.4", "numeric", "28.4"],
    ["{'score': 0.5, 'choice': '3'}", "choices", "3"],
    ["0.42", "score", "42%"],
    ["0.42", undefined, "42%"],
  ])("shows %s of the output %s as %s", (cellValue, output, shown) => {
    render(
      <ViewEvalDetailsModal
        open
        onClose={vi.fn()}
        clearEvalDetail={vi.fn()}
        handleOpenFeedbackForm={vi.fn()}
        evalDetail={{
          cellValue,
          status: "pass",
          headerName: "Right set-tone",
          valueInfos: { reason: "why", metadata: null, output },
        }}
      />,
    );
    expect(screen.getByText(shown)).toBeInTheDocument();
  });
});
