import { afterEach, describe, expect, it, vi } from "vitest";
import { act, render, screen } from "src/utils/test-utils";
import { stepOfStage } from "../../buildSteps";

const phaseTableRenders = vi.fn();
vi.mock("../../BuildPhaseTable", async (importOriginal) => {
  const { default: BuildPhaseTable } = await importOriginal();
  return {
    default: (props) => {
      phaseTableRenders();
      return <BuildPhaseTable {...props} />;
    },
  };
});

const { default: BuildStrip } = await import("../BuildStrip");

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

  describe("while the clock ticks", () => {
    afterEach(() => vi.useRealTimers());

    const renderRunning = (props) => {
      vi.useFakeTimers();
      vi.setSystemTime(new Date("2026-11-25T10:01:05Z"));
      phaseTableRenders.mockClear();
      return render(
        <BuildStrip
          name="support"
          step={stepOfStage("generating_scenarios", { readsAgent: false })}
          startedAt="2026-11-25T10:00:00Z"
          {...props}
        />,
      );
    };

    it("counts the time up without rendering the steps again", () => {
      renderRunning();
      expect(screen.getByText(/1m 5s so far/)).toBeInTheDocument();
      const rendersBefore = phaseTableRenders.mock.calls.length;

      act(() => vi.advanceTimersByTime(3000));

      expect(screen.getByText(/1m 8s so far/)).toBeInTheDocument();
      expect(phaseTableRenders).toHaveBeenCalledTimes(rendersBefore);
    });

    it("shows the real time after the browser held its timers back", () => {
      renderRunning({ attempt: 2 });
      // A tab in the background: the clock moves on, no timer fires.
      vi.setSystemTime(new Date("2026-11-25T10:20:00Z"));
      act(() => vi.advanceTimersByTime(1000));
      expect(
        screen.getByText(/Attempt 2 · 20m 1s on this attempt/),
      ).toBeInTheDocument();
    });

    it("runs no timer once the build is stopping", () => {
      const { rerender } = renderRunning();
      expect(vi.getTimerCount()).toBe(1);
      rerender(
        <BuildStrip
          name="support"
          step={stepOfStage("generating_scenarios", { readsAgent: false })}
          startedAt="2026-11-25T10:00:00Z"
          stopping
        />,
      );
      expect(vi.getTimerCount()).toBe(0);
    });
  });
});
