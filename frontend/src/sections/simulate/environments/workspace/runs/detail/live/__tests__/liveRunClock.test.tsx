import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { LiveRunSummaryApi } from "src/generated/api-contracts/api.schemas";
import { act, render, renderHook, screen } from "src/utils/test-utils";
import {
  useLiveRunClock,
  useLiveRunTime,
  type LiveRunClock,
} from "../liveRunClock";

const START = "2026-01-01T10:00:00.000Z";
const RUN = { status: "running", started_at: START } as LiveRunSummaryApi;

const Elapsed = ({ clock }: { clock: LiveRunClock }) => (
  <output>{useLiveRunTime(clock, "elapsedSeconds")}</output>
);

describe("the live run's clock", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date(START));
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("counts on while something shows a time", () => {
    const { result } = renderHook(() =>
      useLiveRunClock({ run: RUN, serverNow: START, isTerminal: false }),
    );
    render(<Elapsed clock={result.current} />);
    act(() => void vi.advanceTimersByTime(3000));
    expect(screen.getByRole("status")).toHaveTextContent(/^3$/);
  });

  it("shows the time now, not the last tick's, when it is shown again", () => {
    const { result } = renderHook(() =>
      useLiveRunClock({ run: RUN, serverNow: START, isTerminal: false }),
    );
    const { unmount } = render(<Elapsed clock={result.current} />);
    act(() => void vi.advanceTimersByTime(2000));
    unmount();
    act(() => void vi.advanceTimersByTime(40000));

    render(<Elapsed clock={result.current} />);

    expect(screen.getByRole("status")).toHaveTextContent(/^42$/);
  });
});
