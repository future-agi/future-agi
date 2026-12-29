// The experiments metric strip draws each chart in the shared panel
// (Section variant="panel"), not a hand-built card.
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import ExperimentChartPanel from "../ExperimentChartPanel";

describe("experiment chart panel", () => {
  it("puts the title in the panel header and the chart in its body", () => {
    render(
      <ExperimentChartPanel
        title="Error rate"
        note="rows that errored · ↓ better"
        onClose={() => {}}
        summary={<span>Latest 2%</span>}
      >
        <div data-testid="chart" />
      </ExperimentChartPanel>,
    );
    expect(
      screen.getByRole("heading", { level: 2, name: "Error rate" }),
    ).toBeInTheDocument();
    expect(
      screen.getByText("rows that errored · ↓ better"),
    ).toBeInTheDocument();
    expect(screen.getByText("Latest 2%")).toBeInTheDocument();
    expect(screen.getByTestId("chart")).toBeInTheDocument();
  });

  it("hides the chart from the close button", () => {
    const onClose = vi.fn();
    render(
      <ExperimentChartPanel title="Scores" onClose={onClose}>
        <div />
      </ExperimentChartPanel>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Hide Scores" }));
    expect(onClose).toHaveBeenCalledOnce();
  });

  it("keeps a control passed as the note usable in the header", () => {
    const onPick = vi.fn();
    render(
      <ExperimentChartPanel
        title="Latency"
        note={
          <button type="button" onClick={onPick}>
            p99
          </button>
        }
        onClose={() => {}}
      >
        <div />
      </ExperimentChartPanel>,
    );
    fireEvent.click(screen.getByRole("button", { name: "p99" }));
    expect(onPick).toHaveBeenCalledOnce();
  });
});
