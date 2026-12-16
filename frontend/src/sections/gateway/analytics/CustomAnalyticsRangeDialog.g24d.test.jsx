import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import CustomAnalyticsRangeDialog from "./CustomAnalyticsRangeDialog";

describe("Custom interval dialog (g24d)", () => {
  it("has a primary Apply button and a date format hint", () => {
    render(
      <CustomAnalyticsRangeDialog
        start="2026-11-01T09:12:34.123Z"
        end="2026-11-01T09:28:56.456Z"
        onApply={vi.fn()}
        onClose={vi.fn()}
      />,
    );
    const apply = screen.getByRole("button", { name: "Apply" });
    expect(apply.className).toMatch(/MuiButton-containedPrimary/);
    expect(screen.queryByRole("button", { name: "Apply interval" })).toBeNull();
    expect(screen.getByText(/Date format:/)).toBeInTheDocument();
  });
});
