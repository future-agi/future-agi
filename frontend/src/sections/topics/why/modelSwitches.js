import { useMemo } from "react";
import { markersInWindow } from "./releaseMarkers";
import { useChangesSummary } from "./whyEntry";

// A model that took another's place ("gpt-4o → gpt-5.1") reaches every
// session from one hour to the next, whether or not anyone recorded it as a
// release. The charts over time mark its day as they mark a release's. It
// comes with the changes the hub's badge already read, so no chart reads
// anything for it.

const DAY_MS = 24 * 60 * 60 * 1000;
const isText = (value) => typeof value === "string" && value.trim() !== "";

/**
 * The model switches among change events (a summary's, or an explanation's
 * own), as chart marks before their window is applied: `[{ id, name, at }]`.
 */
export function modelSwitches(events) {
  return (Array.isArray(events) ? events : [])
    .filter(
      (event) =>
        event?.kind === "model" &&
        isText(event.replaces ?? event.diff?.replaces) &&
        isText(event.label),
    )
    .map((event) => ({
      id: event.id,
      name: shortSwitch(event.label),
      at: event.at,
    }));
}

// The letters two models share at least for the second to be cut to what
// tells it apart, and the fewest left of it.
const SHARED = 8;
const LEFT = 3;

/**
 * A switch's name for a chart's label: a new model that shares most of its
 * name with the old one by what tells it apart ("gpt-3.5-turbo-0301 →
 * 0613"), any other whole ("gpt-4o → gpt-5.1").
 */
export function shortSwitch(name) {
  const [from, to, ...rest] = name.trim().split(" → ");
  if (!to || rest.length) return name.trim();
  let same = 0;
  while (same < to.length && from[same] === to[same]) same += 1;
  const cut = same > 0 ? to.lastIndexOf("-", same - 1) + 1 : 0;
  return cut >= SHARED && to.length - cut >= LEFT
    ? `${from} → ${to.slice(cut)}`
    : name.trim();
}

/**
 * The releases a chart marks with the switches beside them, oldest first,
 * each switch `model: true`. A release on a switch's own day (UTC) is one
 * mark that names both.
 */
export function withSwitches(releases, switches) {
  const dayOf = (mark) => Math.floor(mark.t / DAY_MS);
  const marks = [...releases];
  switches.forEach((change) => {
    const at = marks.findIndex((mark) => dayOf(mark) === dayOf(change));
    if (at === -1) marks.push({ ...change, model: true });
    else if (!marks[at].name.includes(change.name)) {
      const name = `${marks[at].name} + ${change.name}`;
      marks[at] = { ...marks[at], name, model: true };
    }
  });
  return marks.sort((a, b) => a.t - b.t);
}

/**
 * The project's model switches of the last two weeks inside `window`
 * (`{ start, end }`, all of them with none), oldest first, each `{ id, name,
 * t }`. Empty while the changes summary is not to be shown.
 */
export function useModelSwitches(projectId, window = null) {
  const { summary } = useChangesSummary(projectId);
  const events = summary?.events;
  const start = window?.start;
  const end = window?.end;
  return useMemo(() => {
    const days = start && end ? [start, end] : null;
    return markersInWindow(modelSwitches(events), days);
  }, [events, start, end]);
}
