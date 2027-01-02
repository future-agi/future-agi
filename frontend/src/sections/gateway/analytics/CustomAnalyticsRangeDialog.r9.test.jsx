import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import CustomAnalyticsRangeDialog from "./CustomAnalyticsRangeDialog";

const start = "2026-11-01T09:12:34.123Z";
const end = "2026-11-01T09:28:56.456Z";

const open = (props = {}) => {
  const onApply = vi.fn();
  const onClose = vi.fn();
  render(
    <CustomAnalyticsRangeDialog
      start={start}
      end={end}
      onApply={onApply}
      onClose={onClose}
      {...props}
    />,
  );
  return { onApply, onClose };
};

describe("Custom interval dialog uses the gateway picker", () => {
  it("has no browser datetime inputs and reads like the tables", () => {
    open();
    expect(document.querySelector('input[type="datetime-local"]')).toBeNull();
    const from = screen.getByLabelText("From");
    expect(from).toHaveAttribute("type", "text");
    expect(from.value).toMatch(/^Nov 0?1, 2026 \d{2}:\d{2} [AP]M$/);
    expect(
      screen.getByRole("button", { name: "Choose from" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Choose to" }),
    ).toBeInTheDocument();
    expect(screen.queryByText(/MM\/DD\/YYYY/)).toBeNull();
  });

  it("reserves no blank helper line under a valid field", () => {
    open();
    const helpers = document.querySelectorAll(".MuiFormHelperText-root");
    expect(helpers).toHaveLength(0);
  });

  it("applies a typed interval as instants", async () => {
    const user = userEvent.setup();
    const { onApply } = open();
    const from = screen.getByLabelText("From");
    await user.click(from);
    await user.keyboard("{Control>}a{/Control}");
    await user.keyboard("110220260912AM");
    const to = screen.getByLabelText("To");
    await user.click(to);
    await user.keyboard("{Control>}a{/Control}");
    await user.keyboard("110220260928AM");
    await user.click(screen.getByRole("button", { name: "Apply" }));
    expect(onApply).toHaveBeenCalledWith({
      start: new Date(2026, 10, 2, 9, 12).toISOString(),
      end: new Date(2026, 10, 2, 9, 28).toISOString(),
    });
  });

  it("titles the dialog with the theme's dialog title and a close X", async () => {
    const user = userEvent.setup();
    const { onClose, onApply } = open();
    const title = screen.getByText("Custom interval");
    // No local size or weight: the theme's dialog title styles it.
    expect(title.getAttribute("style") || "").not.toMatch(/font-size/);
    await user.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalledOnce();
    expect(onApply).not.toHaveBeenCalled();
  });
});
