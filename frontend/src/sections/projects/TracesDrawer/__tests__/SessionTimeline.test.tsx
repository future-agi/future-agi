import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";

import SessionTimeline from "../SessionTimeline";
import { buildTimeline } from "../sessionModel";
import type { SessionTraceRow } from "../sessionModel";

const T0 = "0a1b2c3d4e5f60718293a4b5c6d7e8f9";
const T1 = "1a1b2c3d4e5f60718293a4b5c6d7e8f9";
const T2 = "2a1b2c3d4e5f60718293a4b5c6d7e8f9";

const row = (
  traceId: string,
  startTime: string | null,
  latencyMs = 500,
): SessionTraceRow => ({
  trace_id: traceId,
  input: "",
  output: "",
  system_metrics: { start_time: startTime, total_latency_ms: latencyMs },
});

const renderTimeline = (
  rows: SessionTraceRow[],
  selectedTraceId: string | null = null,
) => {
  const onSelectTrace = vi.fn();
  render(
    <SessionTimeline
      timeline={buildTimeline(rows)}
      selectedTraceId={selectedTraceId}
      onSelectTrace={onSelectTrace}
    />,
  );
  return onSelectTrace;
};

describe("SessionTimeline", () => {
  it("draws one bar per timed trace, in lanes, and selects a trace on click", () => {
    const onSelectTrace = renderTimeline(
      [
        row(T0, "2026-12-01T10:00:00Z", 4000),
        row(T1, "2026-12-01T10:00:01Z", 1000),
        row(T2, "2026-12-01T10:00:05Z", 500),
      ],
      T2,
    );
    // The rail is a group named by the "Timeline" heading.
    expect(screen.getByRole("group", { name: "Timeline" })).toBeInTheDocument();
    const bars = screen.getAllByTestId("session-timeline-bar");
    expect(
      bars.map((el) => [
        el.getAttribute("data-trace-id"),
        el.getAttribute("data-trace-index"),
        el.getAttribute("data-lane"),
        el.getAttribute("aria-pressed"),
      ]),
    ).toEqual([
      [T0, "0", "0", "false"],
      [T1, "1", "1", "false"],
      [T2, "2", "0", "true"],
    ]);

    fireEvent.click(bars[1]);
    expect(onSelectTrace).toHaveBeenCalledTimes(1);
    expect(onSelectTrace).toHaveBeenCalledWith(T1);
  });

  it("labels bars by position, time and latency, never by trace id", () => {
    renderTimeline([
      row(T0, "2026-12-01T10:00:00Z", 500),
      row(T1, "2026-12-01T10:00:02Z", 1500),
    ]);
    const labels = screen
      .getAllByTestId("session-timeline-bar")
      .map((el) => el.getAttribute("aria-label") ?? "");
    expect(labels[0]).toMatch(/^Trace 1, \d{2}:\d{2}:\d{2}, 500ms$/);
    expect(labels[1]).toMatch(/^Trace 2, \d{2}:\d{2}:\d{2}, 1\.50s$/);
    for (const label of labels) {
      expect(label).not.toContain(T0);
      expect(label).not.toContain(T1);
    }
    expect(screen.getByTestId("session-timeline")).not.toHaveTextContent(T0);
  });

  it("shows the same label in the bar's tooltip, without the trace id", async () => {
    renderTimeline([
      row(T0, "2026-12-01T10:00:00Z", 500),
      row(T1, "2026-12-01T10:00:02Z", 1500),
    ]);
    const [first] = screen.getAllByTestId("session-timeline-bar");
    expect(screen.queryByRole("tooltip")).toBeNull();

    fireEvent.mouseOver(first);

    // The tooltip is portalled out of the timeline, so assert on it directly.
    const tooltip = await screen.findByRole("tooltip");
    const text = tooltip.textContent?.trim() ?? "";
    expect(text).toMatch(/^Trace 1, \d{2}:\d{2}:\d{2}, 500ms$/);
    expect(text).toBe(first.getAttribute("aria-label"));
    expect(text).not.toContain(T0);
    expect(text).not.toContain(T1);
  });

  it("counts traces without a start time instead of drawing them", () => {
    renderTimeline([row(T0, "2026-12-01T10:00:00Z"), row(T1, null)]);
    expect(screen.getAllByTestId("session-timeline-bar")).toHaveLength(1);
    expect(screen.getByTestId("session-timeline-omitted").textContent).toBe(
      "1 trace has no start time and isn't on the timeline",
    );
  });

  it("shows the heading and the omitted line, with no rail, when no trace has a start time", () => {
    renderTimeline([row(T0, null), row(T1, null)]);
    const timeline = screen.getByTestId("session-timeline");
    expect(timeline).toHaveTextContent("Timeline");
    expect(screen.getByTestId("session-timeline-omitted").textContent).toBe(
      "2 traces have no start time and aren't on the timeline",
    );
    expect(screen.queryAllByTestId("session-timeline-bar")).toHaveLength(0);
    expect(screen.queryByRole("group", { name: "Timeline" })).toBeNull();
  });

  it("renders nothing for a session without traces", () => {
    renderTimeline([]);
    expect(screen.queryByTestId("session-timeline")).toBeNull();
    expect(screen.queryByTestId("session-timeline-bar")).toBeNull();
  });
});
