import { memo, useMemo } from "react";
import type { ComponentType, CSSProperties, ReactElement } from "react";
import CustomTooltipJs from "src/components/tooltip";
import { Press as PressJs } from "./reader/ReaderParts";
import type { Exchange, ReadingOver, SessionFacts } from "./screenTypes";
import { clock, count, dateOf, dayOf, lasted } from "./screenWords";
import { buildTimeline } from "./sessionModel";

export interface SessionTimelineProps {
  turns: Exchange[];
  /** How many turns the session has, more than are loaded perhaps. */
  total: number | null;
  /** When it began and how long it took: the line is as long as all of it. */
  facts: SessionFacts | null;
  /** The turn one reads, by its place. */
  reading: number | null;
  /** While a search runs: how often it was found, by the turn's place. */
  found?: Map<number, number> | null;
  /** The reading over the words: the turn that broke is red here as well. */
  over?: Pick<ReadingOver, "turns"> | null;
  onGo(index: number): void;
  /** One column: shown only when it was asked for. */
  asked?: boolean;
}

// The JS parts, typed here for what this line passes them.
const CustomTooltip = CustomTooltipJs as unknown as ComponentType<{
  show: boolean;
  title: string;
  placement?: "top" | "bottom";
  children: ReactElement;
}>;
const Press = PressJs as unknown as ComponentType<
  Record<string, unknown> & { style?: CSSProperties }
>;

// Traces that run at the same time stand under each other, three lanes at
// most: the last one holds all others.
const MOST_LANES = 3;

const DAY = 86_400_000;

/** The lane of each bar by the time it ran, never by how wide it is drawn: a
 * dot is wider than its moment, and two quick turns are no overlap. */
function lanesOf(bars: { startedAt: string; latencyMs: number | null }[]) {
  const free: number[] = [];
  return bars.map((bar) => {
    const start = Date.parse(bar.startedAt);
    let lane = free.findIndex((end) => end <= start);
    if (lane < 0) lane = free.length;
    free[lane] = Math.max(start + (bar.latencyMs ?? 0), start + 1);
    return Math.min(lane, MOST_LANES - 1);
  });
}

/** The turns on one line of time over the words, each as long as it took: a
 * dot where nothing was recorded. It shows the turn one reads, the one that
 * broke and where the search found something. */
function SessionTimeline({
  turns,
  total,
  facts,
  reading,
  found = null,
  over = null,
  onGo,
  asked = false,
}: SessionTimelineProps) {
  const timeline = useMemo(() => {
    const start = dateOf(facts?.startedAt)?.getTime();
    const whole =
      start !== undefined && facts?.durationMs
        ? { start, end: start + facts.durationMs }
        : null;
    return {
      ...buildTimeline(
        turns.map((turn) => ({
          trace_id: turn.traceId,
          system_metrics: {
            start_time: turn.startedAt,
            total_latency_ms: turn.latencyMs,
          },
        })),
        whole,
      ),
      whole,
    };
  }, [turns, facts]);
  const { bars, omitted, whole } = timeline;
  if ((total ?? turns.length) < 2 || bars.length === 0) return null;
  const lanes = lanesOf(bars);

  const times = bars.map((bar) => Date.parse(bar.startedAt));
  const from = new Date(Math.min(...times, whole?.start ?? Infinity));
  const to = new Date(
    Math.max(
      ...bars.map((bar, k) => times[k] + (bar.latencyMs ?? 0)),
      whole?.end ?? -Infinity,
    ),
  );
  // Up to a day the times are clear, also over midnight.
  const said = to.getTime() - from.getTime() < DAY ? clock : dayOf;
  return (
    <div
      className={asked ? "strip asked" : "strip"}
      role="group"
      aria-label="Timeline"
      data-testid="session-timeline"
      style={{ "--lanes": Math.max(...lanes) + 1 } as CSSProperties}
    >
      <time dateTime={from.toISOString()}>{said(from)}</time>
      <div className="axis">
        {bars.map((bar, k) => {
          const turn = turns[bar.traceIndex];
          const hits = found?.get(turn.index) ?? 0;
          const at = new Date(bar.startedAt);
          // The same words and colour as in the list of the turns.
          const tag = over?.turns.get(turn.index)?.tag;
          const label = [
            `Turn ${turn.index + 1}`,
            tag?.text,
            at.toLocaleTimeString("en-GB"),
            turn.latencyMs && lasted(turn.latencyMs),
            hits && count(hits, "match", "matches"),
          ]
            .filter(Boolean)
            .join(", ");
          return (
            <CustomTooltip
              key={turn.index}
              show
              title={label}
              placement="bottom"
            >
              <Press
                className={[tag?.red && "red", hits && "has"]
                  .filter(Boolean)
                  .join(" ")}
                data-testid="session-timeline-bar"
                data-trace-id={bar.traceId}
                data-trace-index={turn.index}
                data-lane={lanes[k]}
                aria-label={label}
                aria-pressed={turn.index === reading}
                // The list of the turns is the way with the keyboard.
                tabIndex={-1}
                onClick={() => onGo(turn.index)}
                style={
                  {
                    "--l": `${bar.leftPct.toFixed(2)}%`,
                    "--w": turn.latencyMs
                      ? `${bar.widthPct.toFixed(2)}%`
                      : "0%",
                    "--k": lanes[k],
                  } as CSSProperties
                }
              />
            </CustomTooltip>
          );
        })}
      </div>
      <time dateTime={to.toISOString()}>{said(to)}</time>
      {omitted > 0 && (
        <span className="sr" data-testid="session-timeline-omitted">
          {`${count(omitted, "turn")} without a start time`}
        </span>
      )}
    </div>
  );
}

export default memo(SessionTimeline);
