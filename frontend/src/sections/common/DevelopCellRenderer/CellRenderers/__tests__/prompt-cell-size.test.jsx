/* eslint-disable react/prop-types */
// A prompt column's output reads at the grid's 12px like every other text
// cell; CellMarkdown's own 14px default made it look larger than its row.
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import TextArrayJsonCellRenderer from "../TextArrayJsonCellRenderer";

vi.mock("src/sections/common/CellMarkdown", () => ({
  default: ({ text, fontSize }) => (
    <div data-testid="md" data-size={fontSize}>
      {text}
    </div>
  ),
}));

const props = { formattedValueReason: () => "", valueReason: [] };

describe("prompt output cell", () => {
  it.each(["run_prompt", "evaluation_reason"])(
    "%s text renders at 12px",
    (originType) => {
      render(
        <TextArrayJsonCellRenderer
          value="Right now, I only see the"
          originType={originType}
          {...props}
        />,
      );
      expect(screen.getByTestId("md")).toHaveAttribute("data-size", "12");
    },
  );
});
