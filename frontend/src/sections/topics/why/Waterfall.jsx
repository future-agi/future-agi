import React from "react";
import PropTypes from "prop-types";
import { Box, Link, Stack, Tooltip, Typography } from "@mui/material";
import { causeRowOf } from "./ChangeMarkers";
import {
  LANE_WORD,
  STATE,
  changeDayWindows,
  formatAmount,
  formatLevel,
  formatPart,
  formatPartSize,
  rolloutText,
  stateWord,
  stripSources,
} from "./whyApi";

// The change split by cause, as vertical steps: Before, one bar per
// measured part, what is not explained, and After. Points are bar length,
// and every bar carries its value, rounded as the model says: the cause as
// the headline writes its points, and every printed value adding up, Before
// plus the parts equal to After. One bar carries colour (the cause); the
// others are muted. Under Before and After, the days each side is read
// from; under the cause's label, how far it had rolled out. When the
// unexplained rest is large, its label names the open leads and opens the
// first one's chip. A click on a measured part's bar goes to its row.

const PLOT = 136;
const BAR = 60;

/**
 * One line on what the waterfall shows, for its section title's tooltip:
 * "The 31-point drop, split by cause.", with how to reach a part's row when
 * a part names a change. "" with no model.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function waterfallCaption(model) {
  if (!model) return "";
  const { total, unit, digits } = model;
  const linked = model.columns.some((column) => column.eventIds?.length > 0)
    ? " Click a bar to go to its row."
    : "";
  if (!total) return `The change, split by cause.${linked}`;
  const size =
    unit === "%"
      ? `${formatPartSize(total, digits, false)}-point`
      : formatAmount(total, unit);
  return `The ${size} ${total < 0 ? "drop" : "rise"}, split by cause.${linked}`;
}

// The days under Before and After: the same two stretches the title's delta
// reads its levels from, e.g. "Nov 18–24" and "Nov 25–Dec 1". Nothing when
// the explanation holds no times for them.
function windowsOf(explanation) {
  const windows = explanation ? changeDayWindows(explanation) : null;
  return windows ? { before: windows.before, after: windows.after } : null;
}

// The cause row a part's bar goes to: the first of its changes the page
// shows a row for. The row opens as well as scrolling into view, as a strip
// chip's double-click opens it (`onOpenRow`, with that change's id); with
// no way to open it, the row is only scrolled to.
function openRow(column, onOpenRow) {
  const ids = column.eventIds ?? [];
  const id = ids.find((eventId) => causeRowOf(eventId));
  if (id && onOpenRow) {
    onOpenRow(id);
    return;
  }
  const row = id ? causeRowOf(id) : null;
  row?.scrollIntoView?.({ behavior: "smooth", block: "center" });
}

// How far the change reached, for the rolled-out note's tooltip.
const rolloutTip = (share) =>
  `${Math.round(share * 100)}% this week. How far the change reached, not how much it explains.`;

// The colour of a part that pulls the way of the whole change follows
// whether the change is for the worse; a part pulling the other way gets
// the other colour. Only the head column is coloured.
function barColor(column, delta, worse) {
  if (!column.head) return "text.disabled";
  const sameWay = column.d * delta > 0;
  const bad = worse === null ? null : sameWay ? worse : !worse;
  if (bad === true) return "status.danger.solid";
  if (bad === false) return "status.success.solid";
  return "text.primary";
}

/** Each column's low and high end, on the scale of the metric. */
function spansOf(columns) {
  let run = 0;
  return columns.map((column) => {
    if (column.kind === "anchor") {
      run = column.value;
      return { anchor: true, low: null, high: column.value, end: run };
    }
    const from = run;
    run += column.d;
    return {
      anchor: false,
      low: Math.min(from, run),
      high: Math.max(from, run),
      end: run,
    };
  });
}

const valueText = (column, model) =>
  column.kind === "anchor"
    ? formatLevel(column.shown, model.unit, model.digits, model.fixedLevels)
    : formatPart(column.shown, model.unit, model.partDecimals, true);

/**
 * The lead link's tooltip, as the design writes it: each open source's
 * strip words ("Default model: claude-sonnet-5-5, Dec 12, not checked"),
 * joined by " · ", and "Click to check it." for sources not yet checked.
 * The lane's own name stands in for a source with no words.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function leadTip(leads, result) {
  const sources = stripSources(result);
  const words = leads.lanes.map((lane) => {
    const word = sources.find((source) => source.lane === lane)?.word;
    return word || LANE_WORD[lane] || lane;
  });
  const check = leads.state === STATE.NOT_TESTED ? ". Click to check it." : "";
  return `${words.join(" · ")}${check}`;
}

function LeadLink({ leads, onOpen, result = null }) {
  const words = leads.lanes.map((lane) => LANE_WORD[lane] ?? lane).join(", ");
  const named = stripSources(result)
    .filter((source) => leads.lanes.includes(source.lane))
    .every((source) => source.eventId !== null);
  return (
    <Tooltip title={leadTip(leads, result)} describeChild arrow>
      <Link
        component="button"
        type="button"
        variant="s3"
        underline="hover"
        data-testid="why-waterfall-lead"
        onClick={(event) => onOpen?.(leads.lanes[0], event.currentTarget)}
      >
        {`${stateWord(leads.state, named)}: ${words}`}
      </Link>
    </Tooltip>
  );
}

LeadLink.propTypes = {
  leads: PropTypes.shape({
    state: PropTypes.string.isRequired,
    lanes: PropTypes.arrayOf(PropTypes.string).isRequired,
  }).isRequired,
  onOpen: PropTypes.func,
  /** The explanation's result, for the sources' words. */
  result: PropTypes.object,
};

export default function Waterfall({
  model,
  worse = null,
  onOpenLead,
  onOpenRow,
  explanation = null,
}) {
  const { columns, delta, unit } = model;
  const windows = windowsOf(explanation);
  const windowOf = (column) =>
    column.kind === "anchor" && windows
      ? windows[column.key === "before" ? "before" : "after"]
      : "";
  const spans = spansOf(columns);
  const ends = spans.flatMap((s) => (s.anchor ? [s.high] : [s.low, s.high]));
  const top = Math.max(...ends);
  const bottom = Math.min(...ends);
  const span = top - bottom || 1;
  const hi = top + span * 0.12;
  // The axis is cut below the lowest end, so the steps stay readable.
  const floor = bottom - span * 0.25;
  const lo = unit === "%" ? Math.max(0, floor) : floor;
  const at = (value) => ((value - lo) / (hi - lo)) * 100;
  const summary = columns
    .map((column) => `${column.label} ${valueText(column, model)}`)
    .join(", ");
  return (
    <Box data-testid="why-waterfall" sx={{ overflowX: "auto" }}>
      <Box sx={{ minWidth: columns.length * 88 }}>
        <Stack
          direction="row"
          role="img"
          aria-label={`The change split by cause: ${summary}`}
          sx={{
            height: PLOT,
            mt: 2.5,
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          {columns.map((column, i) => {
            const { anchor, low, high, end } = spans[i];
            const from = anchor ? 0 : at(low);
            const to = at(high);
            // A measured part goes to its row; the row is the keyboard's way
            // there, so the bar itself takes no focus.
            const linked = column.eventIds?.length > 0;
            return (
              <Box
                key={column.key}
                data-kind={column.kind}
                data-head={column.head ? "true" : undefined}
                onClick={linked ? () => openRow(column, onOpenRow) : undefined}
                sx={{
                  flex: 1,
                  position: "relative",
                  minWidth: 0,
                  cursor: linked ? "pointer" : undefined,
                }}
              >
                {/* Continue from the actual running total. A rising step
                  exits at its top and a falling one at its base. */}
                {i < columns.length - 1 && (
                  <Box
                    aria-hidden
                    data-testid="why-waterfall-connector"
                    sx={{
                      position: "absolute",
                      left: `calc(50% + ${BAR / 2}px)`,
                      width: `calc(100% - ${BAR}px)`,
                      bottom: `${at(end)}%`,
                      borderTop: "1px dashed",
                      borderColor: "text.disabled",
                    }}
                  />
                )}
                <Box
                  data-testid="why-waterfall-bar"
                  sx={{
                    position: "absolute",
                    left: "50%",
                    transform: "translateX(-50%)",
                    width: BAR,
                    maxWidth: "70%",
                    bottom: `${from}%`,
                    // At least about 2px, so a tiny part still shows.
                    height: `${Math.max(to - from, 1.5)}%`,
                    bgcolor: barColor(column, delta, worse),
                    borderRadius: "2px",
                    // The anchor bars may start above zero. Mark the
                    // truncated baseline without changing any bar length.
                    ...(anchor &&
                      lo > 0 &&
                      to > 10 && {
                        "&::after": {
                          content: '""',
                          position: "absolute",
                          bottom: 7,
                          width: "100%",
                          height: 2,
                          bgcolor: "background.paper",
                          transform: "rotate(-4deg)",
                        },
                      }),
                  }}
                />
                <Typography
                  variant="s1"
                  data-testid="why-waterfall-value"
                  sx={{
                    position: "absolute",
                    left: 0,
                    right: 0,
                    bottom: `${to}%`,
                    mb: 0.5,
                    textAlign: "center",
                    fontWeight: anchor ? 600 : 500,
                    fontVariantNumeric: "tabular-nums",
                  }}
                >
                  {valueText(column, model)}
                </Typography>
              </Box>
            );
          })}
        </Stack>
        <Stack direction="row" sx={{ mt: 0.75 }}>
          {columns.map((column) => (
            <Stack
              key={column.key}
              alignItems="center"
              sx={{ flex: 1, minWidth: 0, px: 0.5, textAlign: "center" }}
            >
              <Typography
                variant="s1"
                sx={{
                  color:
                    column.kind === "anchor"
                      ? "text.primary"
                      : "text.secondary",
                  fontWeight: column.kind === "anchor" ? 500 : 400,
                  overflowWrap: "anywhere",
                }}
              >
                {column.label}
              </Typography>
              {windowOf(column) && (
                <Typography
                  variant="s3"
                  data-testid="why-waterfall-window"
                  sx={{
                    color: "text.tertiary",
                    fontVariantNumeric: "tabular-nums",
                  }}
                >
                  {windowOf(column)}
                </Typography>
              )}
              {typeof column.rollout === "number" && (
                <Tooltip title={rolloutTip(column.rollout)} describeChild>
                  <Typography
                    variant="s3"
                    tabIndex={0}
                    data-testid="why-waterfall-rollout"
                    sx={{ color: "text.tertiary", width: "fit-content" }}
                  >
                    {rolloutText(column.rollout)}
                  </Typography>
                </Tooltip>
              )}
              {column.leads && (
                <LeadLink
                  leads={column.leads}
                  onOpen={onOpenLead}
                  result={explanation?.result ?? null}
                />
              )}
            </Stack>
          ))}
        </Stack>
      </Box>
    </Box>
  );
}

Waterfall.propTypes = {
  /** waterfallModel(result). */
  model: PropTypes.shape({
    columns: PropTypes.array.isRequired,
    delta: PropTypes.number.isRequired,
    digits: PropTypes.number.isRequired,
    partDecimals: PropTypes.number.isRequired,
    unit: PropTypes.string,
  }).isRequired,
  /** true for a change for the worse, false for the better, null if neither. */
  worse: PropTypes.bool,
  /** (lane, anchorElement) when an open lead is clicked. */
  onOpenLead: PropTypes.func,
  /** (eventId) when a part's bar is clicked: open that change's row. */
  onOpenRow: PropTypes.func,
  /**
   * The saved explanation, for the days under Before and After. Without it
   * the two end columns carry no days.
   */
  explanation: PropTypes.object,
};
