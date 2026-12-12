import React, { useState } from "react";
import PropTypes from "prop-types";
import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import GatewayDateTimeField from "./GatewayDateTimeField";
import { dateToWallTime, wallTimeToDate } from "./gatewayDateTime";

function Harness({ initial = "", onChange, ...rest }) {
  const [value, setValue] = useState(initial);
  return (
    <GatewayDateTimeField
      label="Start date"
      value={value}
      onChange={(next, meta) => {
        setValue(next);
        onChange(next, meta);
      }}
      {...rest}
    />
  );
}

Harness.propTypes = {
  initial: PropTypes.string,
  onChange: PropTypes.func,
};

describe("GatewayDateTimeField", () => {
  it("is a styled picker with its label above, not the browser datetime input", () => {
    render(<Harness initial="2026-10-20T10:30" onChange={vi.fn()} />);
    const input = screen.getByLabelText("Start date");
    expect(input).toHaveAttribute("type", "text");
    expect(document.querySelector('input[type="datetime-local"]')).toBeNull();
    // Reads like the event times in the tables.
    expect(input).toHaveValue("Oct 20, 2026 10:30 AM");
    expect(
      screen.getByRole("button", { name: "Choose start date" }),
    ).toBeInTheDocument();
    const label = screen.getByText("Start date");
    expect(label.tagName).toBe("LABEL");
    expect(
      label.compareDocumentPosition(input) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("reports a typed date and time as a local wall time", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<Harness onChange={onChange} />);
    await user.click(screen.getByLabelText("Start date"));
    await user.keyboard("112520260350PM");
    expect(onChange).toHaveBeenLastCalledWith("2026-11-25T15:50", {
      invalid: false,
    });
    expect(screen.getByLabelText("Start date")).toHaveValue(
      "Nov 25, 2026 03:50 PM",
    );
  });

  it("flags half-typed text as invalid without wiping it", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<Harness onChange={onChange} />);
    await user.click(screen.getByLabelText("Start date"));
    await user.keyboard("1125");
    expect(onChange).toHaveBeenLastCalledWith("", { invalid: true });
    expect(screen.getByLabelText("Start date").value).toMatch(/^Nov 25/);
  });

  it("shows its error under the field", () => {
    render(
      <Harness
        initial="2026-10-20T10:30"
        onChange={vi.fn()}
        error
        helperText="End time must be on or after start time."
      />,
    );
    const input = screen.getByLabelText("Start date");
    const message = screen.getByText(
      "End time must be on or after start time.",
    );
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(input).toHaveAttribute("aria-describedby", message.id);
  });

  it("converts wall times both ways", () => {
    expect(dateToWallTime(new Date(2026, 9, 20, 10, 30))).toBe(
      "2026-10-20T10:30",
    );
    expect(wallTimeToDate("2026-10-20T10:30")).toEqual(
      new Date(2026, 9, 20, 10, 30),
    );
    expect(wallTimeToDate("")).toBeNull();
    expect(dateToWallTime(new Date("nope"))).toBe("");
  });
});
