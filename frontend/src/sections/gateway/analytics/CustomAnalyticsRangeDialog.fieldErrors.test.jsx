import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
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
const open = () =>
  render(
    <CustomAnalyticsRangeDialog
      start={start}
      end={end}
      onApply={vi.fn()}
      onClose={vi.fn()}
    />,
  );

describe("Custom interval field errors", async () => {
  it("shows an empty From error under From, not under To", async () => {
    open();
    await change("From", "");
    expect(screen.getByLabelText("From")).toBeInvalid();
    expect(screen.getByLabelText("To")).toBeValid();
    expect(screen.getByText("Choose a valid From time.")).toBeInTheDocument();
    expect(screen.queryByText("Choose a valid To time.")).toBeNull();
  });

  it("shows an empty To error under To only", async () => {
    open();
    await change("To", "");
    expect(screen.getByLabelText("To")).toBeInvalid();
    expect(screen.getByLabelText("From")).toBeValid();
  });

  it("gives the order error to To", async () => {
    open();
    await change("From", "2026-11-02T09:28");
    await change("To", "2026-11-02T09:12");
    expect(screen.getByLabelText("To")).toBeInvalid();
    expect(screen.getByLabelText("From")).toBeValid();
    expect(screen.getByText("To must be after From.")).toBeInTheDocument();
  });
});
