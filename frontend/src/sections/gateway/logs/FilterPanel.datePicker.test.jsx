import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import FilterPanel from "./FilterPanel";

vi.mock("../hooks/useAvailableModels", () => ({
  useAvailableModels: () => [],
}));

vi.mock("./hooks/useMetadataValues", () => ({
  default: () => ({ data: {} }),
}));

const renderPanel = (props = {}) => {
  const onApply = vi.fn();
  render(
    <FilterPanel
      open
      onClose={vi.fn()}
      filters={{}}
      onApply={onApply}
      {...props}
    />,
  );
  return onApply;
};

describe("Logs filters: date range uses the gateway date and time picker", () => {
  it("has no browser datetime inputs", () => {
    renderPanel({
      filters: { startedAfter: new Date(2026, 10, 24, 15, 50).toISOString() },
    });
    expect(document.querySelector('input[type="datetime-local"]')).toBeNull();
    const start = screen.getByLabelText("Start date");
    expect(start).toHaveAttribute("type", "text");
    // Same reading as the table's event times, in local time.
    expect(start).toHaveValue("Nov 24, 2026 03:50 PM");
    expect(
      screen.getByRole("button", { name: "Choose start date" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Choose end date" }),
    ).toBeInTheDocument();
  });

  it("applies a typed range as instants", async () => {
    const user = userEvent.setup();
    const onApply = renderPanel();
    await user.click(screen.getByLabelText("Start date"));
    await user.keyboard("112420260300PM");
    await user.click(screen.getByLabelText("End date"));
    await user.keyboard("112420260400PM");
    await user.click(screen.getByRole("button", { name: "Apply" }));
    expect(onApply).toHaveBeenCalledWith({
      startedAfter: new Date(2026, 10, 24, 15).toISOString(),
      startedBefore: new Date(2026, 10, 24, 16).toISOString(),
    });
  });

  it("will not apply a half-typed date and says so under the field", async () => {
    const user = userEvent.setup();
    const onApply = renderPanel();
    await user.click(screen.getByLabelText("Start date"));
    await user.keyboard("1124");
    const apply = screen.getByRole("button", { name: "Apply" });
    expect(apply).toBeDisabled();
    expect(screen.getByText("Enter a full date and time.")).toBeInTheDocument();
    await user.keyboard("20260300PM");
    expect(apply).toBeEnabled();
    expect(screen.queryByText("Enter a full date and time.")).toBeNull();
    await user.click(apply);
    expect(onApply).toHaveBeenCalledWith({
      startedAfter: new Date(2026, 10, 24, 15).toISOString(),
    });
  });
});

describe("Logs filters: Clear all", () => {
  it("empties half-typed date text too", async () => {
    const user = userEvent.setup();
    renderPanel();
    await user.click(screen.getByLabelText("Start date"));
    await user.keyboard("1124");
    await user.click(screen.getByRole("button", { name: "Clear all" }));
    expect(screen.getByLabelText("Start date").value).not.toMatch(/Nov/);
    expect(screen.queryByText("Enter a full date and time.")).toBeNull();
    expect(screen.getByRole("button", { name: "Apply" })).toBeEnabled();
  });
});
