import React from "react";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { StatusChip } from "../components/StatusChip";
import { deploymentStatusLabel } from "../lib/format";

const STOPPED = {
  at: "2026-11-30T03:00:00.000Z",
  by: "acc_1",
  reason: "Pausing for the weekend",
};

describe("StatusChip for a stopped deployment", () => {
  it("reads Live for a live deployment that is not stopped", () => {
    render(<StatusChip status="live" stopped={null} />);
    const chip = screen.getByTestId("deployment-status");
    expect(chip).toHaveTextContent(/^Live$/);
    expect(chip).not.toHaveAttribute("data-stopped");
  });

  it("reads Live when no stopped prop is passed", () => {
    render(<StatusChip status="live" />);
    expect(screen.getByTestId("deployment-status")).toHaveTextContent(/^Live$/);
  });

  it("reads Stopped for a live deployment with a stopped record, keeping the raw status", () => {
    render(<StatusChip status="live" stopped={STOPPED} />);
    const chip = screen.getByTestId("deployment-status");
    expect(chip).toHaveTextContent(/^Stopped$/);
    expect(screen.getByText("Stopped")).toBeInTheDocument();
    expect(screen.queryByText("Unknown")).not.toBeInTheDocument();
    expect(screen.queryByText("Live")).not.toBeInTheDocument();
    expect(chip).toHaveAttribute("data-status", "live");
    expect(chip).toHaveAttribute("data-stopped", "true");
  });

  it("reads Stopped whatever the raw status says, even one the page does not know", () => {
    render(<StatusChip status="failed" stopped={STOPPED} />);
    expect(screen.getByTestId("deployment-status")).toHaveTextContent(
      /^Stopped$/,
    );
  });

  it("does not pulse the dot of a stopped deployment that was building", () => {
    render(<StatusChip status="building" stopped={STOPPED} />);
    const chip = screen.getByTestId("deployment-status");
    expect(chip).toHaveTextContent(/^Stopped$/);
    const dot = chip.firstElementChild;
    expect(getComputedStyle(dot).animationName).not.toBe("deployPulse");
  });
});

describe("deploymentStatusLabel", () => {
  it("says Stopped whenever the deployment carries a stopped record", () => {
    expect(deploymentStatusLabel({ status: "live", stopped: STOPPED })).toBe(
      "Stopped",
    );
  });

  it("falls back to the status word when it is not stopped", () => {
    expect(deploymentStatusLabel({ status: "live", stopped: null })).toBe(
      "Live",
    );
    expect(deploymentStatusLabel({ status: "failed" })).toBe("Failed");
  });
});
