import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import BuildStrip from "../BuildStrip";
import { stepOfStage } from "../../buildSteps";

describe("BuildStrip", () => {
  it("says the build is stopping at the step it reached", () => {
    render(
      <BuildStrip
        name="support"
        step={stepOfStage("generating_scenarios", { readsAgent: false })}
        stopping
        startedAt="2026-11-25T10:00:00Z"
      />,
    );
    expect(
      screen.getByText(
        /Stopping the build of support · Writing and checking scenarios · Generating scenarios/,
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Stopping takes a moment")).toBeInTheDocument();
    expect(
      screen.getByText("Stopping at Generating scenarios"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/so far/)).toBeNull();
  });

  it("shows Waiting for capacity with queue position and hides build steps", () => {
    render(
      <BuildStrip
        name="support"
        step={stepOfStage("waiting_for_capacity", { readsAgent: false })}
        startedAt={null}
        capacityQueue={{
          state: "waiting_for_capacity",
          position: 3,
          reason: "platform_capacity",
        }}
      />,
    );
    expect(
      screen.getByText(/Waiting for capacity · 3rd in line/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Step 1 of/)).toBeNull();
    expect(screen.queryByText(/so far/)).toBeNull();
  });

  it("shows plain-English long-wait copy when capacity wait_exceeded is true", () => {
    render(
      <BuildStrip
        name="support"
        step={stepOfStage("waiting_for_capacity", { readsAgent: false })}
        startedAt={null}
        capacityQueue={{
          state: "waiting_for_capacity",
          position: 4,
          reason: "platform_capacity",
          max_wait_seconds: 900,
          wait_exceeded: true,
        }}
        onOpenLogs={() => {}}
      />,
    );
    expect(
      screen.getByText(/Waiting for capacity · 4th in line/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Waiting longer than expected/i),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Logs" })).toBeInTheDocument();
  });
});
