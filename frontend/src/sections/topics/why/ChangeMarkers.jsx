import React, { useId, useLayoutEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  ButtonBase,
  Popover,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import PartialNote from "./PartialNote";
import { ALL_CHANGES_DAYS, changeDetails } from "./whatChanged";
import {
  LANES,
  LANE_ICON,
  LANE_LABEL,
  LANE_WORD,
  STATE,
  STATE_ORDER,
  STATE_WORD,
  comparesStretches,
  formatWhen,
  landedAt,
  leadEventId,
  originText,
  resultGroups,
  stateWord,
  timeOf,
  windowText,
} from "./whyApi";

// The marker row under the explainer chart: up to three changes near where
// the number started to move, each a dot with its label. The cause, when the
// run names one, is the filled dot; it sits on the break, under the chart's
// dashed onset line, with a dashed line up to the plot. Changes that moved
// it together with no single cause ("A + B · +23% together") are filled and
// sit there the same way. With only part causes no dot is filled: the
// largest part comes first, where it landed.
// Changes that landed less than an hour apart, or too close to tell apart on
// the plot, share one dot, "A + B", each label once. Hovering a dot shows
// each change's time, what the run found about it and where it came from; a
// click scrolls to the change's cause row when the page shows one. Under the
// plot's right end, "All changes (N)" lists every change the explanation
// collected, the ones without a dot included.

const HOUR_MS = 60 * 60 * 1000;
const DAY_MS = 24 * HOUR_MS;
// eslint-disable-next-line react-refresh/only-export-components
export const MAX_MARKERS = 3;
// Changes less than this apart landed together, as the explainer groups them.
// eslint-disable-next-line react-refresh/only-export-components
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
// The space kept between the last label and "All changes (N)" (px).
const BUTTON_GAP = 8;
// A release the explainer folds into the prompt version or model it names
// (the same label, landed at most a day apart) is one change with it.
const RELEASE_ORIGIN = "from release markers";
const NAMED_KINDS = ["prompt", "model"];
const SAME_CHANGE_MS = DAY_MS;

const isText = (value) => typeof value === "string" && value.trim() !== "";
const words = (text) => text.trim().split(/\s+/).join(" ").toLowerCase();
// Each label once, in the order they come: "A + B", never "A + A".
const joinLabels = (events) =>
  [...new Set(events.map((event) => event.label))].join(" + ");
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

// When a change reached the agent, in ms, as every title on the page dates
// it (landedAt): a version folded with the release of the same name that
// shipped it just before landed with that release ("Dec 12, 23:59", not the
// minute the spans first showed it). `also` is the same change as another
// copy saved it, whose release counts the same way.
function shippedAt(event, also = null) {
  const own = timeOf(landedAt(event));
  if (own === null || !also?.release) return own;
  const other = timeOf(landedAt({ ...event, release: also.release }));
  return other === null ? own : Math.min(own, other);
}

// The changes a run with no single cause says moved the number together
// (its waterfall's joint step, "A + B · +23% together"): the verdict names
// them, so their shared dot is the main one, as a cause's is.
function jointIds(result) {
  const steps = Array.isArray(result?.waterfall) ? result.waterfall : [];
  const step = steps.find(
    (s) => s?.kind === "joint" && Array.isArray(s.event_ids),
  );
  return new Set(step ? step.event_ids.filter(isText) : []);
}

// The explanation's changes, each once. A snapshot saved before the
// explainer folded releases keeps a release beside the prompt version or
// model it names; that release is left out unless the run measured it.
function changesOf(result, roles) {
  const events = Array.isArray(result?.events) ? result.events : [];
  const measured = new Set(
    [result?.cause_event_id, leadEventId(result)].filter(isText),
  );
  const named = [];
  events.forEach((event) => {
    const at = timeOf(event?.at);
    if (at === null || !NAMED_KINDS.includes(event.kind)) return;
    if (isText(event.label)) named.push({ label: words(event.label), at });
  });
  const folded = (event) => {
    if (event?.kind !== "agent" || event.origin !== RELEASE_ORIGIN) {
      return false;
    }
    const role = roles.get(event.id)?.state;
    if (measured.has(event.id) || role === STATE.CAUSE) return false;
    if (role === STATE.PARTLY) return false;
    const at = timeOf(event.at);
    if (at === null || !isText(event.label)) return false;
    const label = words(event.label);
    return named.some(
      (change) =>
        change.label === label && Math.abs(change.at - at) <= SAME_CHANGE_MS,
    );
  };
  return events.filter((event) => !folded(event));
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
    near.label = joinLabels(events);
    near.main = near.main || group.main;
    near.events = events;
  });
  return merged;
}

/**
 * The dots under the chart, left to right, at most MAX_MARKERS: each
 * `{ key, t, frac, label, main, events }`, where `t` is where it is drawn
 * (the cause's dot on the onset, any other where its first change landed; the
 * cause's too when the run compares two stretches of days), `frac` that place
 * across the plot from `from` to `to`, `main` whether it holds the cause, and
 * `events` each change's `{ id, label, when, state, origin }`. Changes are put on one dot by when they landed, before the
 * cause's dot moves to the onset. Empty with no onset in the plot. With the
 * plot's `width` in px, dots too close to tell apart share one.
 *
 * The change that leads (the cause, or else the largest part) comes first,
 * then causes and part causes, then the other changes near the onset, those
 * the strip names but has not ruled out first; ties go to the nearest one.
 *
 * A group comparison (resultGroups) has no onset: nothing changed at a
 * time, so every change in the plot is a dot where it landed, none near an
 * onset or moved onto one.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function changeMarkers(result, { from, to, width = null } = {}) {
  const sameDays = Boolean(resultGroups(result));
  const onset = sameDays ? null : timeOf(result?.change?.onset?.t);
  if (
    (!sameDays && onset === null) ||
    typeof from !== "number" ||
    typeof to !== "number" ||
    !(to > from) ||
    (!sameDays && (onset < from || onset > to))
  ) {
    return [];
  }
  const causeId = isText(result?.cause_event_id) ? result.cause_event_id : null;
  const leadId = leadEventId(result);
  const roles = rolesByEvent(result);
  const joint = causeId ? new Set() : jointIds(result);
  // Each change where its chip, its row and the list date it (shippedAt).
  const events = changesOf(result, roles)
    .map((event) => ({ event, at: shippedAt(event) }))
    .filter(({ event, at }) => at !== null && isText(event?.id))
    .map(({ event, at }) => {
      const role = roles.get(event.id) ?? null;
      const lead = event.id === leadId || joint.has(event.id);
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
        // The cause, or the changes that landed together and moved it
        // between them, are the main dot.
        main: cause || joint.has(event.id),
        rank,
        label: isText(event.label)
          ? event.label
          : LANE_WORD[event.kind] ?? "Change",
        state: cause
          ? STATE_WORD.cause
          : role
            ? stateWord(role.state, true)
            : "",
        origin: originText(event) || (role?.origin ?? ""),
      };
    })
    .filter((event) => {
      // The cause is drawn on the onset, so it shows wherever it landed.
      if (event.cause) return true;
      if (event.at < from || event.at > to) return false;
      if (event.rank <= 1 || sameDays) return true;
      return (
        event.at >= onset - NEAR_BEFORE_MS && event.at <= onset + NEAR_AFTER_MS
      );
    });
  const runs = together(events);
  // One main dot: the cause's, or else the one holding most of the changes
  // that moved it together.
  const mainCount = (run) => run.filter((event) => event.main).length;
  const mainRun = runs.reduce(
    (best, run) => (mainCount(run) > (best ? mainCount(best) : 0) ? run : best),
    null,
  );
  // Two stretches of a topic's days are held against each other from a day the
  // page chose, which is no onset: the cause's dot stays where it landed.
  const stretches = comparesStretches(result);
  const groups = runs.map((run) => {
    // Once grouped by when they landed, the cause's dot moves to the onset.
    const main = !sameDays && run === mainRun;
    const landed = Math.min(to, Math.max(from, run[0].at));
    const t = main && !stretches ? onset : landed;
    return {
      key: run.map((event) => event.id).join("|"),
      t,
      frac: (t - from) / (to - from),
      label: joinLabels(run),
      main,
      rank: Math.min(...run.map((event) => event.rank)),
      distance: sameDays
        ? 0
        : Math.min(...run.map((event) => Math.abs(event.at - onset))),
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

/**
 * Every change the explanation collected, in the order they landed, then
 * lane order: `{ id, kind, label, when, day, state }`, where `state` is
 * what the run found about it in words ("Cause", "Not it"), or "" when it
 * found nothing. A change with no time or no id is left out, and so is a
 * release saved beside the prompt version or model it names.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function allChanges(result) {
  const causeId = isText(result?.cause_event_id) ? result.cause_event_id : null;
  const roles = rolesByEvent(result);
  return changesOf(result, roles)
    .map((event) => ({ event, at: shippedAt(event) }))
    .filter(({ event, at }) => at !== null && isText(event?.id))
    .sort(
      (a, b) =>
        a.at - b.at || laneIndex(a.event.kind) - laneIndex(b.event.kind),
    )
    .map(({ event, at }) => {
      const role = roles.get(event.id) ?? null;
      const when = formatWhen(new Date(at).toISOString());
      return {
        id: event.id,
        kind: event.kind,
        origin: originText(event),
        label: isText(event.label)
          ? event.label
          : LANE_WORD[event.kind] ?? "Change",
        when,
        day: when.split(",")[0],
        state:
          event.id === causeId
            ? STATE_WORD.cause
            : role
              ? stateWord(role.state, true, result?.verdict?.kind === "noise")
              : "",
      };
    });
}

// A label moved onto a prompt version names that version as its ref, but it
// is a change of its own.
const LABEL_MOVE = /^prompt:label-/;

/**
 * The project's changes of the last two weeks (`events`, the events read
 * What changed lists), as "All changes (N)" lists them on every
 * explainer, in the order they landed: `{ id, key, kind, label, when, day,
 * state, origin }`. `state` is what this run found about the change, read
 * under the id it saved the change at: the change's own, the same change
 * seen at another minute, or the change that names the same version or
 * model; "" when this run says nothing about it. `id` is that saved id, so
 * the change's row on the page opens; `key` is the change's own. Null
 * without a list: the page then lists the run's own changes (allChanges).
 */
// eslint-disable-next-line react-refresh/only-export-components
export function projectChanges(result, events) {
  if (!Array.isArray(events)) return null;
  const own = new Map(allChanges(result).map((change) => [change.id, change]));
  const saved = Array.isArray(result?.events) ? result.events : [];
  const occurrence = (id) =>
    isText(id) ? id.replace(/:\d{8}T\d{4}$/, "") : "";
  const savedId = (event) => {
    if (own.has(event.id)) return event.id;
    const same = saved.find(
      (item) =>
        isText(item?.id) &&
        own.has(item.id) &&
        (occurrence(item.id) === occurrence(event.id) ||
          (!LABEL_MOVE.test(event.id) &&
            isText(event.ref) &&
            item.kind === event.kind &&
            item.ref === event.ref)),
    );
    return same ? same.id : event.id;
  };
  const listed = events
    .filter((event) => timeOf(event?.at) !== null && isText(event?.id))
    .map((event) => {
      const id = savedId(event);
      const at = shippedAt(
        event,
        saved.find((item) => item?.id === id),
      );
      const when = formatWhen(new Date(at).toISOString());
      return {
        id,
        key: event.id,
        kind: event.kind,
        origin: originText(event),
        label: isText(event.label)
          ? event.label
          : LANE_WORD[event.kind] ?? "Change",
        when,
        day: when.split(",")[0],
        state: own.get(id)?.state ?? "",
        at,
      };
    });
  // "All changes" is the project's two weeks on every run, as the design's
  // one definition of a change. Of the run's own changes the two weeks do
  // not hold (an older or longer window than theirs), only its cause or
  // part causes stay listed, so what it found is never missing. They are
  // `outside` the two weeks, so they stand apart and are not counted: What
  // changed counts the two weeks alone. The rest (an older run's other
  // changes) are left out.
  const held = new Set(listed.map((row) => row.id));
  const atOf = (id) => shippedAt(saved.find((item) => item?.id === id));
  const found = new Set([STATE_WORD[STATE.CAUSE], STATE_WORD[STATE.PARTLY]]);
  const kept = [...own.values()]
    .filter((change) => !held.has(change.id) && found.has(change.state))
    .map((change) => ({
      ...change,
      key: change.id,
      at: atOf(change.id),
      outside: true,
    }));
  return [...listed, ...kept]
    .sort((a, b) => a.at - b.at || laneIndex(a.kind) - laneIndex(b.kind))
    .map(({ at, ...row }) => row);
}

const labelWidth = (label) => label.length * CHAR_PX;

/**
 * Where each dot's label goes once the plot's place is known (`{ left,
 * width }` in px): right of its dot, else left of it, never over another
 * label or past the plot. With `limit` (px from the row's left), no label
 * runs past it either, so it stays clear of what sits at the row's right
 * end. The main dot is placed first and always kept, its label cut if it
 * must be (`cut`); any other dot with no room for its whole label is left
 * out. The main label goes right of its dot, or left of it when only that
 * leaves room for more of the other labels (a change a day after the start).
 * Each kept marker gains `x` (its centre, px), `onLeft` and `maxWidth` (px),
 * left to right.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function placeLabels(markers, plot) {
  const rightFirst = arrangeLabels(markers, plot, false);
  if (rightFirst.length === markers.length) return rightFirst;
  const leftFirst = arrangeLabels(markers, plot, true);
  return leftFirst.length > rightFirst.length ? leftFirst : rightFirst;
}

// placeLabels with the main label put left of its dot first, when
// `mainLeft` and it fits there whole.
function arrangeLabels(markers, plot, mainLeft) {
  const lo = plot.left - 2;
  const edge = plot.left + plot.width;
  const hi = isFiniteNumber(plot.limit) ? Math.min(edge, plot.limit) : edge;
  const taken = [];
  // A dot past the limit has no room on either side: its own place is what
  // sits there.
  const free = ([a, b]) =>
    a <= b &&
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
      const left = [x - R - 6 - width, Math.min(edge, x + R + 1)];
      if (free(right) || free(left)) {
        const onLeft = marker.main && mainLeft ? free(left) : !free(right);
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
        cut: true,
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

/**
 * The row a change has on the page, if the page shows one: its cause row
 * under the waterfall, or its row among the changes checked and ruled out.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function causeRowOf(eventId, root = globalThis.document) {
  const rows =
    root?.querySelectorAll?.(
      '[data-testid="why-cause-row"], [data-testid="why-ruled-out-row"]',
    ) ?? [];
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

const scrollToRow = (row) =>
  row?.scrollIntoView?.({ behavior: "smooth", block: "center" });

// One change in the "All changes" list: its lane, label and day, and what
// the run found about it. A change with a cause row on the page goes there;
// any other says what it is in a toast.
function ChangeRow({ change, onOpen = null }) {
  // The lane by its full name, as What changed's list names it.
  const lane = LANE_LABEL[change.kind];
  const toast = () =>
    enqueueSnackbar(
      changeDetails({ ...change, laneLabel: LANE_LABEL[change.kind] }),
      { variant: "info" },
    );
  const found = change.state === STATE_WORD.cause;
  // Spans throughout, so the row can sit inside a button.
  const body = (
    <Stack
      component="span"
      direction="row"
      alignItems="flex-start"
      gap={1}
      sx={{ width: 1, minWidth: 0, px: 1, py: 0.75, textAlign: "left" }}
    >
      <Box
        component="span"
        sx={{
          display: "block",
          width: 16,
          flexShrink: 0,
          pt: 0.25,
          color: "text.secondary",
        }}
      >
        {LANE_ICON[change.kind] && (
          <Iconify icon={LANE_ICON[change.kind]} width={14} />
        )}
      </Box>
      <Box component="span" sx={{ display: "block", flex: 1, minWidth: 0 }}>
        <Typography
          variant="s1"
          component="span"
          noWrap
          title={change.label}
          sx={{ display: "block" }}
        >
          {change.label}
        </Typography>
        {(lane || change.state) && (
          <Typography
            variant="s3"
            component="span"
            sx={{
              display: "block",
              color: found ? "text.primary" : "text.tertiary",
              fontWeight: found ? 500 : 400,
            }}
          >
            {[lane, change.state].filter(Boolean).join(" · ")}
          </Typography>
        )}
      </Box>
      <Typography
        variant="s3"
        component="span"
        title={change.when}
        sx={{
          display: "block",
          color: "text.tertiary",
          flexShrink: 0,
          pt: 0.25,
        }}
      >
        {change.day}
      </Typography>
    </Stack>
  );
  // What the change is, in full, on hover: the design's row tip.
  const details = changeDetails({
    ...change,
    laneLabel: LANE_LABEL[change.kind],
  });
  return (
    <Box component="li" sx={{ listStyle: "none" }}>
      <Tooltip
        title={details ? <span>{details}</span> : ""}
        placement="left"
        describeChild
      >
        <ButtonBase
          onClick={onOpen ?? toast}
          data-testid="why-all-changes-row"
          data-goes={onOpen ? "row" : "toast"}
          sx={{
            width: 1,
            borderRadius: "4px",
            "&:hover": { bgcolor: "action.hover" },
            "&:focus-visible": {
              outline: (theme) => `2px solid ${theme.palette.border.focus}`,
            },
          }}
        >
          {body}
        </ButtonBase>
      </Tooltip>
    </Box>
  );
}

ChangeRow.propTypes = {
  change: PropTypes.object.isRequired,
  onOpen: PropTypes.func,
};

// The list's title when the project's two weeks could not be read: it holds
// the explanation's own changes alone.
const OWN_CHANGES = "Changes this explanation found";
// The heading over what the explanation found outside the two weeks.
const OUTSIDE_DAYS = "Found by this explanation on other days";

// "All changes (N)" at the marker row's right end, under the plot's: every
// change of the project's last two weeks (the list What changed
// counts), or, until that is read, every change the explanation collected,
// in a popover. With `short` the two weeks could not be read: the list is
// the explanation's own, says so, and is not counted as all changes. A
// change with a row on the page opens it (`onOpenRow`).
const AllChangesButton = React.forwardRef(function AllChangesButton(
  {
    changes,
    right = 0,
    top = CY,
    days = "",
    counted = true,
    partial = [],
    short = false,
    unread = [],
    onOpenRow,
  },
  ref,
) {
  const [anchor, setAnchor] = useState(null);
  // The changes that have a row on the page, read as the list opens.
  const [linked, setLinked] = useState(() => new Set());
  const titleId = useId();
  const open = Boolean(anchor);
  const listName = short ? OWN_CHANGES : "All changes";
  const inside = changes.filter((change) => !change.outside);
  const outside = changes.filter((change) => change.outside);
  const rowsOf = (list) =>
    list.map((change) => (
      <ChangeRow
        key={change.key ?? change.id}
        change={change}
        onOpen={
          linked.has(change.id)
            ? () => {
                setAnchor(null);
                onOpenRow(change.id);
              }
            : null
        }
      />
    ));
  return (
    <>
      <Button
        ref={ref}
        variant="text"
        color="inherit"
        size="small"
        aria-haspopup="dialog"
        aria-expanded={open}
        data-testid="why-all-changes"
        startIcon={<Iconify icon="solar:menu-dots-bold" width={13} />}
        onClick={(event) => {
          setLinked(
            new Set(
              changes
                .filter((change) => causeRowOf(change.id))
                .map((change) => change.id),
            ),
          );
          setAnchor(event.currentTarget);
        }}
        // Centred on the dots' line, or on the one under it (`top`), ending
        // where the plot ends.
        sx={{
          position: "absolute",
          right,
          top,
          transform: "translateY(-50%)",
          minWidth: 0,
          px: 0.75,
          py: 0,
          typography: "s1",
          color: "text.secondary",
          whiteSpace: "nowrap",
          "& .MuiButton-startIcon": { mr: 0.5 },
        }}
      >
        {counted ? `All changes (${inside.length})` : "All changes"}
      </Button>
      <Popover
        open={open}
        anchorEl={anchor}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        slotProps={{
          paper: {
            role: "dialog",
            "aria-labelledby": titleId,
            sx: { width: 340, p: 1 },
          },
        }}
      >
        <Box sx={{ px: 1, pt: 0.5, pb: 0.5 }}>
          <Typography
            id={titleId}
            variant="m3"
            component="div"
            sx={{ fontWeight: 600 }}
          >
            {days ? `All changes · Last ${ALL_CHANGES_DAYS} days` : listName}
          </Typography>
          {days && (
            <Typography
              variant="s3"
              component="div"
              data-testid="why-all-changes-days"
              sx={{
                color: "text.tertiary",
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {days}
            </Typography>
          )}
          <PartialNote
            parts={partial}
            short={short}
            unread={unread}
            data-testid="why-all-changes-partial"
          />
        </Box>
        <Box sx={{ maxHeight: 360, overflowY: "auto" }}>
          <Box component="ul" aria-label={listName} sx={{ m: 0, p: 0 }}>
            {rowsOf(inside)}
          </Box>
          {outside.length > 0 && (
            <>
              <Typography
                variant="s3"
                component="div"
                sx={{ px: 1, pt: 1, pb: 0.25, color: "text.tertiary" }}
              >
                {OUTSIDE_DAYS}
              </Typography>
              <Box component="ul" aria-label={OUTSIDE_DAYS} sx={{ m: 0, p: 0 }}>
                {rowsOf(outside)}
              </Box>
            </>
          )}
        </Box>
      </Popover>
    </>
  );
});

AllChangesButton.propTypes = {
  /** projectChanges(result, events), or allChanges(result). */
  changes: PropTypes.array.isRequired,
  /** How far in from the row's right end it ends (px). */
  right: PropTypes.number,
  /** How far down the row its centre is (px). */
  top: PropTypes.number,
  /** The two weeks' days ("Nov 18 – Dec 1") when it lists them. */
  days: PropTypes.string,
  /**
   * False while the two weeks are read, and when they could not be: the
   * button gives no count.
   */
  counted: PropTypes.bool,
  /** The parts of a lane the two weeks were read without ("Speech"). */
  partial: PropTypes.arrayOf(PropTypes.string),
  /** Whether the two weeks could not be read, and the lanes that failed. */
  short: PropTypes.bool,
  unread: PropTypes.arrayOf(PropTypes.string),
  /** (eventId) opens the change's row on the page. */
  onOpenRow: PropTypes.func.isRequired,
};

/**
 * How far in from the row's right end the plot ends (px), once the chart
 * reports the plot and its whole box (`outer`); 0 until then. The row spans
 * the chart's whole box, which runs wider than the plot.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function plotRightGap(plot) {
  const sizes = [plot?.outer, plot?.left, plot?.width];
  if (!sizes.every(isFiniteNumber)) return 0;
  return Math.max(0, plot.outer - plot.left - plot.width);
}

export default function ChangeMarkers({
  result,
  from,
  to,
  plot = null,
  recent = null,
  onOpenRow = null,
}) {
  const rowRef = useRef(null);
  const buttonRef = useRef(null);
  // "All changes (N)" ends where the plot ends, not past it.
  const right = plotRightGap(plot);
  // How far from the row's left a label may run, so it stays clear of "All
  // changes (N)"; null until the row and the button have a width.
  const [limit, setLimit] = useState(null);
  // Measured after every render, as any of them can change the row's or
  // the button's width; the limit is set only when it moved.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useLayoutEffect(() => {
    const row = rowRef.current?.offsetWidth ?? 0;
    const button = buttonRef.current?.offsetWidth ?? 0;
    const next =
      row > 0 && button > 0 ? row - right - button - BUTTON_GAP : null;
    if (next !== limit) setLimit(next);
  });
  const markers = changeMarkers(result, { from, to, width: plot?.width });
  if (!markers.length) return null;
  // The project's two weeks once read, the same list on every page; until
  // then, or when it cannot be read, the run's own changes.
  const listed = projectChanges(result, recent?.events);
  const changes = listed ?? allChanges(result);
  const days = listed ? windowText(recent?.range) : "";
  // The two weeks could not all be read, so the run's own changes are not
  // all there were.
  const short = !listed && Boolean(recent?.short);
  // While the two weeks are read the run's own count would change under
  // the reader's eyes (6, then 7), so the button gives no count yet.
  const counted = Boolean(listed) || !(recent?.loading || short);
  // A change's row opens, scrolls into view and takes the focus when the
  // page can (`onOpenRow`); else it scrolls into view.
  const openRow = (eventId) => {
    if (onOpenRow) onOpenRow(eventId);
    else scrollToRow(causeRowOf(eventId));
  };
  // On a narrow chart "All changes (N)" can take the room of the main dot or
  // of its label: it then goes on a line of its own, under the dots'.
  const beside = plot ? placeLabels(markers, { ...plot, limit }) : [];
  const under = limit !== null && beside.some((marker) => marker.cut);
  const rowHeight = under ? 2 * ROW_H : ROW_H;
  // Each dot's place (`x`) and its label's widest as CSS lengths from the
  // row's left edge.
  const shown = plot
    ? (under ? placeLabels(markers, plot) : beside).map((marker) => ({
        ...marker,
        x: `${marker.x}px`,
        maxWidth: `${marker.maxWidth}px`,
      }))
    : unplaced(markers);
  const main = shown.find((marker) => marker.main);
  const open = (marker) => {
    const shownRow = marker.events.find((event) => causeRowOf(event.id));
    if (shownRow) openRow(shownRow.id);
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
              : `calc(100% - ${rowHeight}px)`,
            bottom: rowHeight - (CY - R - 1),
            borderLeft: "1px dashed",
            borderColor: "text.secondary",
            pointerEvents: "none",
          }}
        />
      )}
      <Box
        ref={rowRef}
        role="group"
        aria-label="Changes near the start"
        data-testid="why-change-markers"
        sx={{ position: "relative", height: rowHeight }}
      >
        {shown.map((marker) => {
          const { onLeft } = marker;
          const ink = marker.main ? "text.primary" : "text.tertiary";
          // A shared dot is named for the change it is filled for: the
          // cause's time and state, not the first change's.
          const first =
            marker.events.find((event) => event.state === STATE_WORD.cause) ??
            marker.events[0];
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
                  lineHeight: "16px",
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
        {changes.length > 0 && (
          <AllChangesButton
            ref={buttonRef}
            changes={changes}
            right={right}
            top={under ? CY + ROW_H : CY}
            days={days}
            counted={counted}
            partial={listed ? recent?.partial : []}
            short={short}
            unread={recent?.unread}
            onOpenRow={openRow}
          />
        )}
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
   * `bottom` is its lower edge from the box's top, and `outer` the whole
   * box's width. The row goes right under the chart, both inside one
   * positioned box, so the dashed line can reach the plot.
   */
  plot: PropTypes.shape({
    left: PropTypes.number,
    width: PropTypes.number,
    bottom: PropTypes.number,
    outer: PropTypes.number,
  }),
  /**
   * The project's changes of the last two weeks, `{ events, partial, short,
   * unread, range }` (useRecentChanges), which "All changes (N)" lists; null
   * until read.
   */
  recent: PropTypes.shape({
    events: PropTypes.array,
    partial: PropTypes.arrayOf(PropTypes.string),
    short: PropTypes.bool,
    unread: PropTypes.arrayOf(PropTypes.string),
    range: PropTypes.object,
    loading: PropTypes.bool,
  }),
  /** (eventId) opens a change's row on the page, as the strip does. */
  onOpenRow: PropTypes.func,
};
