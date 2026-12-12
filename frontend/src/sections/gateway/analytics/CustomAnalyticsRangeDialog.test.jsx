import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, userEvent } from "src/utils/test-utils";
import CustomAnalyticsRangeDialog from "./CustomAnalyticsRangeDialog";

const start = "2026-11-01T09:12:34.123Z";
const end = "2026-11-01T09:28:56.456Z";
// Types a "2026-11-02T09:12" wall time into the gateway picker ("" clears it).
const change = async (label, value) => {
  const user = userEvent.setup();
  await user.click(screen.getByLabelText(label));
  await user.keyboard("{Control>}a{/Control}{Backspace}");
  if (!value) return;
  const [, y, mo, d, h, mi] = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(
    value,
  );
  const hour = Number(h) % 12 || 12;
  const meridiem = Number(h) < 12 ? "AM" : "PM";
  await user.keyboard(
    `${mo}${d}${y}${String(hour).padStart(2, "0")}${mi}${meridiem}`,
  );
};

describe("Custom analytics interval", async () => {
  it("preserves exact original instants when unchanged", async () => {
    const onApply = vi.fn();
    render(
      <CustomAnalyticsRangeDialog
        start={start}
        end={end}
        onApply={onApply}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByText(/Times are in/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    expect(onApply).toHaveBeenCalledWith({ start, end });
  });

  it("converts edited local inputs into offset-bearing instants", async () => {
    const onApply = vi.fn();
    render(
      <CustomAnalyticsRangeDialog
        start={start}
        end={end}
        onApply={onApply}
        onClose={vi.fn()}
      />,
    );
    await change("From", "2026-11-02T09:12");
    await change("To", "2026-11-02T09:28");
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    expect(onApply).toHaveBeenCalledWith({
      start: new Date("2026-11-02T09:12").toISOString(),
      end: new Date("2026-11-02T09:28").toISOString(),
    });
  });

  it.each([
    ["", "2026-11-02T09:28"],
    ["2026-11-02T09:28", "2026-11-02T09:12"],
    ["2026-11-02T09:12", "2026-11-02T09:12"],
    ["2020-01-01T00:00", "2026-11-02T09:12"],
  ])("rejects invalid or overlarge interval %s to %s", async (from, to) => {
    const onApply = vi.fn();
    render(
      <CustomAnalyticsRangeDialog
        start={start}
        end={end}
        onApply={onApply}
        onClose={vi.fn()}
      />,
    );
    await change("From", from);
    await change("To", to);
    expect(screen.getByRole("button", { name: "Apply" })).toBeDisabled();
    expect(onApply).not.toHaveBeenCalled();
  });

  it("cancels without applying a draft", async () => {
    const onApply = vi.fn();
    const onClose = vi.fn();
    render(
      <CustomAnalyticsRangeDialog
        start={start}
        end={end}
        onApply={onApply}
        onClose={onClose}
      />,
    );
    await change("From", "2026-11-02T09:12");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onClose).toHaveBeenCalledOnce();
    expect(onApply).not.toHaveBeenCalled();
  });
});
