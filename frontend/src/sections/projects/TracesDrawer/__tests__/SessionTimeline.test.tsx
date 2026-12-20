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
  latencyMs: number | null = 500,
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

  it("says the latency is unknown, not 0ms, when the trace reports none", async () => {
    // The model gives a bar a null latency when its row reports none.
    const timeline = buildTimeline([row(T0, "2026-12-01T10:00:00Z", null)]);
    expect(timeline.bars[0].latencyMs).toBeNull();
    render(
      <SessionTimeline
        timeline={timeline}
        selectedTraceId={null}
        onSelectTrace={vi.fn()}
      />,
    );
    const bar = screen.getByTestId("session-timeline-bar");
    const label = bar.getAttribute("aria-label") ?? "";
    expect(label).toMatch(/^Trace 1, \d{2}:\d{2}:\d{2}, unknown$/);
    expect(label).not.toContain("0ms");

    fireEvent.mouseOver(bar);
    const tooltip = await screen.findByRole("tooltip");
    const text = tooltip.textContent?.trim() ?? "";
    expect(text).toBe(label);
    expect(text).not.toContain("0ms");
  });

  it("keeps a focused bar's ring clear of the scroll box and the next lane", () => {
    renderTimeline([
      row(T0, "2026-12-01T10:00:00Z", 4000),
      row(T1, "2026-12-01T10:00:01Z", 1000),
    ]);
    const [first, second] = screen.getAllByTestId("session-timeline-bar");
    // The test theme's spacing unit is 0.25rem: lanes are 2 units apart and
    // the rail is padded by half a unit, room for the 4px ring in the app's
    // 8px unit.
    expect(second.getAttribute("data-lane")).toBe("1");
    expect(second).toHaveStyle({ top: "0.5rem" });
    expect(
      screen.getByRole("group", { name: "Timeline" }).parentElement,
    ).toHaveStyle({ padding: "0.125rem" });

    // jsdom can't match :focus-visible, so read the rule emotion wrote for the
    // bar's own class: the DS ring sits 2px off the bar.
    const rules = Array.from(document.styleSheets).flatMap((sheet) =>
      Array.from(sheet.cssRules, (rule) => rule.cssText),
    );
    const ring = rules.find((rule) =>
      Array.from(first.classList).some(
        (name) =>
          name.startsWith("css-") &&
          rule.includes(`.${name}.Mui-focusVisible`),
      ),
    );
    expect(ring).toMatch(/outline: 2px solid/);
    expect(ring).toMatch(/outline-offset: 2px/);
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
