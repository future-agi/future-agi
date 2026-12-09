import React from "react";
import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { renderMcp } from "../testing/renderMcp";
import ToolInventoryNotice from "./ToolInventoryNotice";

// A2: "Try again", never "retry", in labels and in the words around them.
describe("Tool inventory notice words (A2)", () => {
  it("asks to try again, not retry, when the inventory is unavailable", () => {
    renderMcp(<ToolInventoryNotice known={false} error onRetry={vi.fn()} />);
    expect(screen.getByRole("alert")).not.toHaveTextContent(/retry/i);
    expect(screen.getByRole("alert")).toHaveTextContent(/try again/i);
  });
});
