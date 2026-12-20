import React from "react";
import { describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  userEvent,
  within,
} from "src/utils/test-utils";
import CustomRangeDialog from "./CustomRangeDialog";

// Custom opens a short range form (From, To, Apply), not the long Filters
// drawer. A date pasted as one string either reads as that date or says it
// could not be read; Apply is never a silent no-op.

const renderDialog = (filters = {}) => {
  const onApply = vi.fn();
  render(
    <CustomRangeDialog
      open
      filters={filters}
      onClose={vi.fn()}
      onApply={onApply}
    />,
  );
  return onApply;
};

const paste = (label, text) => {
  const input = screen.getByLabelText(label);
  input.focus();
  fireEvent.paste(input, {
    clipboardData: { getData: () => text },
  });
};

describe("Custom range form", () => {
  it("holds only From, To and Apply", () => {
    renderDialog();
    const dialog = screen.getByRole("dialog", { name: "Custom range" });
    expect(within(dialog).getByLabelText("From")).toBeInTheDocument();
    expect(within(dialog).getByLabelText("To")).toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "Apply" })).toBeVisible();
    expect(within(dialog).queryByText("Model")).toBeNull();
    expect(within(dialog).queryByText("Provider")).toBeNull();
    expect(within(dialog).getByRole("button", { name: "Close" })).toBeVisible();
  });

  it("reads a date pasted as one string and applies it", async () => {
    const user = userEvent.setup();
    const onApply = renderDialog();
    paste("From", "11/20/2026 10:00 AM");
    await user.click(screen.getByRole("button", { name: "Apply" }));
    expect(onApply).toHaveBeenCalledWith(
      expect.objectContaining({
        startedAfter: new Date(2026, 10, 20, 10, 0).toISOString(),
      }),
    );
  });

  it("says so when the pasted text is not a date, instead of doing nothing", async () => {
    const user = userEvent.setup();
    const onApply = renderDialog();
    paste("From", "sometime next week");
    await user.click(screen.getByRole("button", { name: "Apply" }));
    expect(onApply).not.toHaveBeenCalled();
    expect(screen.getByText("Enter a full date and time.")).toBeVisible();
  });

  it("asks for a time when Apply is pressed with none", async () => {
    const user = userEvent.setup();
    const onApply = renderDialog();
    await user.click(screen.getByRole("button", { name: "Apply" }));
    expect(onApply).not.toHaveBeenCalled();
    expect(screen.getByText("Choose a From or To time.")).toBeVisible();
  });
});
