import { EMPTY } from "src/sections/common/format/fmt";
import { declaredUnit } from "src/sections/common/Leaderboards/metricDisplay";

// One leaderboard run's results (Open full results): the board names the run
// by its rank (#2), so where a run chip would show the run's own index (#3)
// the page says this instead.
export const BOARD_ENTRY_LABEL = "This run";

export const shownRowOrder = (order, rowsFromOne) =>
  rowsFromOne && Number.isInteger(order) ? order + 1 : order;

export const isTimeDef = (def) =>
  def?.output_type === "ms" ||
  def?.key === "ops:latency" ||
  ((def?.output_type === "score" || !def?.output_type) &&
    declaredUnit(def) === "ms");

export const landingSeconds = (ms) =>
  Number.isFinite(ms) ? `${(ms / 1000).toFixed(2)} s` : EMPTY;

export function secondsAggregate(def, aggregate) {
  if (
    !isTimeDef(def) ||
    !Number.isFinite(aggregate?.value) ||
    aggregate.agg === "na_rate" ||
    aggregate.agg === "pass_rate"
  )
    return aggregate;
  return {
    ...aggregate,
    value: landingSeconds(aggregate.value),
    ...(Array.isArray(aggregate.ci95) && {
      ci95: aggregate.ci95.map(landingSeconds),
    }),
  };
}
