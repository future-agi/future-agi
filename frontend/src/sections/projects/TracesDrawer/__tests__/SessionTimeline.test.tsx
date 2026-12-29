import { describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";

import SessionTimeline from "../SessionTimeline";
import type { SessionTimelineProps } from "../SessionTimeline";
import type { TurnOver } from "../screenTypes";
import { exchangeOf } from "../sessionModel";

const TRACES = ["0a1b2c3d", "1a1b2c3d", "2a1b2c3d", "3a1b2c3d", "4a1b2c3d"];

/** `[start in ms, how long]` for each trace; null: none was recorded. */
const turnsAt = (
  times: [number | null, number | null][],
  from = "2026-12-01T10:00:00Z",
) =>
  times.map(([start, latency], k) =>
    exchangeOf(
      {
        trace_id: TRACES[k],
        input: `Question ${k + 1}`,
        output: "",
        system_metrics: {
          start_time:
            start === null
              ? null
              : new Date(Date.parse(from) + start).toISOString(),
          total_latency_ms: latency,
        },
      },
      k,
    ),
  );

const draw = (
  times: [number | null, number | null][],
  props: Partial<SessionTimelineProps> = {},
  from?: string,
) => {
  const onGo = vi.fn();
  const turns = turnsAt(times, from);
  render(
    <SessionTimeline
      turns={turns}
      total={turns.length}
      facts={null}
      reading={0}
      onGo={onGo}
      {...props}
    />,
  );
  return onGo;
};
const bars = () => screen.queryAllByTestId("session-timeline-bar");
const attrs = (name: string) => bars().map((el) => el.getAttribute(name));
const ends = () =>
  [...screen.getByTestId("session-timeline").querySelectorAll("time")].map(
    (el) => el.textContent,
  );

describe("SessionTimeline", () => {
  it("draws each trace at its time, those that ran together under each other", () => {
    const onGo = draw(
      [
        [0, 4000],
        [1000, 1000],
        [5000, 500],
      ],
      { reading: 2 },
    );
    expect(screen.getByRole("group", { name: "Timeline" })).toBeInTheDocument();
    expect(attrs("data-trace-id")).toEqual(TRACES.slice(0, 3));
    expect(attrs("data-trace-index")).toEqual(["0", "1", "2"]);
    expect(attrs("data-lane")).toEqual(["0", "1", "0"]);
    expect(attrs("aria-pressed")).toEqual(["false", "false", "true"]);
    fireEvent.click(bars()[1]);
    expect(onGo).toHaveBeenCalledTimes(1);
    expect(onGo).toHaveBeenCalledWith(1);
  });

  it("has three lanes at most, and none more for two quick turns after another", () => {
    draw([
      [0, 9000],
      [100, 9000],
      [200, 9000],
      [300, 9000],
      [9400, 1],
    ]);
    expect(attrs("data-lane")).toEqual(["0", "1", "2", "2", "0"]);
  });

  it("names a bar by its turn, time and length, never by the ID of its trace", async () => {
    draw([
      [0, 500],
      [2000, 1500],
      [4000, null],
    ]);
    const labels = attrs("aria-label");
    expect(labels[0]).toMatch(/^Turn 1, [\d:]{7,8}(\s[AP]M)?, 500 ms$/);
    expect(labels[1]).toMatch(/^Turn 2, [\d:]{7,8}(\s[AP]M)?, 1.5 s$/);
    // How long the last one took is not known, which is not 0.
    expect(labels[2]).toMatch(/^Turn 3, [\d:]{7,8}(\s[AP]M)?$/);
    expect(screen.queryByRole("tooltip")).toBeNull();
    fireEvent.mouseOver(bars()[0]);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      String(labels[0]),
    );
    TRACES.forEach((id) =>
      expect(screen.getByTestId("session-timeline")).not.toHaveTextContent(id),
    );
  });

  it("is as long as the whole session while only its beginning is loaded", () => {
    draw(
      [
        [0, 1000],
        [2000, 1000],
      ],
      {
        total: 24,
        facts: {
          startedAt: "2026-12-01T10:00:00Z",
          durationMs: 100_000,
          traces: 24,
          cost: null,
          tokens: null,
          userId: null,
          observed: false,
        },
      },
    );
    expect(
      bars().map((el) => [
        el.style.getPropertyValue("--l"),
        el.style.getPropertyValue("--w"),
      ]),
    ).toEqual([
      ["0.00%", "1.00%"],
      ["2.00%", "1.00%"],
    ]);
  });

  it("ends in times up to a day, also over midnight, and in days after that", () => {
    draw(
      [
        [0, 1000],
        [120_000, 1000],
      ],
      {},
      // One's own time zone, as the ends are said in it.
      "2026-12-01T23:59:00",
    );
    // And in the browser's own language, as the lists around it.
    expect(ends()).toEqual(
      ["2026-12-01T23:59:00", "2026-12-02T00:01:00"].map((at) =>
        new Date(at).toLocaleTimeString(undefined, {
          hour: "numeric",
          minute: "2-digit",
        }),
      ),
    );
  });

  it("ends in days for a session of several", () => {
    draw([
      [0, 1000],
      [2 * 86_400_000, 1000],
    ]);
    expect(ends()).toEqual(
      ["2026-12-01T12:00:00", "2026-12-03T12:00:00"].map((at) =>
        new Date(at).toLocaleDateString(undefined, {
          day: "numeric",
          month: "short",
        }),
      ),
    );
  });

  it("shows where the search found something", () => {
    draw(
      [
        [0, 500],
        [2000, 500],
      ],
      { found: new Map([[1, 2]]) },
    );
    expect(attrs("aria-label")[1]).toMatch(/, 2 matches$/);
    expect(bars()[1]).toHaveClass("has");
    expect(bars()[0]).not.toHaveClass("has");
  });

  it("shows the turn that broke, in red only where the list of turns has it red", () => {
    const times: [number, number][] = [
      [0, 500],
      [2000, 500],
    ];
    const withTag = (tag: { text: string; red: boolean }) => ({
      over: {
        turns: new Map([[1, { tag } as unknown as TurnOver]]),
      },
    });
    draw(times, withTag({ text: "broke", red: true }));
    expect(attrs("aria-label")[1]).toMatch(/^Turn 2, broke, /);
    expect(bars()[1]).toHaveClass("red");
    expect(bars()[0]).not.toHaveClass("red");
    cleanup();
    draw(times, withTag({ text: "AI: broke", red: false }));
    expect(attrs("aria-label")[1]).toMatch(/^Turn 2, AI: broke, /);
    expect(bars()[1]).not.toHaveClass("red");
  });

  it("leaves out a trace without a start time, and says so to a screen reader", () => {
    draw([
      [0, 500],
      [null, 500],
      [2000, 500],
    ]);
    expect(attrs("data-trace-index")).toEqual(["0", "2"]);
    expect(screen.getByTestId("session-timeline-omitted")).toHaveTextContent(
      "1 turn without a start time",
    );
  });

  it.each([
    ["no turn", []],
    ["one turn", [[0, 500]]],
    [
      "no start time",
      [
        [null, 500],
        [null, 500],
      ],
    ],
  ] as [string, [number | null, number | null][]][])(
    "is not there with %s",
    (_name, times) => {
      draw(times);
      expect(screen.queryByTestId("session-timeline")).toBeNull();
    },
  );
});
