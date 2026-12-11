import React from "react";
import PropTypes from "prop-types";
import { Box, Stack, Tooltip, Typography } from "@mui/material";
import {
  LANES,
  LANE_WORD,
  STATE,
  STATE_ORDER,
  STATE_WORD,
  formatWhen,
  leadEventId,
  timeOf,
} from "./whyApi";

// The marker row under the explainer chart: up to three changes near where
// the number started to move, each a dot with its label. The cause, when the
// run names one, is the filled dot; it sits on the break, under the chart's
// dashed onset line, with a dashed line up to the plot. With only part
// causes no dot is filled: the largest part comes first, where it landed.
// Changes that landed less than an hour apart, or too close to tell apart on
// the plot, share one dot, "A + B". Hovering a dot shows each change's time,
// what the run found about it and where it came from; a click scrolls to the
// change's cause row when the page shows one.

const HOUR_MS = 60 * 60 * 1000;
const DAY_MS = 24 * HOUR_MS;
export const MAX_MARKERS = 3;
// Changes less than this apart landed together, as the explainer groups them.
export const TOGETHER_MS = HOUR_MS;
// A change other than a cause or part cause counts as near the onset only
// inside these: the explainer's own timing window before it, a day after it.
const NEAR_BEFORE_MS = 3 * DAY_MS;
const NEAR_AFTER_MS = DAY_MS;
// The fallback plot gutters (px) before the chart reports where its plot is.
const PLOT_LEFT = 48;
const PLOT_RIGHT = 16;
// A dot's radius and where its centre sits in the row (px).
const R = 4;
const ROW_H = 24;
const CY = 14;
// The space kept between a label and the next dot (px).
const LABEL_GAP = 16;
// Dots closer than this on the plot share one (px).
const MERGE_PX = 10;
// The space kept between two labels (px).
const LABEL_SPACE = 10;
// A label's width is estimated from its length: about this per character
// of 12px text (px).
const CHAR_PX = 7;

const isText = (value) => typeof value === "string" && value.trim() !== "";
const isFiniteNumber = (value) =>
  typeof value === "number" && Number.isFinite(value);
const laneIndex = (kind) => {
  const index = LANES.indexOf(kind);
  return index === -1 ? LANES.length : index;
};

// What the run found about each change, `{ state, origin }`: the strip's
// rows by the change each names, then the waterfall's measured changes. A
// lane's row names one change, so a second measured change on the same lane
// is read from the waterfall: the cause, or else a part cause.
function rolesByEvent(result) {
  const rows = Array.isArray(result?.sources) ? result.sources : [];
  const roles = new Map();
  rows.forEach((row) => {
    if (row && isText(row.event_id) && STATE_ORDER.includes(row.state)) {
      roles.set(row.event_id, {
        state: row.state,
        origin: isText(row.origin) ? row.origin : "",
      });
    }
  });
  const causeId = isText(result?.cause_event_id) ? result.cause_event_id : null;
  const steps = Array.isArray(result?.waterfall) ? result.waterfall : [];
  steps.forEach((step) => {
    const ids =
      step?.kind === "step"
        ? [step.event_id]
        : step?.kind === "joint" && Array.isArray(step.event_ids)
          ? step.event_ids
          : [];
    ids.filter(isText).forEach((id) => {
      if (roles.has(id)) return;
      roles.set(id, {
        state: id === causeId ? STATE.CAUSE : STATE.PARTLY,
        origin: "",
      });
    });
  });
  return roles;
}

// Runs of changes in the order they landed, then lane order, each landing
// less than an hour after the one before.
function together(events) {
  const runs = [];
  [...events]
    .sort((a, b) => a.at - b.at || laneIndex(a.kind) - laneIndex(b.kind))
    .forEach((event) => {
      const run = runs[runs.length - 1];
      if (run && event.at - run[run.length - 1].at < TOGETHER_MS) {
        run.push(event);
      } else {
        runs.push([event]);
      }
    });
  return runs;
}

// Dots closer than MERGE_PX on a plot `width` px wide share one, "A + B",
// in the place of the one that ranks first.
function mergeClose(groups, width) {
  const merged = [];
  groups.forEach((group) => {
    const near = merged.find(
      (other) => Math.abs(other.frac - group.frac) * width < MERGE_PX,
    );
    if (!near) {
      merged.push({ ...group });
      return;
    }
    const events =
      group.frac < near.frac
        ? [...group.events, ...near.events]
        : [...near.events, ...group.events];
    near.key = events.map((event) => event.id).join("|");
    near.label = events.map((event) => event.label).join(" + ");
    near.main = near.main || group.main;
    near.events = events;
  });
  return merged;
}

/**
 * The dots under the chart, left to right, at most MAX_MARKERS: each
 * `{ key, t, frac, label, main, events }`, where `t` is where it is drawn
 * (the cause's dot on the onset, any other where its first change landed),
 * `frac` that place across the plot from `from` to `to`, `main` whether it
 * holds the cause, and `events` each change's `{ id, label, when, state,
 * origin }`. Changes are put on one dot by when they landed, before the
 * cause's dot moves to the onset. Empty with no onset in the plot. With the
 * plot's `width` in px, dots too close to tell apart share one.
 *
 * The change that leads (the cause, or else the largest part) comes first,
 * then causes and part causes, then the other changes near the onset, those
 * the strip names but has not ruled out first; ties go to the nearest one.
 */
export function changeMarkers(result, { from, to, width = null } = {}) {
  const onset = timeOf(result?.change?.onset?.t);
  if (
    onset === null ||
    typeof from !== "number" ||
    typeof to !== "number" ||
    !(to > from) ||
    onset < from ||
    onset > to
  ) {
    return [];
  }
  const causeId = isText(result?.cause_event_id) ? result.cause_event_id : null;
  const leadId = leadEventId(result);
  const roles = rolesByEvent(result);
  const events = (Array.isArray(result?.events) ? result.events : [])
    .map((event) => ({ event, at: timeOf(event?.at) }))
    .filter(({ event, at }) => at !== null && isText(event?.id))
    .map(({ event, at }) => {
      const role = roles.get(event.id) ?? null;
      const lead = event.id === leadId;
      const cause = event.id === causeId;
      const rank = lead
        ? 0
        : role?.state === STATE.CAUSE || role?.state === STATE.PARTLY
          ? 1
          : role && role.state !== STATE.NOT_IT
            ? 2
            : 3;
      return {
        id: event.id,
        kind: event.kind,
        at,
        cause,
        rank,
        label: isText(event.label)
          ? event.label
          : (LANE_WORD[event.kind] ?? "Change"),
        state: cause ? STATE_WORD.cause : role ? STATE_WORD[role.state] : "",
        origin: isText(event.origin) ? event.origin : (role?.origin ?? ""),
      };
    })
    .filter((event) => {
      // The cause is drawn on the onset, so it shows wherever it landed.
      if (event.cause) return true;
      if (event.at < from || event.at > to) return false;
      if (event.rank <= 1) return true;
      return (
        event.at >= onset - NEAR_BEFORE_MS && event.at <= onset + NEAR_AFTER_MS
      );
    });
  const groups = together(events).map((run) => {
    // Once grouped by when they landed, the cause's dot moves to the onset.
    const main = run.some((event) => event.cause);
    const t = main ? onset : run[0].at;
    return {
      key: run.map((event) => event.id).join("|"),
      t,
      frac: (t - from) / (to - from),
      label: run.map((event) => event.label).join(" + "),
      main,
      rank: Math.min(...run.map((event) => event.rank)),
      distance: Math.min(...run.map((event) => Math.abs(event.at - onset))),
      events: run.map(({ id, label, at, state, origin }) => ({
        id,
        label,
        when: formatWhen(new Date(at).toISOString()),
        state,
        origin,
      })),
    };
  });
  const best = groups
    .sort((a, b) => a.rank - b.rank || a.distance - b.distance)
    .slice(0, MAX_MARKERS);
  const kept =
    typeof width === "number" && width > 0 ? mergeClose(best, width) : best;
  return kept
    .sort((a, b) => a.t - b.t || (b.main ? 1 : 0) - (a.main ? 1 : 0))
    .map(({ rank, distance, ...group }) => group);
}

const labelWidth = (label) => label.length * CHAR_PX;

/**
 * Where each dot's label goes once the plot's place is known (`{ left,
 * width }` in px): right of its dot, else left of it, never over another
 * label or past the plot. The main dot is placed first and always kept, its
 * label cut if it must be; any other dot with no room for its whole label is
 * left out. Each kept marker gains `x` (its centre, px), `onLeft` and
 * `maxWidth` (px), left to right.
 */
export function placeLabels(markers, plot) {
  const lo = plot.left - 2;
  const hi = plot.left + plot.width;
  const taken = [];
  const free = ([a, b]) =>
    a >= lo &&
    b <= hi &&
    taken.every(([c, d]) => b + LABEL_SPACE <= c || a >= d + LABEL_SPACE);
  const placed = new Map();
  [...markers]
    .sort((a, b) => (b.main ? 1 : 0) - (a.main ? 1 : 0))
    .forEach((marker) => {
      const x = plot.left + marker.frac * plot.width;
      const width = labelWidth(marker.label);
      // A dot on the plot's edge may hang past it; its label may not.
      const right = [Math.max(lo, x - R - 1), x + R + 6 + width];
      const left = [x - R - 6 - width, Math.min(hi, x + R + 1)];
      if (free(right) || free(left)) {
        const onLeft = !free(right);
        taken.push(onLeft ? left : right);
        placed.set(marker.key, {
          ...marker,
          x,
          onLeft,
          maxWidth: width + LABEL_SPACE,
        });
        return;
      }
      if (!marker.main) return;
      // The main dot with no room for its whole label takes the roomier side.
      const roomRight = hi - (x + R + 6);
      const roomLeft = x - R - 6 - plot.left;
      const onLeft = roomLeft > roomRight;
      taken.push(onLeft ? [lo, left[1]] : [right[0], hi]);
      placed.set(marker.key, {
        ...marker,
        x,
        onLeft,
        maxWidth: Math.max(0, onLeft ? roomLeft : roomRight),
      });
    });
  return markers
    .filter((marker) => placed.has(marker.key))
    .map((marker) => placed.get(marker.key));
}

// Before the chart reports its plot: the default gutters, and each label as
// wide as the gap to the next dot.
function unplaced(markers) {
  const inner = `(100% - ${PLOT_LEFT + PLOT_RIGHT}px)`;
  return markers.map((marker, index) => {
    const next = markers[index + 1];
    const previous = markers[index - 1];
    // The last label turns to the left near the right edge.
    const onLeft = !next && marker.frac > 0.75;
    const room = onLeft
      ? marker.frac - (previous?.frac ?? 0)
      : (next?.frac ?? 1) - marker.frac;
    return {
      ...marker,
      x: `calc(${PLOT_LEFT}px + ${marker.frac} * ${inner})`,
      onLeft,
      maxWidth: `calc(${room} * ${inner} - ${LABEL_GAP}px)`,
    };
  });
}

/** The cause row a change has on the page, if the page shows one. */
export function causeRowOf(eventId, root = globalThis.document) {
  const rows = root?.querySelectorAll?.('[data-testid="why-cause-row"]') ?? [];
  return [...rows].find((row) => row.getAttribute("data-event") === eventId);
}

function Detail({ events }) {
  return (
    <Stack gap={1} sx={{ maxWidth: 280 }}>
      {events.map((event) => (
        <Box key={event.id}>
          <Typography variant="s3" component="div">
            {[event.when, event.state].filter(Boolean).join(" · ")}
          </Typography>
          <Typography variant="s1" component="div" sx={{ fontWeight: 500 }}>
            {event.label}
          </Typography>
          {event.origin && (
            <Typography variant="s3" component="div">
              {event.origin}
            </Typography>
          )}
        </Box>
      ))}
    </Stack>
  );
}

Detail.propTypes = { events: PropTypes.array.isRequired };

export default function ChangeMarkers({ result, from, to, plot = null }) {
  const markers = changeMarkers(result, { from, to, width: plot?.width });
  if (!markers.length) return null;
  // Each dot's place (`x`) and its label's widest as CSS lengths from the
  // row's left edge.
  const shown = plot
    ? placeLabels(markers, plot).map((marker) => ({
        ...marker,
        x: `${marker.x}px`,
        maxWidth: `${marker.maxWidth}px`,
      }))
    : unplaced(markers);
  const main = shown.find((marker) => marker.main);
  const open = (marker) => {
    const row = marker.events
      .map((event) => causeRowOf(event.id))
      .find(Boolean);
    row?.scrollIntoView?.({ behavior: "smooth", block: "center" });
  };
  return (
    <>
      {/* From the plot's bottom edge, once the chart reports it, down to the
          main dot; until then from the row's top. */}
      {main && (
        <Box
          aria-hidden
          data-testid="why-change-connector"
          sx={{
            position: "absolute",
            left: main.x,
            top: isFiniteNumber(plot?.bottom)
              ? `${plot.bottom}px`
              : `calc(100% - ${ROW_H}px)`,
            bottom: ROW_H - (CY - R - 1),
            borderLeft: "1px dashed",
            borderColor: "text.secondary",
            pointerEvents: "none",
          }}
        />
      )}
      <Box
        role="group"
        aria-label="Changes near the start"
        data-testid="why-change-markers"
        sx={{ position: "relative", height: ROW_H }}
      >
        {shown.map((marker) => {
          const { onLeft } = marker;
          const ink = marker.main ? "text.primary" : "text.tertiary";
          const first = marker.events[0];
          const name = [marker.label, first.when, first.state]
            .filter(Boolean)
            .join(", ");
          return (
            <React.Fragment key={marker.key}>
              <Tooltip
                title={<Detail events={marker.events} />}
                describeChild
                arrow
              >
                <Box
                  component="button"
                  type="button"
                  aria-label={name}
                  data-testid="why-change-marker"
                  data-fill={marker.main ? "filled" : "hollow"}
                  onClick={() => open(marker)}
                  sx={{
                    position: "absolute",
                    left: marker.x,
                    top: CY - R,
                    width: R * 2,
                    height: R * 2,
                    p: 0,
                    ml: `${-R}px`,
                    borderRadius: "50%",
                    border: "1.5px solid",
                    borderColor: ink,
                    bgcolor: marker.main ? ink : "background.paper",
                    cursor: "pointer",
                    "&:focus-visible": {
                      outline: (theme) =>
                        `2px solid ${theme.palette.border.focus}`,
                      outlineOffset: 2,
                    },
                  }}
                />
              </Tooltip>
              <Typography
                variant="s1"
                noWrap
                aria-hidden
                data-testid="why-change-label"
                sx={{
                  position: "absolute",
                  top: CY - 9,
                  lineHeight: "18px",
                  maxWidth: marker.maxWidth,
                  color: marker.main ? "text.primary" : "text.secondary",
                  fontWeight: marker.main ? 500 : 400,
                  pointerEvents: "none",
                  ...(onLeft
                    ? { right: `calc(100% - ${marker.x} + ${R + 6}px)` }
                    : { left: `calc(${marker.x} + ${R + 6}px)` }),
                }}
              >
                {marker.label}
              </Typography>
            </React.Fragment>
          );
        })}
      </Box>
    </>
  );
}

ChangeMarkers.propTypes = {
  /** The explanation's snapshot (`result`). */
  result: PropTypes.object,
  /** The plot's first and last time, in ms. */
  from: PropTypes.number,
  to: PropTypes.number,
  /**
   * Where the chart's plot sits in its box, in px, once it has drawn:
   * `bottom` is its lower edge from the box's top. The row goes right under
   * the chart, both inside one positioned box, so the dashed line can reach
   * the plot.
   */
  plot: PropTypes.shape({
    left: PropTypes.number,
    width: PropTypes.number,
    bottom: PropTypes.number,
  }),
};
