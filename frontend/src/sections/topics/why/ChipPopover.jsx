import React, { useEffect, useId, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import { enqueueSnackbar } from "src/components/snackbar";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import {
  Box,
  Button,
  Chip,
  Link,
  Popover,
  Stack,
  Tooltip,
  Typography,
  useTheme,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import InteractionGrid from "./InteractionGrid";
import LaneDetail from "./LaneDetail";
import { ReleaseNotes, ReleaseTools } from "./ReleaseDetail";
import ToolSpeedProof from "./ToolSpeedProof";
import { laneDetail } from "./markedDetail";
import { connectPage, openInPage } from "./whyEntry";
import {
  LANE_ICON,
  STATE,
  STATE_WORD,
  checkItRequest,
  checkItText,
  checkSameDays,
  comparisonFor,
  compactNames,
  eventById,
  formatAmount,
  formatPart,
  formatValue,
  formatWhen,
  gridIsWhole,
  gridMeasure,
  interactionGridOf,
  isMarkedChange,
  landedAt,
  laneLabelFor,
  lowerIsWorse,
  metricNotComparable,
  onsetTime,
  originText,
  partDigits,
  releaseNotes,
  releaseTools,
  releasedAs,
  templateIdOf,
  timeOf,
  toolProofOf,
  unitOf,
  usePromptVersion,
} from "./whyApi";

// What one chip of the Checked strip stands for, in a 320px popover: the
// change and when it landed, a picture (the two groups side by side when
// they were compared, with the balance check and the grid by the other
// lane when the run kept them, a tool's speed per hour for a tool change,
// otherwise a mini timeline of when it landed against when the number
// started to move), where the data came from, and for a change nobody
// checked yet a "Check it" action.

const DAY_MS = 24 * 60 * 60 * 1000;

// The time span the mini timeline covers: the window the events were read
// over, else the explanation's window, else the series.
function spanOf(explanation) {
  const result = explanation?.result;
  const read = result?.events_window;
  const asked = explanation?.request?.window;
  for (const w of [read, asked]) {
    const start = timeOf(w?.start);
    const end = timeOf(w?.end);
    if (start !== null && end !== null && end > start) return [start, end];
  }
  const series = result?.series?.points;
  const points = (Array.isArray(series) ? series : [])
    .map((p) => timeOf(p?.t))
    .filter((t) => t !== null);
  if (points.length > 1) return [Math.min(...points), Math.max(...points)];
  return null;
}

const W = 280;
const H = 28;

/** 280 × 28: a tick per day, the onset dashed, the change as a diamond. */
function MiniTimeline({ explanation, event }) {
  const theme = useTheme();
  const span = spanOf(explanation);
  if (!span) return null;
  const [start, end] = span;
  const x = (t) => 6 + ((t - start) / (end - start)) * (W - 12);
  const firstDay = Math.ceil(start / DAY_MS) * DAY_MS;
  const ticks = [];
  for (let t = firstDay; t <= end && ticks.length < 62; t += DAY_MS) {
    ticks.push(t);
  }
  // A group comparison has no onset to draw (onsetTime).
  const onset = onsetTime(explanation?.result);
  const at = timeOf(landedAt(event));
  const inside = (t) => t !== null && t >= start && t <= end;
  return (
    <svg
      width={W}
      height={H}
      viewBox={`0 0 ${W} ${H}`}
      role="img"
      aria-label="When it landed, against when the number started to move"
      data-testid="why-mini-timeline"
    >
      <line x1={6} x2={W - 6} y1={18} y2={18} stroke={theme.palette.divider} />
      {ticks.map((t) => (
        <line
          key={t}
          x1={x(t)}
          x2={x(t)}
          y1={15}
          y2={21}
          stroke={theme.palette.text.disabled}
        />
      ))}
      {inside(onset) && (
        <line
          x1={x(onset)}
          x2={x(onset)}
          y1={2}
          y2={26}
          stroke={theme.palette.text.secondary}
          strokeDasharray="2 2"
        />
      )}
      {inside(at) && (
        <path
          d={`M${x(at)},12 l5,6 l-5,6 l-5,-6 Z`}
          fill={theme.palette.text.primary}
        />
      )}
    </svg>
  );
}

MiniTimeline.propTypes = {
  explanation: PropTypes.object,
  event: PropTypes.object,
};

// The other side of a comparison, named for the lane as the design names
// the bars: "Earlier versions" beside a prompt version.
const OTHERS = {
  prompt: "Earlier versions",
  model: "Other models",
  agent: "Earlier releases",
};

const isCount = (n) => typeof n === "number" && Number.isFinite(n);

// One group in the bars' tooltip: "Prompt v2.4: 55% · ±1.9 points · 1,200
// traces", counted in what the measure counts ("sessions" on a topic).
function groupLine(row, unit, noun) {
  return [
    `${row.name}: ${formatValue(row.value, unit)}`,
    isCount(row.ci) ? `±${formatAmount(row.ci, unit)}` : "",
    isCount(row.n) ? `${row.n.toLocaleString("en-US")} ${noun}` : "",
  ]
    .filter(Boolean)
    .join(" · ");
}

// The with bar's colour: the change's own direction when it is known.
function withColor(worse, muted) {
  if (muted) return "text.disabled";
  if (worse === true) return "status.danger.solid";
  if (worse === false) return "status.success.solid";
  return "text.primary";
}

function BarsTip({ rows, unit, noun }) {
  return (
    <Stack gap={0.25} data-testid="why-bars-tip">
      {rows.map((row) => (
        <Typography key={row.key} variant="s3" component="div">
          {groupLine(row, unit, noun)}
        </Typography>
      ))}
      <Typography variant="s3" component="div">
        Both on the same days
      </Typography>
    </Stack>
  );
}

BarsTip.propTypes = {
  rows: PropTypes.array.isRequired,
  unit: PropTypes.string,
  noun: PropTypes.string.isRequired,
};

/**
 * The two groups on the same days, as two bars with their values and,
 * where the run kept them, their likely ranges as ticks. `muted` greys both
 * bars, for a change that was ruled out; otherwise the bar with the change
 * takes the change's colour (`worse`). `compact` names the bars in one word
 * each (compactNames), for a row that already names the change; the full
 * names, the ranges and the counts (in `noun`) are then in the bars'
 * tooltip, which the keyboard reaches too.
 */
export function PairedBars({
  lane,
  label,
  comparison,
  unit,
  muted = false,
  width = W,
  compact = false,
  worse = null,
  noun = "traces",
}) {
  const short = compactNames(lane, label);
  const rows = [
    {
      key: "with",
      name: label,
      short: short.with,
      value: comparison.withValue,
      ci: comparison.withCi,
      n: comparison.withN,
      strong: true,
    },
    {
      key: "without",
      name: OTHERS[lane] ?? "The rest",
      short: short.without,
      value: comparison.withoutValue,
      ci: comparison.withoutCi,
      n: comparison.withoutN,
      strong: false,
    },
  ];
  const top = Math.max(
    ...rows.map((r) => Math.abs(r.value) + (isCount(r.ci) ? r.ci : 0)),
    1e-9,
  );
  const at = (value) => Math.min(100, Math.max(0, (value / top) * 100));
  const bars = (
    <Stack gap={0.5} sx={{ width }}>
      {rows.map((row) => {
        const size = Math.abs(row.value);
        return (
          <Stack key={row.key} direction="row" alignItems="center" gap={1}>
            <Typography
              variant="s3"
              noWrap
              // A ruled-out model's own name needs the wider column; a cause
              // row's bars keep theirs.
              sx={{
                width: compact && !(muted && lane === "model") ? 48 : 96,
                color: "text.secondary",
              }}
            >
              {compact ? row.short : row.name}
            </Typography>
            <Box sx={{ flex: 1, height: 8, position: "relative" }}>
              <Box
                data-testid="why-bar-fill"
                data-tone={row.strong ? withColor(worse, muted) : undefined}
                sx={{
                  height: 1,
                  width: `${at(size)}%`,
                  borderRadius: "4px",
                  bgcolor: row.strong
                    ? withColor(worse, muted)
                    : "text.disabled",
                }}
              />
              {isCount(row.ci) && row.ci > 0 && (
                <Box
                  aria-hidden
                  data-testid="why-bar-range"
                  sx={{
                    position: "absolute",
                    top: 0,
                    bottom: 0,
                    left: `${at(size - row.ci)}%`,
                    width: `${at(size + row.ci) - at(size - row.ci)}%`,
                    borderLeft: "1px solid",
                    borderRight: "1px solid",
                    borderColor: "text.secondary",
                  }}
                >
                  <Box
                    sx={{
                      position: "absolute",
                      top: "50%",
                      left: 0,
                      right: 0,
                      borderTop: "1px solid",
                      borderColor: "text.secondary",
                    }}
                  />
                </Box>
              )}
            </Box>
            <Typography
              variant="s3"
              sx={{
                width: 56,
                textAlign: "right",
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {formatValue(row.value, unit)}
            </Typography>
          </Stack>
        );
      })}
    </Stack>
  );
  if (!compact) return bars;
  return (
    <Tooltip
      title={<BarsTip rows={rows} unit={unit} noun={noun} />}
      describeChild
      arrow
    >
      <Box
        tabIndex={0}
        data-testid="why-paired-bars"
        sx={{
          borderRadius: "4px",
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "border.focus",
            outlineOffset: 2,
          },
        }}
      >
        {bars}
      </Box>
    </Tooltip>
  );
}

PairedBars.propTypes = {
  lane: PropTypes.string,
  label: PropTypes.string,
  comparison: PropTypes.object.isRequired,
  unit: PropTypes.string,
  muted: PropTypes.bool,
  width: PropTypes.number,
  compact: PropTypes.bool,
  /** true for a change for the worse, false for the better, null if neither. */
  worse: PropTypes.bool,
  /** What the counts in the tooltip count: "traces", or "sessions". */
  noun: PropTypes.string,
};

// The design system's focus ring.
const focusRing = {
  "&:focus-visible": {
    outline: "2px solid",
    outlineColor: "border.focus",
    outlineOffset: 2,
  },
};

const UNBALANCED_TIP =
  "The two groups differ in what else they ran on, so the plain gap is not like for like.";
const REWEIGHTED_TIP =
  "Reweighted: the gap inside each day and the same mix of what else ran.";
// When the groups are not alike, the ranges and the odds test this gap.
const REWEIGHTED_TESTED_TIP =
  "Reweighted: the gap inside each day and the same mix of what else ran. The ranges and odds are for this gap.";
const WITHIN_DAY_TIP =
  "The gap inside each day, which the ranges and odds test. The bars are each group's average over all its days.";

// The bars' plain gap hides the tested one when they are this far apart:
// three points of a rate, else this share of the larger group's value.
const HIDDEN_GAP_POINTS = 3;
const HIDDEN_GAP_SHARE = 0.05;

/**
 * The comparison's balance check: "Unbalanced" when the two groups ran on
 * different mixes, and the gap beside the reweighted one when the run kept
 * both, e.g. "Gap −36 · −34 reweighted". For alike groups the gaps show only
 * when they read differently, and the tested gap alone when the bars' plain
 * gap hides it ("Within-day gap: 0 points"). Nothing shows with neither.
 */
export function BalanceNote({ comparison, unit = "" }) {
  const unbalanced = comparison?.balanced === false;
  const effect = comparison?.effect;
  const reweighted = comparison?.reweighted;
  const kept = isCount(effect) && isCount(reweighted);
  const digits = kept
    ? partDigits(Math.max(Math.abs(effect), Math.abs(reweighted)), unit)
    : 0;
  const effectText = kept ? formatPart(effect, unit, digits) : "";
  const reweightedText = kept ? formatPart(reweighted, unit, digits) : "";
  const gaps = kept && (unbalanced || effectText !== reweightedText);
  // The gap the ranges and the odds test, against the bars' plain gap: two
  // groups on different days can read far apart with no gap inside a day.
  // Unalike groups are tested on the reweighted gap only.
  const tested = unbalanced ? reweighted : effect;
  const got = comparison?.withValue;
  const other = comparison?.withoutValue;
  const plain = isCount(got) && isCount(other) ? got - other : null;
  const step =
    unit === "%"
      ? HIDDEN_GAP_POINTS
      : HIDDEN_GAP_SHARE * Math.max(Math.abs(got), Math.abs(other));
  const hidden =
    !gaps &&
    isCount(tested) &&
    plain !== null &&
    Math.abs(plain - tested) > step;
  const testedText = hidden
    ? formatPart(tested, unit, partDigits(tested, unit))
    : "";
  const testedName = unbalanced ? "Reweighted gap" : "Within-day gap";
  const gapText = gaps
    ? `Gap ${effectText} · ${reweightedText} reweighted`
    : hidden
      ? `${testedName}: ${testedText}${unit === "%" ? " points" : ""}`
      : "";
  if (!unbalanced && !gapText) return null;
  let tip = REWEIGHTED_TIP;
  if (unbalanced) tip = REWEIGHTED_TESTED_TIP;
  else if (!gaps) tip = WITHIN_DAY_TIP;
  return (
    <Stack
      direction="row"
      alignItems="center"
      flexWrap="wrap"
      gap={1}
      data-testid="why-balance"
    >
      {unbalanced && (
        <Tooltip title={UNBALANCED_TIP} describeChild arrow>
          <Chip
            size="small"
            variant="outlined"
            color="warning"
            label="Unbalanced"
            tabIndex={0}
            data-testid="why-unbalanced"
            sx={focusRing}
          />
        </Tooltip>
      )}
      {gapText && (
        <Tooltip title={tip} describeChild arrow>
          <Typography
            variant="s3"
            component="span"
            tabIndex={0}
            data-testid="why-reweighted"
            sx={{
              color: "text.secondary",
              fontVariantNumeric: "tabular-nums",
              borderRadius: "4px",
              ...focusRing,
            }}
          >
            {gapText}
          </Typography>
        </Tooltip>
      )}
    </Stack>
  );
}

BalanceNote.propTypes = {
  /** comparisonFor(result, eventId). */
  comparison: PropTypes.shape({
    withValue: PropTypes.number,
    withoutValue: PropTypes.number,
    effect: PropTypes.number,
    reweighted: PropTypes.number,
    balanced: PropTypes.bool,
  }),
  unit: PropTypes.string,
};

const CHECK_IT_TIP = "A same-day check from here is not available yet.";
const CHECK_MARKED_TIP =
  "A change marked by hand is not in the traces, so it can't be compared on the same days.";
const CHECK_METRIC_TIP =
  "This number is not an average of its traces or sessions, so a change can't be compared on the same days.";
const checkItRunTip = (noun) =>
  `Compares ${noun} with this change and without it on the same days.`;

// "Check it" on a change nobody settled: its same-days check, run now, its
// answer shown here and in a toast. On a topic's measure it reads the
// topic's sessions for a prompt version, a model or a release; on a trace
// metric of the whole project, its traces for a prompt version or a model.
// Elsewhere (a saved report's sample, a filtered scope, another lane) it
// stays disabled and says why. `noun` is what the number counts.
function CheckIt({ explanation, event, noun = "traces" }) {
  const body = checkItRequest(explanation, event);
  const [state, setState] = useState({ busy: false, text: "" });
  // False once the popover has closed.
  const mountedRef = useRef(false);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);
  if (!body) {
    return (
      <Box>
        {/* Focusable, so the reason shows from the keyboard too. */}
        <Tooltip
          title={
            isMarkedChange(event)
              ? CHECK_MARKED_TIP
              : metricNotComparable(explanation)
                ? CHECK_METRIC_TIP
                : CHECK_IT_TIP
          }
          arrow
        >
          <span tabIndex={0} data-testid="why-check-it">
            <Button size="small" variant="outlined" disabled>
              Check it
            </Button>
          </span>
        </Tooltip>
      </Box>
    );
  }
  const run = async () => {
    setState({ busy: true, text: "" });
    try {
      const found = await checkSameDays(body);
      if (!mountedRef.current) return;
      const text = checkItText(found, unitOf(explanation?.result), noun);
      setState({ busy: false, text });
      enqueueSnackbar(`Same-day check done. ${text}`, { variant: "success" });
    } catch (err) {
      if (!mountedRef.current) return;
      setState({ busy: false, text: "" });
      enqueueSnackbar(
        actionErrorMessage(err, {
          fallback: "Couldn't run the same-day check.",
        }),
        { variant: "error" },
      );
    }
  };
  return (
    <Stack gap={0.5} alignItems="flex-start" data-testid="why-check-it">
      <Tooltip title={checkItRunTip(noun)} arrow>
        <span>
          <Button
            size="small"
            variant="outlined"
            disabled={state.busy}
            onClick={run}
          >
            Check it
          </Button>
        </span>
      </Tooltip>
      {state.text && (
        <Typography
          variant="s3"
          sx={{ color: "text.secondary" }}
          data-testid="why-check-it-result"
        >
          {state.text}
        </Typography>
      )}
    </Stack>
  );
}

CheckIt.propTypes = {
  explanation: PropTypes.object,
  /** The change the chip stands for, as the snapshot saved it. */
  event: PropTypes.object,
  /** What the number counts: "traces", or a topic's "sessions". */
  noun: PropTypes.string,
};

const linkSx = { typography: "s1", alignSelf: "flex-start" };

// "Open in Prompts" for a prompt version Prompts knows (the change carries
// its id as `ref`): a link to its template once Prompts names it, nothing
// while it is read or when it names none.
function OpenPromptLink({ versionId, onClose }) {
  const version = usePromptVersion(versionId);
  const templateId = templateIdOf(version.data);
  if (!templateId) return null;
  return (
    <Link
      component={RouterLink}
      to={`${paths.dashboard.workbench}/create/${encodeURIComponent(templateId)}`}
      onClick={onClose}
      underline="hover"
      data-testid="why-chip-open-in"
      sx={linkSx}
    >
      Open in Prompts
    </Link>
  );
}

OpenPromptLink.propTypes = {
  versionId: PropTypes.string.isRequired,
  onClose: PropTypes.func,
};

// Where the change itself lives, as the design's "Open in …": a prompt
// version in Prompts, then openInPage. Nothing for a change no page of ours
// holds.
function OpenIn({ event, onClose, projectId = null }) {
  if (event?.kind === "prompt" && typeof event.ref === "string" && event.ref) {
    return <OpenPromptLink versionId={event.ref} onClose={onClose} />;
  }
  // A release's notes, where its marker links them (http(s) only).
  const notes = releaseNotes(event).find((note) => note.href)?.href;
  if (notes) {
    return (
      <Link
        href={notes}
        target="_blank"
        rel="noopener noreferrer"
        underline="hover"
        data-testid="why-chip-open-in"
        sx={linkSx}
      >
        Open release notes
      </Link>
    );
  }
  const page = openInPage(event, projectId);
  if (!page) return null;
  return (
    <Link
      component={RouterLink}
      to={page[0]}
      onClick={onClose}
      underline="hover"
      data-testid="why-chip-open-in"
      sx={linkSx}
    >
      {page[1]}
    </Link>
  );
}

OpenIn.propTypes = {
  event: PropTypes.object,
  onClose: PropTypes.func,
  projectId: PropTypes.string,
};

// Chip states whose change has a row under the waterfall: a cause or part
// cause, or one checked and ruled out.
const ROW_STATES = [STATE.CAUSE, STATE.PARTLY, STATE.NOT_IT, STATE.AFTER];

// A lane with no data source: where to connect it. The agent lane connects
// by marking a release, the rest on their own pages (connectPage).
function Connect({ lane, projectId, onClose, onAddMarker }) {
  if (lane === "agent") {
    if (!onAddMarker) return null;
    return (
      <Button
        size="small"
        color="inherit"
        data-testid="why-chip-connect"
        sx={{ alignSelf: "flex-start" }}
        onClick={() => {
          onClose?.();
          onAddMarker();
        }}
      >
        Mark a release
      </Button>
    );
  }
  const page = connectPage(lane, projectId);
  if (!page) return null;
  return (
    <Link
      component={RouterLink}
      to={page[0]}
      onClick={onClose}
      underline="hover"
      data-testid="why-chip-connect"
      sx={linkSx}
    >
      {page[1]}
    </Link>
  );
}

Connect.propTypes = {
  lane: PropTypes.string.isRequired,
  projectId: PropTypes.string,
  onClose: PropTypes.func,
  onAddMarker: PropTypes.func,
};

export default function ChipPopover({
  anchorEl,
  source,
  explanation,
  onClose,
  onShowRow,
  onAddMarker,
  voice = false,
}) {
  const titleId = useId();
  const result = explanation?.result;
  const open = Boolean(anchorEl && source);
  const event = source ? eventById(result, source.eventId) : null;
  const comparison = source ? comparisonFor(result, source.eventId) : null;
  const compared =
    comparison &&
    [STATE.CAUSE, STATE.PARTLY, STATE.NOT_IT].includes(source?.state);
  // The grid by the other lane, also beside a comparison that settled
  // nothing: it can show why. One that came after keeps to when it landed.
  // A cause or part cause shows its two groups as bars alone, as the
  // design's popover does; the grid is for a change ruled out or not
  // settled, where it shows which axis moves.
  const grid =
    source && [STATE.NOT_IT, STATE.NOT_TESTED].includes(source.state)
      ? interactionGridOf(result, source.eventId)
      : null;
  const unconnected = source?.state === STATE.NOT_CONNECTED;
  // One proof for a change ruled out: a whole grid already holds both
  // groups, so the bars would only repeat it.
  const oneProof = source?.state === STATE.NOT_IT && gridIsWhole(grid);
  const metric = explanation?.request?.metric;
  const noun =
    metric?.type === "topic_measure" ? metric.unit || "sessions" : "traces";
  // A tool change that came after keeps its timeline: when it landed is the
  // proof for that one.
  const toolProof =
    source?.lane === "tool" &&
    !compared &&
    ![STATE.AFTER, STATE.NOT_CONNECTED].includes(source.state)
      ? toolProofOf(result, source.eventId, gridMeasure(explanation))
      : null;
  // A tool change ruled out with nothing to draw still says why.
  const toolReason =
    source?.lane === "tool" && source.state === STATE.NOT_IT && !toolProof
      ? source.reason
      : null;
  // One time per change: the release's when it shipped this version.
  const title = event
    ? [event.label, formatWhen(landedAt(event))].filter(Boolean).join(" · ")
    : source
      ? `${laneLabelFor(source.lane, voice)} · ${STATE_WORD[source.state]}`
      : "";
  const origin = originText(event) || source?.origin || "";
  const released = releasedAs(event);
  return (
    <Popover
      open={open}
      anchorEl={anchorEl}
      onClose={onClose}
      anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
      transformOrigin={{ vertical: "top", horizontal: "left" }}
      slotProps={{
        paper: {
          role: "dialog",
          "aria-labelledby": titleId,
          sx: { width: 320, p: 1.5 },
        },
      }}
    >
      {source && (
        <Stack gap={1} data-testid="why-chip-popover">
          {/* The name and its UTC time wrap, so the time is never cut off. */}
          <Stack direction="row" alignItems="flex-start" gap={0.75}>
            <Iconify
              icon={LANE_ICON[source.lane]}
              width={13}
              sx={{ flexShrink: 0, mt: "2px" }}
            />
            <Typography
              id={titleId}
              variant="m3"
              data-testid="why-chip-title"
              sx={{ overflowWrap: "anywhere", minWidth: 0 }}
            >
              {title}
            </Typography>
          </Stack>
          {/* One change, two records: the version saved in Prompts, and
              the release that shipped it, at its own time. */}
          {released && (
            <Typography
              variant="s3"
              data-testid="why-chip-released"
              sx={{ color: "text.secondary", mt: -0.5 }}
            >
              {released}
            </Typography>
          )}
          {compared && !oneProof ? (
            <>
              <PairedBars
                lane={source.lane}
                label={event?.label || laneLabelFor(source.lane, voice)}
                comparison={comparison}
                unit={unitOf(result)}
              />
              <BalanceNote comparison={comparison} unit={unitOf(result)} />
            </>
          ) : compared ? (
            <BalanceNote comparison={comparison} unit={unitOf(result)} />
          ) : toolProof ? (
            <ToolSpeedProof proof={toolProof} width={136} />
          ) : toolReason ? (
            <Typography
              variant="s1"
              data-testid="why-chip-reason"
              sx={{ color: "text.secondary" }}
            >
              {toolReason}
            </Typography>
          ) : (
            !unconnected && (
              <MiniTimeline explanation={explanation} event={event} />
            )
          )}
          {grid && (
            <InteractionGrid
              grid={grid}
              unit={unitOf(result)}
              lowerWorse={lowerIsWorse(explanation?.request)}
              measure={gridMeasure(explanation)}
              noun={noun}
            />
          )}
          {/* A release: what its marker says it shipped. */}
          <ReleaseNotes notes={releaseNotes(event)} />
          <ReleaseTools tools={releaseTools(event)} />
          {/* A gateway's rule or a knowledge-base document, as marked. */}
          <LaneDetail detail={laneDetail(event)} noun={noun} />
          <Typography variant="s3" sx={{ color: "text.tertiary" }}>
            {unconnected
              ? "No data source is connected for this yet."
              : [source.word, source.lane !== "tool" && source.reason, origin]
                  .filter(Boolean)
                  .join(" · ")}
          </Typography>
          {unconnected && (
            <Connect
              lane={source.lane}
              projectId={
                explanation?.project_id ? String(explanation.project_id) : null
              }
              onClose={onClose}
              onAddMarker={onAddMarker}
            />
          )}
          <OpenIn
            event={event}
            onClose={onClose}
            projectId={
              explanation?.project_id ? String(explanation.project_id) : null
            }
          />
          {/* The keyboard's way to what a double click on the chip does. */}
          {onShowRow && source.eventId && ROW_STATES.includes(source.state) && (
            <Button
              size="small"
              color="inherit"
              data-testid="why-chip-show-row"
              sx={{ alignSelf: "flex-start" }}
              onClick={() => onShowRow(source)}
            >
              Show its row
            </Button>
          )}
          {source.state === STATE.NOT_TESTED && (
            <CheckIt explanation={explanation} event={event} noun={noun} />
          )}
        </Stack>
      )}
    </Popover>
  );
}

ChipPopover.propTypes = {
  anchorEl: PropTypes.object,
  source: PropTypes.shape({
    lane: PropTypes.string.isRequired,
    state: PropTypes.string.isRequired,
    word: PropTypes.string,
    /** Why the run ruled the change out, when it saved a reason. */
    reason: PropTypes.string,
    origin: PropTypes.string,
    eventId: PropTypes.string,
  }),
  /** The explanation: `{ request, result }`. */
  explanation: PropTypes.object,
  onClose: PropTypes.func.isRequired,
  /** (source): jump to the change's row under the waterfall. */
  onShowRow: PropTypes.func,
  /** A voice project: its model lane reads "Models & speech". */
  voice: PropTypes.bool,
  /** Opens the drawer to mark a release, the agent lane's way to connect. */
  onAddMarker: PropTypes.func,
};
