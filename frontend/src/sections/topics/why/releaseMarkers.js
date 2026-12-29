import { useMemo } from "react";
import { timeOf, useWhyMarkers } from "./whyApi";
import { useWhyExplainerFlag } from "./whyExplainerFlag";

// A project's release markers as lines on a time chart: a dashed vertical
// line at each release, labelled "v1.4.2 · Nov 28". They show only with the
// explainer on and the marker list answering: a refused list (404 while the
// server's gate is off) draws no lines.

const NONE = Object.freeze([]);
const HOUR_MS = 60 * 60 * 1000;
const DAY_MS = 24 * HOUR_MS;
// A release this close to the onset's midnight is the one a daily chart
// shows the change from.
const HALF_DAY_MS = DAY_MS / 2;

/**
 * The releases as a daily chart draws them. Its line moves only at
 * midnights, so the release the change shows from is drawn on the onset's
 * midnight (`onset`, in ms, where the after days start), with `moved` when
 * that is not its own time: its label then names that day, the day Compare
 * names ("v1.4.2 · from Nov 29"). That is a release less than half a day
 * from that midnight, or the one at `found`, the onset's own time, as a
 * comparison around a release has it. Every other release stays at its own
 * time, where its dot under the chart is, and so do all of them with no
 * onset.
 */
export function onDailyChart(releases, onset, found = null) {
  const list = Array.isArray(releases) ? releases : [];
  if (typeof onset !== "number" || !Number.isFinite(onset)) return list;
  return list.map((release) => {
    const near =
      Math.abs(release.t - onset) < HALF_DAY_MS || release.t === found;
    return near && release.t !== onset
      ? { ...release, t: onset, moved: true }
      : release;
  });
}

// A time in ms on the hour, rounded by `round` (Math.floor or Math.ceil), as
// an ISO string.
const hourOf = (ms, round) =>
  new Date(round(ms / HOUR_MS) * HOUR_MS).toISOString();

const MONTHS = [
  "Jan",
  "Feb",
  "Mar",
  "Apr",
  "May",
  "Jun",
  "Jul",
  "Aug",
  "Sep",
  "Oct",
  "Nov",
  "Dec",
];

/** "Nov 28", the UTC day of a time in ms. */
export function utcDay(ms) {
  const d = new Date(ms);
  return `${MONTHS[d.getUTCMonth()]} ${d.getUTCDate()}`;
}

/**
 * `{ from, to }` in ms from a window given as `{ start, end }` or as
 * `[from, to]`, or null when either end does not parse.
 */
export function windowBounds(window) {
  const [start, end] = Array.isArray(window)
    ? window
    : [window?.start, window?.end];
  const from = timeOf(start);
  const to = timeOf(end);
  return from === null || to === null || to < from ? null : { from, to };
}

/**
 * The releases that can be drawn, oldest first: each `{ id, name, t }` with
 * a name and a time, inside the window when one is given (its start
 * included, its end left out).
 */
export function markersInWindow(markers, window = null) {
  const bounds = window ? windowBounds(window) : null;
  if (window && !bounds) return NONE;
  return (Array.isArray(markers) ? markers : [])
    .map((marker) => ({
      id: marker?.id,
      name: typeof marker?.name === "string" ? marker.name.trim() : "",
      t: timeOf(marker?.at),
    }))
    .filter(
      (marker) =>
        marker.name &&
        marker.t !== null &&
        (!bounds || (marker.t >= bounds.from && marker.t < bounds.to)),
    )
    .sort((a, b) => a.t - b.t);
}

/**
 * "v1.4.2 · Nov 28", or "v1.4.2 · from Nov 29" for a release moved onto the
 * onset's midnight (onDailyChart); `dayOf` writes the day (UTC unless
 * given).
 */
export function releaseLabel(marker, dayOf = utcDay) {
  return `${marker.name} · ${marker.moved ? "from " : ""}${dayOf(marker.t)}`;
}

/**
 * The releases a chart draws, for its accessible name: "Releases: v1.4.2 on
 * Nov 28, v1.5.0 from Dec 6", or "Changes: …" with a model switch among them;
 * "" with none. `dayOf` writes the day (UTC unless given).
 */
export function releasesText(releases, dayOf = utcDay) {
  const list = Array.isArray(releases) ? releases : [];
  if (!list.length) return "";
  const each = list.map(
    (release) =>
      `${release.name} ${release.moved ? "from" : "on"} ${dayOf(release.t)}`,
  );
  const what = list.some((mark) => mark.model) ? "Changes" : "Releases";
  return `${what}: ${each.join(", ")}`;
}

/**
 * ApexCharts x-axis annotations for the releases (from markersInWindow):
 * a dashed line each, labelled at the top with releaseLabel.
 */
export function releaseAnnotations(releases, theme) {
  return (Array.isArray(releases) ? releases : []).map((release) => ({
    x: release.t,
    borderColor: theme.palette.text.disabled,
    strokeDashArray: 4,
    label: {
      text: releaseLabel(release),
      position: "top",
      orientation: "horizontal",
      borderWidth: 0,
      style: {
        color: theme.palette.text.tertiary,
        // The label is centred on its own line, which must not run through it.
        background: theme.palette.background.paper,
        fontSize: theme.typography?.s3?.fontSize,
      },
    },
  }));
}

/**
 * The project's releases inside `window` (`{ start, end }` or `[from, to]`,
 * the end left out; the newest ones with none), oldest first. Empty while
 * the explainer is off, while the list first loads, and when it is
 * refused; a moved window keeps the releases it has until its list loads.
 */
export function useReleaseMarkers(
  projectId,
  window,
  { enabled = true, expected = false } = {},
) {
  const flag = useWhyExplainerFlag();
  const start = Array.isArray(window) ? window[0] : window?.start;
  const end = Array.isArray(window) ? window[1] : window?.end;
  const given = Boolean(window);
  const bounds = given ? windowBounds([start, end]) : null;
  // The window goes to the server, which applies it before its limit on how
  // many releases it lists, so newer releases never crowd out a chart's. It
  // is widened to whole hours, its start rounded down and its end up: a live
  // run's window can start and end at now, and each poll would otherwise
  // read again. The exact window is applied here, below.
  const range = bounds
    ? {
        start: hourOf(bounds.from, Math.floor),
        end: hourOf(bounds.to, Math.ceil),
      }
    : null;
  // A window with nothing in it reads nothing.
  const open = !given || Boolean(bounds && bounds.to > bounds.from);
  const on = enabled && flag.enabled && open;
  const query = useWhyMarkers(projectId, {
    enabled: on,
    window: range,
    expected,
  });
  const markers = on && query.isSuccess ? query.data : null;
  return useMemo(
    () =>
      markers ? markersInWindow(markers, given ? [start, end] : null) : NONE,
    [markers, given, start, end],
  );
}

/**
 * The project's changes marked as expected inside `window`, oldest first,
 * each `{ id, name, t }`: read and kept as useReleaseMarkers keeps the
 * releases.
 */
export function useExpectedMarks(projectId, window, { enabled = true } = {}) {
  return useReleaseMarkers(projectId, window, { enabled, expected: true });
}

// A change marked as expected is the release it names when it is named the
// same and landed within this long of it (its time is the change's, which
// can be its save, a little before the release).
const EXPECTED_NEAR_MS = 2 * DAY_MS;

/**
 * The mark that notes `release` (`{ name, t }`) as expected, from
 * useExpectedMarks, or null: one named the same, within two days of it.
 */
export function expectedFor(release, marks) {
  const name = String(release?.name ?? "")
    .trim()
    .toLowerCase();
  if (!name || typeof release?.t !== "number") return null;
  return (
    (Array.isArray(marks) ? marks : []).find(
      (mark) =>
        mark.name.trim().toLowerCase() === name &&
        Math.abs(mark.t - release.t) <= EXPECTED_NEAR_MS,
    ) ?? null
  );
}
