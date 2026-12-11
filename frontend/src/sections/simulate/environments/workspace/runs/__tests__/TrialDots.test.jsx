import { describe, it, expect } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";

import TrialDots from "../TrialDots";

describe("TrialDots", () => {
  it("renders nothing when trials is empty or undefined", () => {
    const { container, rerender } = render(<TrialDots trials={[]} />);
    expect(container).toBeEmptyDOMElement();

    rerender(<TrialDots trials={undefined} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("renders one dot for a single trial with aria label and tooltip", async () => {
    render(
      <TrialDots
        trials={[{ trialIndex: 1, callId: "c1", outcome: "passed" }]}
        currentId="c1"
      />,
    );

    const dots = screen.getByRole("img", { name: "1 of 1 trials passed" });
    expect(dots).toBeInTheDocument();
    expect(dots.children).toHaveLength(1);

    fireEvent.mouseOver(dots);
    expect(
      await screen.findByText("Trial 1 (this call) · Passed"),
    ).toBeInTheDocument();
  });

  it("renders three dots for three trials and lists each in the tooltip", async () => {
    render(
      <TrialDots
        trials={[
          { trialIndex: 1, callId: "c1", outcome: "passed" },
          { trialIndex: 2, callId: "c2", outcome: "failed" },
          { trialIndex: 3, callId: "c3", outcome: "passed" },
        ]}
      />,
    );

    const dots = screen.getByRole("img", { name: "2 of 3 trials passed" });
    expect(dots).toBeInTheDocument();
    expect(dots.children).toHaveLength(3);

    fireEvent.mouseOver(dots);
    expect(await screen.findByText("Trial 1 · Passed")).toBeInTheDocument();
    expect(screen.getByText("Trial 2 · Failed")).toBeInTheDocument();
    expect(screen.getByText("Trial 3 · Passed")).toBeInTheDocument();
  });
});
