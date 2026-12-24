import React, { useState } from "react";
import PropTypes from "prop-types";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import CallDirectionField from "../CallDirectionField";

function Harness({ initialInbound = true, outboundLocked = false, onSpy }) {
  const [inbound, setInbound] = useState(initialInbound);
  return (
    <CallDirectionField
      inbound={inbound}
      outboundLocked={outboundLocked}
      onChange={(next) => {
        setInbound(next);
        onSpy?.(next);
      }}
    />
  );
}

Harness.propTypes = {
  initialInbound: PropTypes.bool,
  outboundLocked: PropTypes.bool,
  onSpy: PropTypes.func,
};

describe("CallDirectionField", () => {
  it("shows Inbound active when inbound is true and switches cleanly to Outbound", () => {
    const onSpy = vi.fn();
    render(<Harness initialInbound onSpy={onSpy} />);

    const inboundBtn = screen.getByRole("button", { name: "Inbound" });
    const outboundBtn = screen.getByRole("button", { name: "Outbound" });

    expect(inboundBtn).toHaveAttribute("aria-pressed", "true");
    expect(outboundBtn).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByText("Inbound Calls")).toBeInTheDocument();

    fireEvent.click(outboundBtn);

    expect(onSpy).toHaveBeenCalledWith(false);
    expect(inboundBtn).toHaveAttribute("aria-pressed", "false");
    expect(outboundBtn).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByText("Outbound Calls")).toBeInTheDocument();
  });

  it("keeps Outbound selected when clicking Outbound again", () => {
    const onSpy = vi.fn();
    render(<Harness initialInbound={false} onSpy={onSpy} />);

    const outboundBtn = screen.getByRole("button", { name: "Outbound" });
    expect(outboundBtn).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByText("Outbound Calls")).toBeInTheDocument();

    fireEvent.click(outboundBtn);
    expect(onSpy).not.toHaveBeenCalled();
    expect(outboundBtn).toHaveAttribute("aria-pressed", "true");
  });

  it("disables Outbound when outboundLocked is true", () => {
    render(<Harness initialInbound outboundLocked />);

    expect(screen.getByRole("button", { name: "Inbound" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Outbound" })).toBeDisabled();
  });
});
