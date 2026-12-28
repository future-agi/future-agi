import React, { useState } from "react";
import PropTypes from "prop-types";
import { useLocation, useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  ButtonBase,
  Checkbox,
  IconButton,
  Link,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Skeleton,
  Stack,
  TextField,
  Tooltip,
  Typography,
  useTheme,
} from "@mui/material";
import { alpha } from "@mui/material/styles";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import EnterpriseMark from "src/components/capability-gate/EnterpriseMark";
import { CAPABILITY, useFeatureDenied } from "src/hooks/useCapabilities";
import { paths } from "src/routes/paths";
import { useErrorFeedStore } from "src/pages/dashboard/error-feed/store";
import { seriesColor } from "src/theme/data-colors";
import { copyToClipboard } from "src/utils/copyToClipboard";
import { askLink } from "src/sections/projects/observeHandoff";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import {
  WEEKLY_REVIEW,
  addTopicsWidget,
} from "src/sections/insights-hub/dashboardWidgetApi";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import EvalChangedLink from "src/sections/topics/why/EvalChangedLink";
import {
  useReleaseMarkers,
  utcDay,
} from "src/sections/topics/why/releaseMarkers";
import {
  filteredWhyTip,
  refOpens,
  seeWhyTip,
} from "src/sections/topics/why/whyEntry";
import { panel, titleStyle, TopicChip } from "../TopicAttention";
import { Choice } from "../TopicsScope";
import {
  anchorText,
  compactUsd,
  daySpan,
  shortDay,
  signedChange,
  stepText,
  stepsTakeSides,
  waterfall,
} from "../exploreModel";
import { UNTESTED_CHANGE } from "../measures";
import { topicsKeys } from "../api/topicsKeys";
import { evalsSince } from "../topic/topicPageModel";
import { simulateTip } from "../topic/loop/loopModel";
import { useSimulateReady } from "../topic/loop/useLoopSteps";
import { useLiveRead } from "./liveApi";
import {
  chartMarks,
  marksOnDay,
  marksWords,
  missedRuns,
  releaseStep,
  seriesWindow,
} from "./evalLinesModel";
import {
  CHIP_TIPS,
  DIAGNOSTICS,
  compactCount,
  errorFeedRange,
  featureRequest,
  filterRefusal,
  mayRetry,
} from "./liveModel";

const row = {
  direction: "row",
  alignItems: "center",
  flexWrap: "wrap",
  gap: 1,
};
// Named as the Measure menu names them. The server's own names replace
// these once the view has loaded, so the menu and the answer line agree.
const SIGNALS = [
  { id: "reasked", label: "Re-asked" },
  { id: "corrected", label: "Corrected the agent" },
  { id: "left_mid", label: "Left mid-conversation" },
  { id: "asked_human", label: "Asked for a human" },
];
const MOVED_SHARE =
  "Each bar is one topic's share of the change, from the number before to the number now.";
// How to read each view: the title's tooltip, with its scope and week.
const VIEW_HOW = {
  moved: `${MOVED_SHARE} Red was served worse, green better, grey is more or fewer asking.`,
  trends:
    "One small chart per topic: 14 days of volume, last week in grey and this week in colour. Growing or fading: more or fewer than last week, by 30% or more compared with the other sessions.",
  hurt: "Each row is one group of a topic against the rest of that topic: the bar is the group, the tick everyone else. Only clear gaps are listed.",
  evals: "Each topic: what your eval says against what users got.",
  fixfirst:
    "Topics ranked by what they did not serve: ended unresolved, or escalated with no tool for it. Cumulative adds up from the top.",
  silent:
    "Errors logged on the left, what users did on the right. The dashed lines are the project's averages.",
  spend:
    "Each topic's share of spend against its share of sessions; the darker part was spent on sessions left unresolved.",
};
// What moved for money, time or a score, whose steps are all grey, with a
// compare and with none.
const MOVED_GREY = "Grey: not tested, so it may be chance.";
const movedHow = ({ step_unit: unit, mode }) => {
  if (!unit || stepsTakeSides(unit)) return VIEW_HOW.moved;
  return mode === "pull"
    ? `Each bar is how far one topic pulls the number from the average. ${MOVED_GREY}`
    : `${MOVED_SHARE} ${MOVED_GREY}`;
};
// The topics folded into "+N more": steady, or with too few sessions last
// week to say.
const QUIET_TRENDS = new Set(["steady", "few"]);
// The most attributes one "Who is hit hardest" request may name.
const MAX_ATTRIBUTES = 12;
const CHART_HEIGHT = 168;
const EMPTY = "No qualifying groups in this period.";
const SORTING =
  "Topics are still sorting these sessions. This view fills in when sorting finishes.";
const SORTING_MORE =
  "Topics are still sorting, so these numbers can still change.";
const BRIDGE = "This view needs live Topics.";

// A view that failed to compute answers 200 with state "cannot_draw" and
// nothing else. One that can't draw for a reason (no evals, no cost
// recorded, Topics off) says why in its answer or its note.
const failedView = (data) =>
  data?.state === "cannot_draw" && !data.note && !data.answer?.text;

// "Checked 1 of 7 attributes" reads as a short scan; it is the time limit
// that stopped it. Any other wording is the server's own.
function hurtNote(note, extra) {
  if (!note || !extra?.partial) return note;
  const match = /(\d+)\s+of\s+(\d+)\s+attributes/i.exec(note);
  return match
    ? `Stopped after ${match[1]} of ${match[2]} attributes (time limit)`
    : note;
}

function notesFor(data, view, hasRows) {
  const state = data?.state;
  const note = view === "hurt" ? hurtNote(data?.note, data?.extra) : data?.note;
  if (note) return [note];
  if (hasRows)
    return state === "sorting" && !data?.sorting_note ? [SORTING_MORE] : [];
  // Who is hit hardest's weak answer already says no group is clearly
  // worse; a note would say it again.
  if (view === "hurt" && state === "weak" && data?.answer?.text) return [];
  if (state === "sorting") return [SORTING];
  if (state === "bridge_unavailable") return [BRIDGE];
  // A view that can't draw says why in its answer line.
  if (state === "cannot_draw") return [];
  return [EMPTY];
}

const toneColors = (theme) => ({
  worse: theme.palette.status.danger.solid,
  better: theme.palette.status.success.solid,
  volume: theme.palette.status.neutral.solid,
  neutral: theme.palette.status.neutral.solid,
  anchor: theme.palette.status.neutral.border,
});

const rowStyle = (columns) => ({
  display: "grid",
  gridTemplateColumns: { xs: "minmax(0,1fr) auto", md: columns },
  alignItems: "center",
  width: "100%",
  gap: 1.5,
  borderTop: "1px solid",
  borderColor: "divider",
  py: 1,
  px: 0.75,
  textAlign: "left",
  typography: "s1",
  "&:hover": { bgcolor: "action.hover" },
  "&.Mui-focusVisible": { outline: "2px solid", outlineColor: "border.focus" },
});
// The bar cell takes its own line on a narrow screen.
const trackCell = {
  gridRow: { xs: 2, md: "auto" },
  gridColumn: { xs: "1 / -1", md: "auto" },
  minWidth: 0,
};
// A labelled break between rows: "Top 3 · …", "Other topics".
const rowDivider = {
  borderTop: "1px dashed",
  borderColor: "text.disabled",
  py: 0.5,
  textAlign: "center",
  typography: "s2",
  color: "text.secondary",
};

// Hovering one row (or bar) of a list fades the others a little, so the one
// under the pointer stands out and the others can still be read; focus does
// the same for the keyboard.
const fadeOthers = {
  "& > *": { transition: "opacity 120ms" },
  "&:hover > *:not(:hover), &:focus-within > *:not(:focus-within)": {
    opacity: 0.75,
  },
};
// A topic where handing over is expected: faded, as the design fades it in
// every Explore view, and lifted to full strength under the pointer or in
// focus, as any hovered row is.
const handoffFaded = {
  opacity: 0.45,
  "&:hover, &:focus-within": { opacity: 1 },
};

/**
 * A row's tooltip: what it holds, line by line, and last where a click goes
 * ("Click to open Refund status"). It opens under the row's end, clear of the
 * names and the heading, and lets the pointer through to the row beneath.
 */
function RowTip({ lines, go, children }) {
  const shown = (lines ?? []).filter(Boolean);
  return (
    <Tooltip
      arrow
      describeChild
      disableInteractive
      placement="bottom-end"
      title={
        <Box sx={{ typography: "s1" }}>
          {shown.map((line, i) => (
            <Box key={i} sx={i === 0 ? { fontWeight: 500 } : undefined}>
              {line}
            </Box>
          ))}
          {go && <Box sx={{ mt: 0.5, opacity: 0.8 }}>{go}</Box>}
        </Box>
      }
    >
      {children}
    </Tooltip>
  );
}
RowTip.propTypes = {
  lines: PropTypes.array,
  go: PropTypes.string,
  children: PropTypes.element.isRequired,
};

const openGo = (name) => `Click to open ${name}`;
const pct1 = (value) =>
  Number.isFinite(value) ? `${(value * 100).toFixed(1)}%` : "–";

function Swatch({ color, variant = "box" }) {
  const shape = {
    box: { width: 8, height: 8, borderRadius: "2px", bgcolor: color },
    line: { width: 12, borderTop: "2px solid", borderColor: color },
    dashed: { width: 12, borderTop: "1px dashed", borderColor: color },
    tick: { width: 2, height: 10, borderRadius: "1px", bgcolor: color },
  };
  return <Box component="span" aria-hidden="true" sx={shape[variant]} />;
}
Swatch.propTypes = {
  color: PropTypes.string.isRequired,
  variant: PropTypes.oneOf(["box", "line", "dashed", "tick"]),
};

function Legend({ items }) {
  const shown = items.filter(Boolean);
  if (!shown.length) return null;
  return (
    <Stack direction="row" flexWrap="wrap" gap={1.5} sx={{ mb: 1 }}>
      {shown.map((item) => (
        <Stack
          key={item.label}
          direction="row"
          alignItems="center"
          gap={0.5}
          title={item.tip}
        >
          <Swatch color={item.color} variant={item.variant} />
          <Typography variant="s1" color="text.secondary">
            {item.label}
          </Typography>
        </Stack>
      ))}
    </Stack>
  );
}
Legend.propTypes = {
  items: PropTypes.array.isRequired,
};

function Pill({ tone = "neutral", children }) {
  return (
    <Box
      component="span"
      sx={{
        typography: "s2",
        px: 0.75,
        borderRadius: "4px",
        whiteSpace: "nowrap",
        color: tone === "bad" ? "status.danger.fg" : "text.secondary",
        bgcolor: tone === "bad" ? "status.danger.bg" : "action.hover",
      }}
    >
      {children}
    </Box>
  );
}
Pill.propTypes = {
  tone: PropTypes.oneOf(["bad", "neutral"]),
  children: PropTypes.node,
};

// The column names above a list of rows. Each label is text, or
// {text, align, tip}.
function ColumnHeads({ columns, labels, trailing }) {
  const heads = (
    <Box
      sx={{
        display: { xs: "none", md: "grid" },
        gridTemplateColumns: columns,
        gap: 1.5,
        px: 0.75,
        pb: 0.5,
        typography: "s2",
        color: "text.secondary",
        ...(trailing ? { flex: 1, minWidth: 0 } : {}),
      }}
    >
      {labels.map((label, i) => (
        <Box
          key={i}
          title={label?.tip}
          sx={{ textAlign: label?.align ?? "left" }}
        >
          {label?.text ?? label}
        </Box>
      ))}
    </Box>
  );
  if (!trailing) return heads;
  // Rows with an action column beside their grid: the heads keep the same
  // room, so each head sits over its own column.
  return (
    <Box
      data-testid="column-heads"
      sx={{ display: { xs: "none", md: "flex" }, gap: 1 }}
    >
      {heads}
      <Box aria-hidden="true" sx={trailing} />
    </Box>
  );
}
ColumnHeads.propTypes = {
  columns: PropTypes.string.isRequired,
  labels: PropTypes.array.isRequired,
  // The style of the column the rows keep after their grid (an action).
  trailing: PropTypes.object,
};

function NameCell({ name, detail, chips = [] }) {
  return (
    <Stack direction="row" alignItems="center" gap={0.75} sx={{ minWidth: 0 }}>
      <Typography variant="s1" noWrap title={name} sx={{ flexShrink: 1 }}>
        {name}
      </Typography>
      {detail && (
        <Typography
          variant="s1"
          color="text.secondary"
          noWrap
          title={detail}
          sx={{ flexShrink: 2, minWidth: 0 }}
        >
          · {detail}
        </Typography>
      )}
      {chips.map((id) => (
        <TopicChip key={id} id={id} dense />
      ))}
    </Stack>
  );
}
NameCell.propTypes = {
  name: PropTypes.string,
  detail: PropTypes.string,
  // Chip ids ("new", "no_tool"…); unknown ones draw nothing.
  chips: PropTypes.arrayOf(PropTypes.string),
};

// ---- What moved: a waterfall from one number to the other ---------------

const TONE_WORDS = {
  worse: "worse",
  better: "better",
  volume: "more or fewer asked",
};
const STEP_UNITS = { points: "pp", usd: "$", ms: "ms" };

function movedCaption(model) {
  const unit = STEP_UNITS[model.unit];
  const first = model.columns[0];
  const last = model.columns.at(-1);
  const from = `${first.name} ${anchorText(first.value, model.unit)}`;
  const span =
    last.kind === "end"
      ? `${from} → ${last.name} ${anchorText(last.value, model.unit)}`
      : from;
  const what =
    model.mode === "pull"
      ? "Pull from the average"
      : model.mode === "count"
        ? "Change"
        : "Contribution to the change";
  return `${what}${unit ? ` (${unit})` : ""} · ${span}`;
}

function WaterfallColumn({
  column,
  unit,
  color,
  onClick,
  expanded,
  onWhy,
  tip,
  unfilteredUnits = null,
}) {
  const anchor = column.from === undefined;
  const text = anchor
    ? anchorText(column.value, unit)
    : stepText(column.value, unit);
  const tone = TONE_WORDS[column.tone];
  const cause = column.item?.why?.cause;
  // A topic handed to a person by design is drawn faded and says so.
  const expected = Boolean(column.item?.expected_handoff);
  const content = (
    <>
      <Box
        sx={{
          position: "relative",
          width: "100%",
          height: CHART_HEIGHT,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Box
          sx={{
            position: "absolute",
            left: "14%",
            right: "14%",
            top: `${100 * column.top}%`,
            height: `max(2px, ${100 * column.height}%)`,
            bgcolor: color,
            borderRadius: "2px",
          }}
        />
        {/* A zoomed axis (its floor above 0) breaks the anchors at the
            foot, as the design's bridge does. */}
        {anchor && column.broken && (
          <Box
            component="svg"
            viewBox="0 0 24 6"
            preserveAspectRatio="none"
            aria-hidden
            data-testid="axis-break"
            sx={{
              position: "absolute",
              left: "10%",
              width: "80%",
              bottom: 8,
              height: 6,
              color: "background.paper",
            }}
          >
            <polyline
              points="0,4.5 3,1.5 6,4.5 9,1.5 12,4.5 15,1.5 18,4.5 21,1.5 24,4.5"
              fill="none"
              stroke="currentColor"
              strokeWidth="2"
            />
          </Box>
        )}
        <Typography
          variant="s2"
          color={anchor ? "text.primary" : "text.secondary"}
          sx={{
            position: "absolute",
            left: 0,
            right: 0,
            bottom: `calc(${100 * (1 - column.top)}% + 2px)`,
            textAlign: "center",
            whiteSpace: "nowrap",
            fontWeight: anchor ? 600 : 400,
          }}
        >
          {text}
        </Typography>
      </Box>
      <Typography
        variant="s1"
        sx={{
          mt: 0.75,
          textAlign: "center",
          overflowWrap: "anywhere",
          fontWeight: anchor ? 600 : 400,
        }}
      >
        {column.name}
      </Typography>
      {expected && (
        <Box sx={{ alignSelf: "center", mt: 0.25 }}>
          <TopicChip id="expected_here" dense />
        </Box>
      )}
      {/* A topic first seen this period says so under its name, as a
          release names the cause under a step. */}
      {column.item?.is_new && !cause && (
        <Typography
          variant="s2"
          color="text.secondary"
          sx={{ textAlign: "center" }}
        >
          New
        </Typography>
      )}
      {cause && !onWhy && (
        <Typography
          variant="s2"
          color="text.secondary"
          sx={{ textAlign: "center" }}
        >
          {cause}
        </Typography>
      )}
    </>
  );
  // The steps share the card's whole width, as the design's bridge does. A
  // step handed to a person by design is faded, and lifts when hovered.
  const sx = {
    flex: "1 1 0",
    minWidth: 72,
    display: "flex",
    flexDirection: "column",
    alignItems: "stretch",
    justifyContent: "flex-start",
    p: 0.5,
    borderRadius: "6px",
    ...(expected && handoffFaded),
  };
  const label = `${column.name}: ${text}${tone ? `, ${tone}` : ""}`;
  if (!onClick)
    return (
      <Box aria-label={label} sx={sx}>
        {content}
      </Box>
    );
  // A cause that opens its explanation sits under the step's button.
  const stacked = Boolean(cause && onWhy);
  const plain = (
    <ButtonBase
      onClick={onClick}
      aria-label={label}
      aria-expanded={expanded}
      aria-haspopup={
        column.kind === "start" || column.kind === "end" ? "menu" : undefined
      }
      sx={{
        ...sx,
        ...(stacked && { flex: "0 0 auto", minWidth: 0, maxWidth: "none" }),
        "&:hover": { bgcolor: "action.hover" },
        "&.Mui-focusVisible": {
          outline: "2px solid",
          outlineColor: "border.focus",
        },
      }}
    >
      {content}
    </ButtonBase>
  );
  const button = tip ? (
    <RowTip lines={tip.lines} go={tip.go}>
      {plain}
    </RowTip>
  ) : (
    plain
  );
  if (!stacked) return button;
  // The cause opens its explanation, beside the step's own way to the
  // topic, so it sits under the step rather than inside it.
  return (
    <Box
      sx={{
        flex: "1 1 0",
        minWidth: 72,
        display: "flex",
        flexDirection: "column",
      }}
    >
      {button}
      <Tooltip
        title={
          unfilteredUnits
            ? filteredWhyTip(column.item.why, unfilteredUnits)
            : seeWhyTip(column.item.why)
        }
        arrow
        describeChild
      >
        <Link
          component="button"
          type="button"
          variant="s2"
          color="text.secondary"
          underline="hover"
          onClick={onWhy}
          data-testid="why-moved-cause"
          sx={{ textAlign: "center", alignSelf: "center" }}
        >
          {cause}
        </Link>
      </Tooltip>
    </Box>
  );
}
WaterfallColumn.propTypes = {
  column: PropTypes.object.isRequired,
  unit: PropTypes.string.isRequired,
  color: PropTypes.string.isRequired,
  onClick: PropTypes.func,
  expanded: PropTypes.bool,
  /** Opens the explanation of the step's change, named under it. */
  onWhy: PropTypes.func,
  /** {lines, go}: the column's tooltip. */
  tip: PropTypes.object,
  /** With filters on, the units a saved explanation covers all of. */
  unfilteredUnits: PropTypes.string,
};

// A step opens only when it has a topic behind it ("No problem found" has none).
const stepOpens = (column) =>
  column.kind === "step" && Boolean(column.item?.topic_id);

// A step's tooltip: its change split into how the topic was served and how
// many asked, then where a click goes. With `some`, only some sessions have a
// value of the measure (a vote): the second part is the topic's share of those,
// which is not how many asked.
function stepTip(column, unit, mode, some) {
  const item = column.item ?? {};
  if (column.kind === "others") {
    const names = item.childNames ?? [];
    return {
      lines: [
        `${column.name}: ${stepText(column.value, unit)}`,
        names.length
          ? `${names.slice(0, 6).join(", ")}${names.length > 6 ? "…" : ""}`
          : null,
      ],
      go: column.expandable ? "Click to show each as its own step" : null,
    };
  }
  const parts = item.parts;
  const lines = [`${column.name}: ${stepText(column.value, unit)}`];
  if (mode === "pull")
    lines.push(
      column.value < 0 ? "Pulls the number down" : "Pulls the number up",
    );
  else if (item.is_new) lines.push("A new kind of request");
  // There before, or there is too little before to say: only without a number
  // in the period compared with (null, a count 0), for want of sessions or of
  // a reading of the measure.
  else if (item.before === null || (mode === "count" && item.before === 0))
    lines.push("Nothing to compare with in the period before");
  else if (parts) {
    const fewer = (parts.volume ?? 0) < 0;
    lines.push(`Got worse or better: ${stepText(parts.rate, unit)}`);
    lines.push(
      `${
        some
          ? `${fewer ? "Smaller" : "Larger"} share of the sessions with a value`
          : `${fewer ? "Fewer" : "More"} people asked`
      }: ${stepText(parts.volume, unit)}`,
    );
  }
  if (item.expected_handoff) lines.push("Handing over is expected here");
  return { lines, go: stepOpens(column) ? openGo(column.name) : null };
}

// What the anchor columns compare: clicking one picks another compare.
function ComparePicker({ anchor, side, compares, value, onPick, onClose }) {
  return (
    <Menu
      anchorEl={anchor}
      open={Boolean(anchor)}
      onClose={onClose}
      MenuListProps={{ "aria-label": "Compare with" }}
    >
      <Typography
        variant="s3"
        color="text.secondary"
        component="div"
        sx={{ px: 2, pt: 0.5, pb: 1, maxWidth: 300 }}
      >
        {side === "end"
          ? "The right column is this period. Pick what to compare it with."
          : "The left column is this number. Pick what to compare with."}
      </Typography>
      {compares.map((option) => (
        <MenuItem
          key={option.id}
          selected={option.id === value}
          onClick={() => {
            onClose();
            onPick(option.id);
          }}
        >
          <ListItemText
            primary={option.label}
            secondary={option.count}
            primaryTypographyProps={{ variant: "s1" }}
            secondaryTypographyProps={{ variant: "s3" }}
          />
        </MenuItem>
      ))}
    </Menu>
  );
}
ComparePicker.propTypes = {
  anchor: PropTypes.object,
  side: PropTypes.string,
  compares: PropTypes.array.isRequired,
  value: PropTypes.string,
  onPick: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
};

// With filters on (`filtered`), a step's cause that opens its saved
// explanation says the explanation covers all the `units`.
function MovedView({ data, open, compare, filtered = false, units = null }) {
  const theme = useTheme();
  const [more, setMore] = useState(false);
  const [picker, setPicker] = useState(null);
  const all = data.items ?? [];
  const folded = new Set(
    all.find((item) => item.kind === "others")?.children ?? [],
  );
  const smaller = all.filter(
    (item) => item.topic_id && folded.has(item.topic_id),
  );
  const names = new Map(all.map((item) => [item.topic_id, item.name]));
  // Others opens into its biggest topics' own steps, in the chart.
  const model = waterfall(data.items, data.extra, { expand: more });
  if (!model) return null;
  const colors = toneColors(theme);
  const pull = model.mode === "pull";
  // Counting how often a falls-short topic happens: a step is more or fewer
  // of its sessions, not a better or worse answer.
  const count = model.mode === "count";
  const tones = new Set(model.columns.map((column) => column.tone));
  const toggle = () => setMore(!more);
  // The step folded topics stepped out of, to fold them back.
  const opened = more ? model.columns.filter((c) => folded.has(c.key)) : [];
  return (
    <>
      <Legend
        items={[
          tones.has("worse") && {
            color: colors.worse,
            label: pull ? "Down" : count ? "More" : "Worse",
            tip: pull
              ? "Pulls the number below the average"
              : count
                ? "Happens more"
                : "The topic was served worse",
          },
          tones.has("better") && {
            color: colors.better,
            label: pull ? "Up" : count ? "Less" : "Better",
            tip: pull
              ? "Pulls the number above the average"
              : count
                ? "Happens less"
                : "The topic was served better",
          },
          // A step of more or fewer asking is grey too: one word for them all.
          stepsTakeSides(model.unit)
            ? tones.has("volume") && {
                color: colors.volume,
                label: "Volume",
                tip: "More or fewer people asked about the topic",
              }
            : {
                color: colors.neutral,
                label: "Not tested",
                tip: UNTESTED_CHANGE,
              },
        ]}
      />
      <Typography variant="s1" color="text.secondary" display="block">
        {movedCaption(model)}
      </Typography>
      <Box
        sx={{
          display: "flex",
          gap: 1,
          overflowX: "auto",
          pt: 3,
          pb: 0.5,
          ...fadeOthers,
        }}
      >
        {model.columns.map((column) => {
          const anchorColumn = column.kind === "start" || column.kind === "end";
          const onClick =
            stepOpens(column)
              ? () => open(column.item)
              : column.kind === "others" && smaller.length
                ? toggle
                : anchorColumn && compare
                  ? (event) =>
                      setPicker({
                        anchor: event.currentTarget,
                        side: column.kind,
                      })
                  : undefined;
          // A step whose change is explained, or fits a change by timing,
          // names its cause as a way into the explanation.
          const onWhy =
            column.kind === "step" && refOpens(column.item?.why)
              ? () => open(column.item, "why")
              : undefined;
          const shown = {
            ...column,
            broken: model.broken,
            expandable: column.kind === "others" && smaller.length > 0,
            item:
              column.kind === "others"
                ? {
                    ...column.item,
                    childNames: (column.item?.children ?? [])
                      .filter((id) => !opened.some((c) => c.key === id))
                      .map((id) => names.get(id))
                      .filter(Boolean),
                  }
                : column.item,
          };
          return (
            <WaterfallColumn
              key={column.key}
              column={shown}
              unit={model.unit}
              color={colors[column.tone]}
              onClick={onClick}
              expanded={column.kind === "others" ? more : undefined}
              onWhy={onWhy}
              unfilteredUnits={filtered ? units?.many || "sessions" : null}
              tip={
                anchorColumn
                  ? compare
                    ? {
                        lines: [
                          `${column.name}: ${anchorText(column.value, model.unit)}`,
                        ],
                        go: "Click to pick what to compare with",
                      }
                    : undefined
                  : stepTip(
                      shown,
                      model.unit,
                      model.mode,
                      data.extra?.measured < data.extra?.sessions,
                    )
              }
            />
          );
        })}
      </Box>
      {more && opened.length > 0 && (
        <Button size="small" color="inherit" onClick={toggle}>
          {`Fold the ${opened.length} smaller ${opened.length === 1 ? "change" : "changes"} back`}
        </Button>
      )}
      {compare && (
        <ComparePicker
          anchor={picker?.anchor}
          side={picker?.side}
          compares={compare.options}
          value={compare.value}
          onPick={compare.onPick}
          onClose={() => setPicker(null)}
        />
      )}
    </>
  );
}
MovedView.propTypes = {
  data: PropTypes.object.isRequired,
  open: PropTypes.func.isRequired,
  // {options, value, onPick}: the anchors pick what to compare with.
  compare: PropTypes.object,
  filtered: PropTypes.bool,
  // The project's unit words, {one, many}.
  units: PropTypes.object,
};

// ---- New, growing or fading: one small chart per topic -------------------

const KIND_WORDS = {
  new: "New",
  grow: "Growing",
  fade: "Fading",
  steady: "Steady",
  few: "Too few to judge",
};
// A topic is steady against the others. One whose own count changed by this
// much or more (where the server names what all sessions did) isn't called so
// beside that change.
const OWN_CHANGE = 0.1;

function TrendTile({ item, days, startsAt, now, before, short, onOpen }) {
  const daily = Array.isArray(item.daily) ? item.daily : [];
  const peak = Math.max(1, ...daily);
  const change = item.is_new ? null : item.pct_change;
  const amount = Number.isFinite(change)
    ? `${change < 0 ? "↓" : "↑"} ${Math.round(Math.abs(change) * 100) || "<1"}%`
    : null;
  // An arrow only where the change is one: a steady topic's takes a sign, and
  // of a few sessions the count says more than a percentage ("+300%" of 1).
  const moving = ["grow", "fade"].includes(item.kind);
  let badge = amount && !moving ? signedChange(amount) : amount;
  if (item.kind === "few") badge = `${formatCount(item.last_week)} last week`;
  const changed = item.kind === "steady" && Math.abs(change) >= OWN_CHANGE;
  const kind = changed ? null : KIND_WORDS[item.kind];
  const bar = (n, j, color) => (
    <Box
      key={j}
      title={`${days[j] ? `${daySpan(days, startsAt, j)}: ` : ""}${formatCount(n)}`}
      sx={{
        flex: 1,
        height: n ? `${Math.max(4, (100 * n) / peak)}%` : "1px",
        bgcolor: n ? color : "divider",
        borderRadius: "1.5px",
      }}
    />
  );
  const tile = (
    <ButtonBase
      onClick={onOpen}
      aria-label={`${item.name}: ${formatCount(item.this_week)} this week${badge ? `, ${badge}` : ""}${kind ? `, ${kind}` : ""}`}
      sx={{
        display: "flex",
        flexDirection: "column",
        alignItems: "stretch",
        gap: 0.75,
        p: 1,
        minWidth: 0,
        borderRadius: "6px",
        textAlign: "left",
        "&:hover": { bgcolor: "action.hover" },
        "&.Mui-focusVisible": {
          outline: "2px solid",
          outlineColor: "border.focus",
        },
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        gap={0.75}
        sx={{ minWidth: 0 }}
      >
        <Typography
          variant="s1"
          noWrap
          title={item.name}
          sx={{ flex: 1, minWidth: 0 }}
        >
          {item.name}
        </Typography>
        {item.is_new && <TopicChip id="new" dense />}
      </Stack>
      <Box
        aria-hidden="true"
        sx={{
          display: "flex",
          alignItems: "flex-end",
          gap: "2px",
          height: 44,
        }}
      >
        {daily.slice(0, 7).map((n, j) => bar(n, j, before))}
        <Box
          sx={{
            alignSelf: "stretch",
            borderLeft: "1px dashed",
            borderColor: "text.disabled",
            mx: "1px",
          }}
        />
        {daily.slice(7).map((n, j) => bar(n, j + 7, now))}
      </Box>
      <Stack direction="row" alignItems="center" gap={0.75}>
        <Typography variant="m1" sx={{ fontWeight: 600 }}>
          {formatCount(item.this_week)}
        </Typography>
        {badge && (
          <Pill tone={short && moving && change > 0 ? "bad" : "neutral"}>
            {badge}
          </Pill>
        )}
      </Stack>
    </ButtonBase>
  );
  // Its hover names what it holds and where a click goes.
  return (
    <RowTip
      lines={[
        item.name,
        `${formatCount(item.this_week)} this week${badge ? ` · ${badge}` : ""}`,
        kind,
      ]}
      go={openGo(item.name)}
    >
      {tile}
    </RowTip>
  );
}
TrendTile.propTypes = {
  item: PropTypes.object.isRequired,
  days: PropTypes.array.isRequired,
  // When the first day begins (null: at midnight).
  startsAt: PropTypes.string,
  now: PropTypes.string.isRequired,
  before: PropTypes.string.isRequired,
  short: PropTypes.bool,
  onOpen: PropTypes.func.isRequired,
};

function TrendsView({ data, items, open }) {
  const [all, setAll] = useState(false);
  const short = data.extra?.row_lens === "short";
  const days = data.extra?.days ?? [];
  const moving = short ? "status.danger.solid" : "status.info.solid";
  const calm = "status.info.border";
  const before = "status.neutral.border";
  // Steady topics fold into "+N more · Show all"; what moved leads.
  const moved = items.filter((item) => !QUIET_TRENDS.has(item.kind));
  const steady = items.filter((item) => QUIET_TRENDS.has(item.kind));
  const few = steady.some((item) => item.kind === "few");
  const held = steady.some((item) => item.kind !== "few");
  const shown = all || !moved.length ? items : moved;
  const hidden = items.length - shown.length;
  const rest = [held && "steady", few && "too few to judge"].filter(Boolean);
  return (
    <>
      <Legend
        items={[
          {
            color: moving,
            label: short ? "Rising" : "Growing",
            tip: "This week, on a topic that is new or growing",
          },
          {
            color: calm,
            label: "Steady",
            tip: `This week, on a ${few ? "steady or fading topic, or one too small to judge" : "steady or fading topic"}`,
          },
          { color: before, label: "Before", tip: "Last week" },
        ]}
      />
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: "repeat(auto-fill, minmax(176px, 1fr))",
          gap: 1,
        }}
      >
        {shown.map((item) => (
          <TrendTile
            key={item.topic_id}
            item={item}
            days={days}
            startsAt={data.extra?.starts_at ?? null}
            now={item.kind === "new" || item.kind === "grow" ? moving : calm}
            before={before}
            short={short}
            onOpen={() => open(item)}
          />
        ))}
      </Box>
      {steady.length > 0 && moved.length > 0 && (
        <Stack direction="row" alignItems="center" gap={1} sx={{ mt: 1 }}>
          {hidden > 0 && (
            <Typography variant="s1" color="text.secondary">
              {`+${formatCount(hidden)} more · ${rest.join(" or ")}`}
            </Typography>
          )}
          <Button size="small" color="inherit" onClick={() => setAll(!all)}>
            {all ? "Show what moved" : "Show all"}
          </Button>
        </Stack>
      )}
    </>
  );
}
TrendsView.propTypes = {
  data: PropTypes.object.isRequired,
  items: PropTypes.array.isRequired,
  open: PropTypes.func.isRequired,
};

// ---- Who is hit hardest: each group against the rest of its topic -------

const HURT_COLUMNS = "minmax(200px,1.3fr) minmax(160px,2fr) 56px 56px";
const pickerStyle = {
  border: "1px solid",
  borderColor: "divider",
  borderRadius: "6px",
  minHeight: 28,
  gap: 0.75,
  px: 1,
  typography: "s1",
  "&:hover": { bgcolor: "action.hover" },
  "&.Mui-focusVisible": { outline: "2px solid", outlineColor: "border.focus" },
};
const sameKeys = (a, b) =>
  a.length === b.length && a.every((key) => b.includes(key));
const flip = (list, key) =>
  list.includes(key) ? list.filter((k) => k !== key) : [...list, key];

// An attribute's counts beside its name in the picker, as the property
// picker's rows show them: how many values, and on what share of the
// period's units ("3 values · 84%"). Null when the server sends neither.
function attributeCounts(entry) {
  const distinct = Number(entry?.distinct);
  const coverage = Number(entry?.coverage);
  const parts = [];
  if (Number.isFinite(distinct) && distinct > 0)
    parts.push(
      `${formatCount(distinct)} ${distinct === 1 ? "value" : "values"}`,
    );
  if (entry?.coverage != null && Number.isFinite(coverage))
    parts.push(`${Math.round(coverage * 100)}%`);
  return parts.length ? parts.join(" · ") : null;
}

// Which attributes "Who is hit hardest" compares. The server's default set
// goes back as no list at all, so it is never cut to the request's limit.
function AttributePicker({ catalog, checked, defaults, onApply }) {
  const [anchor, setAnchor] = useState(null);
  const [picked, setPicked] = useState(checked);
  const [text, setText] = useState("");
  const toggle = (key) => setPicked((now) => flip(now, key));
  const isDefault = sameKeys(picked, defaults);
  const tooMany = !isDefault && picked.length > MAX_ATTRIBUTES;
  const apply = () => {
    setAnchor(null);
    onApply(isDefault ? null : picked);
  };
  const wanted = text.trim().toLowerCase();
  const listed = catalog.filter(
    (entry) =>
      !wanted ||
      `${entry.label ?? ""} ${entry.key}`.toLowerCase().includes(wanted),
  );
  return (
    <>
      <ButtonBase
        sx={pickerStyle}
        aria-label={`Attributes: ${checked.length} checked`}
        aria-haspopup="menu"
        aria-expanded={Boolean(anchor)}
        onClick={(event) => {
          setPicked(checked);
          setAnchor(event.currentTarget);
        }}
      >
        <Box component="span" color="text.secondary">
          Attributes:
        </Box>
        <Typography component="span" variant="s1" sx={{ fontWeight: 500 }}>
          {checked.length}
        </Typography>
        <Iconify
          icon="solar:alt-arrow-down-linear"
          width={11}
          sx={{ color: "text.secondary", flexShrink: 0 }}
        />
      </ButtonBase>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        MenuListProps={{
          "aria-label": "Attributes to compare",
          dense: true,
          autoFocusItem: false,
        }}
      >
        <Box sx={{ px: 1.5, pb: 1 }}>
          <TextField
            size="small"
            fullWidth
            autoFocus
            value={text}
            placeholder="Search attributes"
            inputProps={{ "aria-label": "Search attributes" }}
            onChange={(event) => setText(event.target.value)}
            onKeyDown={(event) => {
              if (
                !["Escape", "ArrowDown", "ArrowUp", "Tab"].includes(event.key)
              )
                event.stopPropagation();
            }}
          />
        </Box>
        {listed.map((entry) => {
          const on = picked.includes(entry.key);
          return (
            <MenuItem
              key={entry.key}
              role="menuitemcheckbox"
              aria-checked={on}
              onClick={() => toggle(entry.key)}
            >
              <Checkbox
                size="small"
                checked={on}
                tabIndex={-1}
                disableRipple
                sx={{ p: 0, mr: 1 }}
              />
              <ListItemText primary={entry.label || entry.key} />
              {attributeCounts(entry) && (
                <Typography
                  variant="s2"
                  color="text.secondary"
                  sx={{ ml: 2, whiteSpace: "nowrap" }}
                >
                  {attributeCounts(entry)}
                </Typography>
              )}
            </MenuItem>
          );
        })}
        <Stack
          direction="row"
          alignItems="center"
          gap={1}
          sx={{
            px: 1.5,
            pt: 1,
            mt: 0.5,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <Typography
            variant="s1"
            color={tooMany ? "status.danger.fg" : "text.secondary"}
            sx={{ flex: 1 }}
          >
            {tooMany
              ? `Pick ${MAX_ATTRIBUTES} or fewer`
              : `${picked.length} of ${catalog.length} checked`}
          </Typography>
          <Button
            size="small"
            color="inherit"
            onClick={() => setPicked(defaults)}
          >
            Default
          </Button>
          <Button
            size="small"
            color="inherit"
            onClick={() => setPicked(catalog.map((entry) => entry.key))}
          >
            All
          </Button>
          <Button size="small" color="inherit" onClick={() => setPicked([])}>
            None
          </Button>
          <Button
            size="small"
            variant="contained"
            disabled={!picked.length || tooMany}
            onClick={apply}
          >
            Compare these
          </Button>
        </Stack>
      </Menu>
    </>
  );
}
AttributePicker.propTypes = {
  catalog: PropTypes.array.isRequired,
  checked: PropTypes.array.isRequired,
  defaults: PropTypes.array.isRequired,
  onApply: PropTypes.func.isRequired,
};

// Every topic against every group of the attributes with a gap: the grid
// behind "Show all pairs". Topics with no worse group fold into one line. A
// worse cell is tinted by how much worse (its severity), "All" is a bar,
// and a topic or a cell opens the topic.
const worseCell = (theme, sev) => ({
  bgcolor: alpha(
    theme.palette.status.danger.solid,
    0.12 + 0.4 * Math.min(1, Math.max(0, Number(sev) || 0)),
  ),
  color: "status.danger.fg",
  fontWeight: 600,
});
const cellButton = {
  font: "inherit",
  color: "inherit",
  width: "100%",
  justifyContent: "flex-end",
  "&.Mui-focusVisible": { outline: "2px solid", outlineColor: "border.focus" },
};
function PairsGrid({ grid, open, onCell, linkOf }) {
  const theme = useTheme();
  const ratio = grid.mode === "ratio";
  const columns = grid.columns ?? [];
  // A cell opens its group's sessions in the topic (onCell), else the topic.
  const types = Object.fromEntries(
    (grid.attributes ?? []).map((a) => [
      a.key,
      a.kind === "enum" ? a.type : "number",
    ]),
  );
  const cellSlice = (column) =>
    column.range || column.is_other || column.is_unset
      ? null
      : groupSlice(column.key, column.v, types[column.key]);
  const openCell = (topic, column) =>
    onCell ? onCell(topic, cellSlice(column)) : open(topic);
  // Where a cell's click goes, as the ranked rows say it: its group's
  // sessions when the list can show them, else the topic.
  const cellGo = (topic, column) => {
    const slice = onCell ? cellSlice(column) : null;
    return slice && linkOf?.(topic, slice)
      ? "Click to see these sessions"
      : openGo(topic.name);
  };
  const rows = (grid.rows ?? []).filter((topic) => !topic.quiet);
  if (!columns.length || !rows.length)
    return (
      <Typography variant="s1" color="text.secondary" display="block">
        No group in these topics is clearly worse than the rest of its topic.
      </Typography>
    );
  // How often on falls short: the rate, and how many times as often only
  // where the group is worse.
  const cellText = (cell) => {
    if (!cell || cell.too_few) return "–";
    if (ratio && cell.worse && Number.isFinite(cell.ratio))
      return `${cell.ratio.toFixed(1)}x`;
    return ratio ? pct1(cell.value) : formatPercent(cell.value);
  };
  const cellTip = (topic, column, cell) =>
    !cell || cell.too_few
      ? `${topic.name} · ${column.key_label} · ${column.label}: too few ${cell?.sessions ? `(${formatCount(cell.sessions)})` : ""} to compare`
      : [
          `${topic.name} · ${column.key_label} · ${column.label}`,
          `${ratio ? pct1(cell.value) : formatPercent(cell.value)} vs ${ratio ? pct1(cell.rest_rate) : formatPercent(cell.rest)} for the rest`,
          `${formatCount(cell.sessions)} sessions`,
          cellGo(topic, column),
        ].join(" · ");
  const allTop = Math.max(0.0001, ...rows.map((t) => t.all ?? 0));
  return (
    <Box sx={{ overflowX: "auto", mt: 1 }}>
      <Box
        component="table"
        sx={{
          width: "100%",
          borderCollapse: "collapse",
          typography: "s1",
          "& th, & td": {
            px: 1,
            py: 0.75,
            borderTop: "1px solid",
            borderColor: "divider",
            textAlign: "right",
            whiteSpace: "nowrap",
          },
          "& thead th": { color: "text.secondary", fontWeight: 500 },
          "& tbody th": { fontWeight: 400 },
          "& th:first-of-type": { textAlign: "left" },
        }}
      >
        <thead>
          <tr>
            <th scope="col">Topic</th>
            <th scope="col">All</th>
            {columns.map((column, j) => (
              <th key={j} scope="col">
                {`${column.key_label} · ${column.label}`}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((topic) => (
            <tr key={topic.topic_id}>
              <th scope="row">
                <Link
                  component="button"
                  type="button"
                  variant="s1"
                  color="inherit"
                  underline="hover"
                  onClick={() => open(topic)}
                >
                  {topic.name}
                </Link>
              </th>
              <td>
                <Stack direction="row" alignItems="center" gap={0.75}>
                  <Box
                    aria-hidden="true"
                    sx={{
                      flex: 1,
                      minWidth: 32,
                      height: 8,
                      borderRadius: "2px",
                      bgcolor: "action.hover",
                    }}
                  >
                    <Box
                      sx={{
                        height: 8,
                        borderRadius: "2px",
                        width: `${(100 * (topic.all ?? 0)) / (ratio ? allTop : 1)}%`,
                        bgcolor: "text.disabled",
                      }}
                    />
                  </Box>
                  {ratio ? pct1(topic.all) : formatPercent(topic.all)}
                </Stack>
              </td>
              {(topic.cells ?? []).map((cell, j) => (
                <Box
                  component="td"
                  key={j}
                  sx={cell?.worse ? worseCell(theme, cell.sev) : undefined}
                >
                  <Tooltip title={cellTip(topic, columns[j] ?? {}, cell)} arrow>
                    <ButtonBase
                      sx={cellButton}
                      aria-label={cellTip(topic, columns[j] ?? {}, cell)}
                      onClick={() => openCell(topic, columns[j] ?? {})}
                    >
                      {cellText(cell)}
                    </ButtonBase>
                  </Tooltip>
                </Box>
              ))}
            </tr>
          ))}
        </tbody>
      </Box>
      {grid.quiet_count > 0 && (
        <Typography variant="s1" color="text.secondary" display="block">
          {`${formatCount(grid.quiet_count)} more ${grid.quiet_count === 1 ? "topic" : "topics"}: no big difference`}
        </Typography>
      )}
      {/* A large project's grid is read from a sample, so its counts and
          rates can differ a little from the ranked rows above. */}
      {grid.sampled && (
        <Typography variant="s1" color="text.secondary" display="block">
          {`Estimated from a sample of ${formatCount(GRID_SAMPLE)} ${grid.unit_label?.many ?? "sessions"}: the counts in the grid are the sample's.`}
        </Typography>
      )}
    </Box>
  );
}
// The most units the pairs grid reads (hurt_grid.MAX_FACTS).
const GRID_SAMPLE = 60000;
PairsGrid.propTypes = {
  grid: PropTypes.object.isRequired,
  open: PropTypes.func.isRequired,
  // Opens a cell's group: (topic, slice or null).
  onCell: PropTypes.func,
  // (topic, slice) => the address of the group's sessions, or null.
  linkOf: PropTypes.func,
};

function PairsPanel({ query, open, onCell, linkOf }) {
  if (query.isLoading)
    return <Skeleton aria-label="Loading every pair" height={120} />;
  if (query.isError || failedView(query.data))
    return (
      <Alert
        severity="warning"
        action={<Button onClick={() => query.refetch()}>Retry</Button>}
      >
        Could not compare every pair.
      </Alert>
    );
  const grid = query.data?.extra?.grid;
  if (!grid)
    return (
      <Typography variant="s1" color="text.secondary" display="block">
        No shared grid for these attributes.
      </Typography>
    );
  return <PairsGrid grid={grid} open={open} onCell={onCell} linkOf={linkOf} />;
}
PairsPanel.propTypes = {
  query: PropTypes.object.isRequired,
  open: PropTypes.func.isRequired,
  onCell: PropTypes.func,
  linkOf: PropTypes.func,
};

// The group a row is about: the server's own words ("Prompt v2.4"), else
// the attribute and its value.
const UUID_KEY =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
// The kinds of field a reading keeps among its attributes.
const SLICED_TYPES = new Set(["system", "attribute"]);

// A group as a slice of its topic's sessions ("Prompt version is v2.4"):
// one text value of a reading's attribute or System field. A number range,
// a yes/no, an eval, an annotation, Other or no value can't be opened as one.
function groupSlice(key, value, type) {
  if (typeof key !== "string" || !key || UUID_KEY.test(key)) return null;
  if (type !== undefined && !SLICED_TYPES.has(type)) return null;
  if (typeof value !== "string" || !value || value.startsWith("__"))
    return null;
  if (value === "true" || value === "false") return null;
  return { attrs: { [key]: value } };
}

function groupOf(item) {
  if (item.v_label) return item.v_label;
  const name = item.property?.label || item.property?.key;
  const value = item.v_text ?? item.v;
  if (value == null || value === "") return name ?? "";
  return name ? `${name} · ${value}` : String(value);
}

// The group against the rest of its topic, in points, signed from the rates
// themselves: where lower is better (ended badly, errors) the worse group
// sits above the rest, so its gap reads "+12", not "−12".
function gapPoints(item) {
  const diff =
    Number.isFinite(item.value) && Number.isFinite(item.rest)
      ? item.value - item.rest
      : Number(item.gap ?? 0);
  const points = Math.round(Math.abs(diff) * 100);
  if (!points) return "0";
  return `${diff < 0 ? "−" : "+"}${points}`;
}

// A Who is hit hardest row's hover: the group's sessions and share of its
// topic, the 95% range of its rate and what closing the gap would mean.
function hurtLines(item, short) {
  const n = item.sessions;
  const share =
    Number.isFinite(n) && item.topic_sessions
      ? ` · ${formatPercent(n / item.topic_sessions)} of the topic`
      : "";
  const [lo, hi] = Array.isArray(item.ci95) ? item.ci95 : [];
  const fmt = short ? pct1 : formatPercent;
  return [
    `${item.name} · ${groupOf(item)}`,
    Number.isFinite(n) ? `${formatCount(n)} sessions${share}` : null,
    // The rates below are over these, where only some have a value.
    item.measured < n ? `${formatCount(item.measured)} with a value` : null,
    Number.isFinite(lo) && Number.isFinite(hi)
      ? `95% range: ${fmt(lo)}–${fmt(hi)}`
      : null,
    Number.isFinite(item.about_more) && item.about_more > 0
      ? short
        ? `About ${formatCount(item.about_more)} more than if it hit them as often as the rest`
        : `About ${formatCount(item.about_more)} more not resolved than if it matched the rest`
      : null,
  ];
}

function HurtView({ data, items, open, pairs, explain, sessionsOf, units }) {
  const navigate = useNavigate();
  const short = data.extra?.row_lens === "short";
  const rowLens = data.extra?.row_lens || undefined;
  // A row or cell opens its group's sessions in the topic (Topic is X ·
  // Prompt version is v2.4) when the list can show them; else the topic.
  const groupLink = (topic, slice) =>
    slice ? sessionsOf?.({ ...topic, lens: rowLens }, slice) : null;
  const openGroup = (topic, slice) => {
    const link = groupLink(topic, slice);
    if (link) navigate(link);
    else open(topic);
  };
  const many = units?.many ?? "sessions";
  // A rate sits on a fixed 0-100% scale, so a gap looks as big as it is;
  // how often a group hits a problem is a small share, so it fits the data.
  const shares = items.flatMap((i) => [i.value, i.rest]);
  const top = Math.max(0.0001, ...shares.filter(Number.isFinite));
  const scale = short ? 1.1 * top : 1;
  const at = (value) =>
    `${Math.min(100, (100 * (Number.isFinite(value) ? value : 0)) / scale)}%`;
  const worst = items[0]?.clear ? items[0] : null;
  const arrow = pairs?.open
    ? "solar:alt-arrow-up-linear"
    : "solar:alt-arrow-down-linear";
  return (
    <>
      <Legend
        items={[
          worst && {
            color: "status.danger.solid",
            label: "Worst",
            tip: "The biggest gap",
          },
          {
            color: "text.disabled",
            label: "Group",
            tip: short ? "How often this group hits it" : "This group",
          },
          {
            color: "text.secondary",
            variant: "tick",
            label: "Others",
            tip: short ? "Everyone else" : "The rest of the topic",
          },
        ]}
      />
      <ColumnHeads
        columns={HURT_COLUMNS}
        trailing={explain ? actionColumn : undefined}
        labels={[
          "",
          short ? "How often it happens" : "0–100%",
          "",
          {
            text: short ? "How often" : "Gap",
            align: "right",
            tip: short
              ? "How many times as often as everyone else"
              : "Points above (+) or below (−) the rest of the topic",
          },
        ]}
      />
      <Box sx={fadeOthers}>
        {items.map((item, i) => {
          const group = groupOf(item);
          const value = short ? pct1(item.value) : formatPercent(item.value);
          const rest = short ? pct1(item.rest) : formatPercent(item.rest);
          const gap = short
            ? `${Number(item.ratio ?? 0).toFixed(1)}x`
            : gapPoints(item);
          const marked = item === worst;
          const slice = item.cut
            ? null
            : groupSlice(item.property?.key, item.v, item.property?.type);
          // No count: the list reads its own window, not this card's.
          const go = groupLink(item, slice)
            ? `Click to see these ${many}`
            : openGo(item.name);
          return (
            <Box
              key={`${item.topic_id}-${i}`}
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 1,
                "& .row-action": { opacity: 0 },
                "&:hover .row-action, & .row-action:focus-visible": {
                  opacity: 1,
                },
              }}
            >
              <RowTip lines={hurtLines(item, short)} go={go}>
                <ButtonBase
                  onClick={() => openGroup(item, slice)}
                  aria-label={`${item.name}, ${group}: ${value} vs ${rest} for the rest`}
                  sx={{ ...rowStyle(HURT_COLUMNS), flex: 1, minWidth: 0 }}
                >
                  <NameCell name={item.name} detail={group} />
                  <Box
                    sx={{
                      ...trackCell,
                      position: "relative",
                      height: 16,
                      display: "flex",
                      alignItems: "center",
                    }}
                  >
                    <Box
                      sx={{
                        position: "absolute",
                        left: 0,
                        right: 0,
                        height: 10,
                        borderRadius: "2px",
                        bgcolor: "action.hover",
                      }}
                    />
                    <Box
                      sx={{
                        position: "relative",
                        height: 10,
                        minWidth: 2,
                        width: at(item.value),
                        borderRadius: "2px",
                        bgcolor: marked
                          ? "status.danger.solid"
                          : "text.disabled",
                      }}
                    />
                    <Box
                      title={`Rest of the topic: ${rest}`}
                      sx={{
                        position: "absolute",
                        top: 0,
                        bottom: 0,
                        left: at(item.rest),
                        width: 2,
                        ml: "-1px",
                        borderRadius: "1px",
                        bgcolor: "text.secondary",
                      }}
                    />
                  </Box>
                  <Box sx={{ textAlign: "right", fontWeight: 600 }}>
                    {value}
                  </Box>
                  <Box
                    sx={{
                      textAlign: "right",
                      color: marked ? "status.danger.fg" : "text.secondary",
                      fontWeight: marked ? 600 : 400,
                    }}
                  >
                    {gap}
                  </Box>
                </ButtonBase>
              </RowTip>
              {explain && (
                <Box sx={actionColumn}>
                  {item.topic_id && !item.weak && (
                    <Button
                      size="small"
                      color="inherit"
                      className="row-action"
                      onClick={() => explain(item, group)}
                      aria-label={`Explain in Insights: why is ${item.name} worse on ${group}`}
                      sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
                    >
                      Explain in Insights
                    </Button>
                  )}
                </Box>
              )}
            </Box>
          );
        })}
      </Box>
      {pairs && (
        <Button
          size="small"
          color="inherit"
          onClick={pairs.toggle}
          aria-expanded={pairs.open}
          startIcon={<Iconify icon={arrow} width={13} />}
          sx={{ mt: 1 }}
        >
          {pairs.open ? "Hide all pairs" : "Show all pairs"}
        </Button>
      )}
      {pairs?.open && (
        <PairsPanel
          query={pairs.query}
          open={open}
          onCell={openGroup}
          linkOf={groupLink}
        />
      )}
    </>
  );
}
HurtView.propTypes = {
  data: PropTypes.object.isRequired,
  items: PropTypes.array.isRequired,
  open: PropTypes.func.isRequired,
  pairs: PropTypes.object,
  // Starts a report asking why the topic is worse for the group.
  explain: PropTypes.func,
  // The list of a slice of a topic (Sessions or Trace), or null.
  sessionsOf: PropTypes.func,
  units: PropTypes.object,
};

// ---- What to fix first: topics by sessions lost --------------------------

const FIX_COLUMNS = "minmax(200px,1.3fr) minmax(160px,2fr) 88px";
// Each row's action sits in a column of one width, so every row's grid is
// as wide as the next and the bars and running shares line up.
const actionColumn = {
  width: { xs: "auto", md: 176 },
  flexShrink: 0,
  display: "flex",
  justifyContent: "flex-end",
};
// What a Fix first row's click lists: the sessions that ended unresolved.
// Escalations with no tool count in the row but are not in that list, so
// the hover says how many it lists.
function fixListGo(item, units) {
  const many = units?.many ?? "sessions";
  const escalated = Number(item.no_tool_escalated) || 0;
  if (!escalated) return `Click to see the unresolved ${many}`;
  const ended = Math.max(0, (Number(item.lost) || 0) - escalated);
  return `Click to see the ${formatCount(ended)} that ended unresolved; the ${formatCount(escalated)} escalated with no tool are not in that list`;
}

// The red bar already says a topic got worse, so its chip is left out.
const fixChips = (item) =>
  (item.chips ?? []).filter((id) => id !== "got_worse").slice(0, 2);

// The one action a Fix first row offers, by the kind of fix: Simulate fix
// for a topic that got worse, Copy feature request for one with no tool,
// Ask these sessions for one failing with no error, else Open topic.
function FixAction({ item, open, ask, units }) {
  const id = item.action?.id;
  const silent = id === "ask" || (item.chips ?? []).includes("silent_failure");
  const sx = { flexShrink: 0, whiteSpace: "nowrap" };
  if (silent)
    return ask && item.topic_id ? (
      <AskTopicButton item={item} ask={ask} className="row-action" />
    ) : null;
  // Where no environment can replay the cases yet, the topic's fix plan
  // stands in for Simulate fix (the topic's card leaves the step out).
  if (id === "simulate_fix" && item.simulate_waits)
    return (
      <Tooltip
        title="No environment can replay these sessions yet: opens the topic's fix plan"
        arrow
        describeChild
      >
        <Button
          size="small"
          color="inherit"
          className="row-action"
          onClick={() => open(item, "fix")}
          aria-label={`Fix plan: ${item.name}`}
          sx={sx}
        >
          Fix plan
        </Button>
      </Tooltip>
    );
  // Simulate fix opens the topic's simulate step, as the design's does.
  if (id === "simulate_fix")
    return (
      <Tooltip title={simulateTip(units)} arrow describeChild>
        <Button
          size="small"
          color="inherit"
          className="row-action"
          onClick={() => open(item, "simulate")}
          aria-label={`Simulate fix: ${item.name}`}
          sx={sx}
        >
          Simulate fix
        </Button>
      </Tooltip>
    );
  if (id === "copy_request")
    return (
      <Button
        size="small"
        color="inherit"
        className="row-action"
        onClick={async () => {
          const copied = await copyToClipboard(featureRequest(item));
          enqueueSnackbar(
            copied
              ? `Copied a feature request for ${item.name}`
              : "Could not copy the feature request.",
            { variant: copied ? "success" : "error" },
          );
        }}
        aria-label={`Copy feature request: ${item.name}`}
        sx={sx}
      >
        Copy feature request
      </Button>
    );
  return (
    <Button
      size="small"
      color="inherit"
      className="row-action"
      onClick={() => open(item)}
      aria-label={`Open topic: ${item.name}`}
      sx={sx}
    >
      {item.chips?.includes("new") ? "Open new topic" : "Open topic"}
    </Button>
  );
}
FixAction.propTypes = {
  item: PropTypes.object.isRequired,
  open: PropTypes.func.isRequired,
  ask: PropTypes.func,
  units: PropTypes.object,
};

// What a Fix first row's kind of fix means, for its hover.
const FIX_WHY = {
  new: "First seen in this period",
  no_tool: "Users ask for it, but the agent has no tool that can do it",
  got_worse: "Its measure got worse than in the period before",
  always_low: "Worse than the project average in this period",
  high_volume: "Served about as well as average; it is here because it is big",
};

// One Fix first row: the topic, what it lost and the running share, and
// beside it the one action its kind of fix calls for.
function FixRow({ item, peak, worse, open, ask, sessionsOf, units }) {
  const navigate = useNavigate();
  const kind = (item.chips ?? []).find((id) => FIX_WHY[id]);
  // The row opens the topic's sessions that ended unresolved, when the list
  // can show them; else the topic, at its fix.
  const unresolved = item.topic_id
    ? sessionsOf?.(item, { outcome: "unresolved" })
    : null;
  const go = () => (unresolved ? navigate(unresolved) : open(item, "fix"));
  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 1,
        "& .row-action": { opacity: 0 },
        "&:hover .row-action, & .row-action:focus-visible": { opacity: 1 },
      }}
    >
      <RowTip
        lines={[
          item.name,
          `${formatCount(item.lost)} of ${formatCount(item.sessions)} unresolved${item.no_tool_escalated ? `, ${formatCount(item.no_tool_escalated)} of them escalated with no tool` : ""}`,
          kind ? FIX_WHY[kind] : null,
        ]}
        go={unresolved ? fixListGo(item, units) : openGo(item.name)}
      >
        <ButtonBase
          onClick={go}
          aria-label={`${item.name}: ${formatCount(item.lost)} unresolved, ${formatPercent(item.running_share)} of everything unresolved so far`}
          sx={{ ...rowStyle(FIX_COLUMNS), flex: 1, minWidth: 0 }}
        >
          <NameCell name={item.name} chips={fixChips(item)} />
          <Box
            sx={{
              ...trackCell,
              display: "flex",
              alignItems: "center",
              gap: 0.75,
            }}
          >
            <Box
              sx={{
                display: "flex",
                flexShrink: 0,
                height: 10,
                minWidth: 2,
                width: `${(80 * (item.lost ?? 0)) / peak}%`,
                borderRadius: "2px",
                overflow: "hidden",
              }}
            >
              <Box
                sx={{
                  flex: item.unresolved ?? item.lost ?? 1,
                  bgcolor: worse ? "status.danger.solid" : "border.strong",
                }}
              />
              {item.no_tool_escalated > 0 && (
                <Box
                  sx={{
                    flex: item.no_tool_escalated,
                    bgcolor: "status.neutral.solid",
                  }}
                />
              )}
            </Box>
            <Box component="span" sx={{ whiteSpace: "nowrap" }}>
              {compactCount(item.lost)}
            </Box>
          </Box>
          <Box sx={{ textAlign: "right", color: "text.secondary" }}>
            {formatPercent(item.running_share)}
          </Box>
        </ButtonBase>
      </RowTip>
      <Box sx={actionColumn}>
        <FixAction item={item} open={open} ask={ask} units={units} />
      </Box>
    </Box>
  );
}
FixRow.propTypes = {
  item: PropTypes.object.isRequired,
  peak: PropTypes.number.isRequired,
  worse: PropTypes.bool,
  open: PropTypes.func.isRequired,
  ask: PropTypes.func,
  // The list of a slice of a topic (Sessions or Trace), or null.
  sessionsOf: PropTypes.func,
  units: PropTypes.object,
};

function FixFirstView({ data, items, open, ask, onSort, sessionsOf, units }) {
  const extra = data.extra ?? {};
  const ranked = items.filter((item) => item.ranked !== false);
  const notRanked =
    extra.not_ranked ?? items.filter((item) => item.ranked === false);
  // The unresolved sessions in none of these topics add up in one row, Other,
  // so the shares are of everything unresolved.
  const otherLost = Number(extra.other_lost ?? 0);
  const many = units?.many ?? "sessions";
  const peak = Math.max(1, otherLost, ...ranked.map((item) => item.lost ?? 0));
  const worse = (item) => (item.chips ?? []).includes("got_worse");
  const shown = ranked;
  // The dashed rule sits under the rows the answer adds up: the top 2 on
  // falls short, else the top 3.
  const ruleK = Number(extra.rule_k) > 0 ? Number(extra.rule_k) : 3;
  const ruleShare = extra.rule_share ?? extra.top3_share;
  // The server words both notes; an answer without them gets the same facts.
  const names = notRanked.map((topic) => topic.name).join(", ");
  const notRankedNote =
    extra.not_ranked_note ||
    (names ? `Not ranked: ${names} (handoff expected)` : null);
  return (
    <>
      <Legend
        items={[
          {
            color: "border.strong",
            label: "Unresolved",
            tip: "Ended without what the user came for",
          },
          ranked.some(worse) && {
            color: "status.danger.solid",
            label: "Worse",
            tip: "The topic got worse since the comparison",
          },
          ranked.some((item) => item.no_tool_escalated > 0) && {
            color: "status.neutral.solid",
            label: "Escalated with no tool",
            tip: "Handed to a person because the agent has no tool for it",
          },
        ]}
      />
      {/* The bars' column has no head (explore.js:770): the legend and the
          note under the rows say what they count. */}
      <ColumnHeads
        columns={FIX_COLUMNS}
        trailing={actionColumn}
        labels={[
          "",
          "",
          {
            text: "Cumulative",
            align: "right",
            tip: "Running total: this row and every row above it, as a share of everything unresolved",
          },
        ]}
      />
      <Box sx={fadeOthers}>
        {shown.map((item, i) => (
          <React.Fragment key={item.topic_id}>
            <FixRow
              item={item}
              peak={peak}
              worse={worse(item)}
              open={open}
              ask={ask}
              sessionsOf={sessionsOf}
              units={units}
            />
            {i === ruleK - 1 && shown.length > ruleK && (
              <Box sx={rowDivider}>
                {`Top ${ruleK} · ${formatPercent(ruleShare)} of everything unresolved`}
              </Box>
            )}
          </React.Fragment>
        ))}
        {otherLost > 0 && (
          <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
            <RowTip
              lines={[
                "Other",
                `${formatCount(otherLost)} unresolved ${many} in none of the topics: not like enough to any of them, or in a hidden one`,
              ]}
              go={
                onSort
                  ? "Click to open the Outcome bars by most unresolved"
                  : null
              }
            >
              <ButtonBase
                onClick={onSort}
                disabled={!onSort}
                aria-label={`Other: ${formatCount(otherLost)} unresolved in none of the topics`}
                sx={{ ...rowStyle(FIX_COLUMNS), flex: 1, minWidth: 0 }}
              >
                <NameCell name="Other" />
                <Box
                  sx={{
                    ...trackCell,
                    display: "flex",
                    alignItems: "center",
                    gap: 0.75,
                  }}
                >
                  <Box
                    sx={{
                      flexShrink: 0,
                      height: 10,
                      minWidth: 2,
                      width: `${(80 * otherLost) / peak}%`,
                      borderRadius: "2px",
                      bgcolor: "action.selected",
                      border: "1px dashed",
                      borderColor: "text.disabled",
                    }}
                  />
                  <Box component="span" sx={{ whiteSpace: "nowrap" }}>
                    {compactCount(otherLost)}
                  </Box>
                </Box>
                <Box sx={{ textAlign: "right", color: "text.secondary" }}>
                  100%
                </Box>
              </ButtonBase>
            </RowTip>
            <Box sx={actionColumn} />
          </Box>
        )}
      </Box>
      {extra.lost_note && shown.length > 0 && (
        <Typography
          variant="s1"
          color="text.secondary"
          display="block"
          sx={{ mt: 1 }}
        >
          {extra.lost_note}
        </Typography>
      )}
      {notRankedNote && (
        <Stack direction="row" alignItems="center" gap={0.5} sx={{ mt: 1 }}>
          <Typography variant="s1" color="text.secondary">
            {notRankedNote}
          </Typography>
          <Tooltip
            title="Handing these to a person is expected, so they are not counted as unresolved."
            arrow
          >
            <Box
              component="span"
              tabIndex={0}
              aria-label="Why these are not ranked"
              sx={{ display: "inline-flex", color: "text.secondary" }}
            >
              <Iconify icon="solar:info-circle-linear" width={13} />
            </Box>
          </Tooltip>
        </Stack>
      )}
    </>
  );
}
FixFirstView.propTypes = {
  data: PropTypes.object.isRequired,
  items: PropTypes.array.isRequired,
  open: PropTypes.func.isRequired,
  // Ask these sessions for a topic, or null (filters are applied).
  ask: PropTypes.func,
  // Opens the Outcome bars by most unresolved (the Other row).
  onSort: PropTypes.func,
  sessionsOf: PropTypes.func,
  units: PropTypes.object,
};

// ---- Where the money goes ------------------------------------------------

const SPEND_COLUMNS = "minmax(200px,1.3fr) minmax(160px,2fr) 88px";
const hours = (value) =>
  Number.isFinite(value)
    ? `${value < 10 ? value.toFixed(1) : formatCount(value)} h`
    : "–";

function Total({ label, value, share }) {
  return (
    <Box>
      <Typography variant="s1" color="text.secondary" display="block">
        {label}
      </Typography>
      <Stack direction="row" alignItems="baseline" gap={0.75}>
        <Typography variant="l3" sx={{ fontWeight: 600 }}>
          {value}
        </Typography>
        {share && (
          <Typography variant="s1" color="text.secondary">
            {share}
          </Typography>
        )}
      </Stack>
    </Box>
  );
}
Total.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  share: PropTypes.string,
};

// A Where the money goes row's chips: its overspend ("Costs 3x its
// traffic"), a cheaper model that would do, and the most escalated topic on
// a voice project.
// "2.5x" under 10x, so a ratio of 2.51 never reads as 3x.
const timesText = (ratio) =>
  ratio < 10
    ? `${(Math.floor(ratio * 10) / 10).toFixed(1)}x`
    : `${Math.floor(ratio)}x`;

function spendChips(item, mostEscalated) {
  const chips = [];
  // A topic where handing over is expected is never flagged for its cost.
  if (item.handoff_expected) chips.push({ id: "expected_here" });
  if (item.overspend && Number.isFinite(item.ratio))
    chips.push({
      id: "overspend",
      label:
        item.ratio >= 2
          ? `Costs ${timesText(item.ratio)} its traffic`
          : "Overspend",
    });
  if (item.could_run_cheaper) chips.push({ id: "cheaper" });
  if (mostEscalated && mostEscalated === item.topic_id)
    chips.push({ id: "most_escalated" });
  return chips.slice(0, 2);
}

function SpendView({ data, items, open, units }) {
  const extra = data.extra ?? {};
  const { other } = extra;
  const voice = Boolean(extra.voice);
  const spendOf = (item) => (voice ? item.call_hours : item.spend_usd);
  const unservedOf = (item) =>
    voice ? item.unserved_call_hours : item.unserved_spend_usd;
  const amount = (value) => (voice ? hours(value) : compactUsd(value));
  const peak = Math.max(0.0001, ...items.map((item) => item.spend_share ?? 0));
  const what = voice ? "call time" : "spend";
  const escalated = extra.most_escalated;
  return (
    <>
      <Stack direction="row" gap={4} sx={{ mb: 1.5 }}>
        <Total
          label={voice ? "Call time" : "Spend"}
          value={amount(voice ? extra.call_hours : extra.spend_usd)}
        />
        {Number.isFinite(extra.unresolved_share) && (
          <Total
            label="Unresolved"
            value={
              voice
                ? formatPercent(extra.unresolved_share)
                : compactUsd(extra.unresolved_spend_usd)
            }
            share={voice ? undefined : formatPercent(extra.unresolved_share)}
          />
        )}
        {voice && escalated?.name && (
          <Total
            label="Most escalated"
            value={escalated.name}
            share={
              Number.isFinite(escalated.rate)
                ? `${formatPercent(escalated.rate)} handed to a person`
                : undefined
            }
          />
        )}
      </Stack>
      <Legend
        items={[
          {
            color: "status.info.border",
            label: voice ? "Call time" : "Spend",
          },
          {
            color: "status.info.solid",
            label: "Unresolved",
            tip: `The ${what} on sessions left unresolved`,
          },
          items.some((item) => item.overspend) && {
            color: "status.danger.solid",
            label: "Overspend",
            tip: `A topic's share of ${what} is well above its share of sessions`,
          },
        ]}
      />
      <ColumnHeads
        columns={SPEND_COLUMNS}
        labels={[
          "",
          voice ? "Share of call time" : "Spend share",
          { text: voice ? "Call time" : "Spend", align: "right" },
        ]}
      />
      <Box sx={fadeOthers}>
        {items.map((item) => {
          const spend = spendOf(item) ?? 0;
          const unserved = Math.min(spend, unservedOf(item) ?? 0);
          const chips = spendChips(item, escalated?.topic_id);
          return (
            <RowTip
              key={item.topic_id}
              lines={[
                item.name,
                `${formatPercent(item.spend_share)} of ${what} for ${formatPercent(item.session_share)} of sessions`,
                `${amount(unservedOf(item))} on sessions left unresolved`,
                ...chips.map((chip) => CHIP_TIPS[chip.id] ?? null),
              ]}
              go={openGo(item.name)}
            >
              <ButtonBase
                // Could run cheaper opens the topic's plan at its Cheaper
                // model step (topic.js:1494).
                onClick={() =>
                  open(item, item.could_run_cheaper ? "route" : undefined)
                }
                aria-label={`${item.name}: ${amount(spendOf(item))}, ${formatPercent(item.spend_share)} of ${what} for ${formatPercent(item.session_share)} of sessions`}
                sx={{
                  ...rowStyle(SPEND_COLUMNS),
                  // Handing over is expected here: faded, as the design
                  // fades it in every Explore view.
                  ...(item.handoff_expected && handoffFaded),
                }}
              >
                <Stack
                  direction="row"
                  alignItems="center"
                  gap={0.75}
                  sx={{ minWidth: 0 }}
                >
                  <NameCell name={item.name} />
                  {chips.map((chip) =>
                    chip.label ? (
                      <Pill key={chip.id} tone="bad">
                        {chip.label}
                      </Pill>
                    ) : (
                      <TopicChip key={chip.id} id={chip.id} dense live />
                    ),
                  )}
                </Stack>
                <Box
                  sx={{
                    ...trackCell,
                    display: "flex",
                    alignItems: "center",
                    gap: 0.75,
                  }}
                >
                  <Box
                    sx={{
                      display: "flex",
                      flexShrink: 0,
                      height: 10,
                      minWidth: 2,
                      width: `${(80 * (item.spend_share ?? 0)) / peak}%`,
                      borderRadius: "2px",
                      overflow: "hidden",
                    }}
                  >
                    {/* Red where it costs well past its traffic; the darker
                        part was spent on sessions left unresolved. */}
                    <Box
                      sx={{
                        flex: Math.max(0, spend - unserved),
                        bgcolor: item.overspend
                          ? "status.danger.border"
                          : "status.info.border",
                      }}
                    />
                    <Box
                      sx={{
                        flex: unserved,
                        bgcolor: item.overspend
                          ? "status.danger.solid"
                          : "status.info.solid",
                      }}
                    />
                  </Box>
                  <Box
                    component="span"
                    sx={{ whiteSpace: "nowrap", color: "text.secondary" }}
                  >
                    {formatPercent(item.spend_share)}
                  </Box>
                </Box>
                <Box sx={{ textAlign: "right" }}>{amount(spendOf(item))}</Box>
              </ButtonBase>
            </RowTip>
          );
        })}
      </Box>
      {/* The sessions the rows leave out, so the shares add up. */}
      {other?.sessions > 0 && (
        <Typography
          variant="s1"
          color="text.secondary"
          display="block"
          data-testid="spend-other"
          sx={{ mt: 1 }}
        >
          {`${extra.row_lens === "short" ? "No problem, or in no topic" : "Other"}: ${formatPercent(other.spend_share)} of ${what} for ${formatPercent(other.session_share)} of ${units?.many ?? "sessions"}`}
        </Typography>
      )}
    </>
  );
}
SpendView.propTypes = {
  data: PropTypes.object.isRequired,
  items: PropTypes.array.isRequired,
  open: PropTypes.func.isRequired,
  units: PropTypes.object,
};

// ---- Struggles with no error: errors to the left, the signal to the right

const SILENT_COLUMNS =
  "minmax(180px,1.2fr) minmax(100px,1fr) minmax(140px,1.4fr) 56px";

// An expected hand-off's bar: hatched, so it never reads as a problem.
const hatch = (theme) =>
  `repeating-linear-gradient(135deg, ${theme.palette.text.disabled} 0 2px, ${theme.palette.action.hover} 2px 5px)`;

function SilentView({
  data,
  items,
  open,
  signals,
  ask,
  onLens,
  onSignal,
  lensNames,
  sessionsOf,
  projectId,
  units,
  periodDays,
}) {
  const navigate = useNavigate();
  const extra = data.extra ?? {};
  const many = units?.many ?? "sessions";
  // A grouping by the name the toolbar gives it.
  const lensName = (id) =>
    lensNames?.[id] ??
    (id === "short" ? "Where AI falls short" : "What users want");
  const signal =
    signals.find((option) => option.id === extra.signal)?.label ?? "Signal";
  const average = extra.avg_signal_rate;
  const errorAverage = extra.avg_error_rate;
  const peak = Math.max(
    0.0001,
    Number.isFinite(average) ? average : 0,
    Number.isFinite(errorAverage) ? errorAverage : 0,
    ...items.flatMap((item) => [item.error_rate ?? 0, item.signal_rate ?? 0]),
  );
  const at = (value, room) =>
    `${(room * (Number.isFinite(value) ? value : 0)) / peak}%`;
  const shown = items;
  // Nothing fails quietly on the grouping asked for: the rows come from the
  // other one, or another signal there is worth a look.
  const borrowed = extra.borrowed_from_lens;
  const see = extra.see_topic;
  // The quiet topics lead; the rest go under the server's own heading.
  const divideAt =
    extra.others_label && shown.length > extra.silent_count
      ? extra.silent_count - 1
      : -1;
  return (
    <>
      {borrowed && (
        <Typography
          variant="s1"
          color="text.secondary"
          display="block"
          sx={{ mb: 1 }}
        >
          {`Nothing fails quietly in ${lensName(extra.requested_lens)}, so these rows are from ${lensName(borrowed)}.`}
        </Typography>
      )}
      {see?.topic_id && (
        <Stack direction="row" alignItems="center" gap={0.75} sx={{ mb: 1 }}>
          <Typography variant="s1" color="text.secondary">
            {`${see.name} shows ${formatPercent(see.rate)} ${String(see.signal_label ?? "").toLowerCase()} in ${see.lens_name}.`}
          </Typography>
          {(onLens || onSignal) && (
            <Link
              component="button"
              type="button"
              variant="s1"
              underline="hover"
              onClick={() => {
                // The quiet topic may be under another signal of this
                // grouping, or in the other grouping: switch to both.
                if (see.signal && onSignal) onSignal(see.signal);
                if (see.lens && see.lens !== extra.requested_lens && onLens)
                  onLens(see.lens);
              }}
            >
              {`See ${see.name} →`}
            </Link>
          )}
        </Stack>
      )}
      <Legend
        items={[
          Number.isFinite(average) && {
            color: "text.secondary",
            variant: "dashed",
            label: "Average",
            tip: `${formatPercent(average)} ${signal.toLowerCase()} and ${formatPercent(errorAverage)} with an error across the project`,
          },
        ]}
      />
      <ColumnHeads
        columns={SILENT_COLUMNS}
        trailing={ask ? actionColumn : undefined}
        labels={["", { text: "Errors", align: "right" }, signal, ""]}
      />
      <Box sx={fadeOthers}>
        {shown.map((item, i) => {
          const chip = item.expected
            ? "expected_here"
            : item.silent
              ? "no_errors"
              : null;
          // The signal's own sessions, filtered to the topic and to the
          // behaviour ("Users did: Re-asked"), when the list can open them;
          // else the topic.
          const sessions = item.topic_id
            ? sessionsOf?.(
                { ...item, lens: extra.row_lens || undefined },
                extra.signal ? { signal: extra.signal } : undefined,
              )
            : null;
          // A quiet topic (not one where a handover is expected) can be
          // asked about directly.
          const askable = ask && item.topic_id && !item.expected;
          const cell = {
            minWidth: 0,
            typography: "s1",
            borderRadius: "4px",
            "&.Mui-focusVisible": {
              outline: "2px solid",
              outlineColor: "border.focus",
            },
          };
          // The name and the signal open the topic and its sessions; the
          // errors open Error Feed, where errors are read.
          const row = (
            <Box
              sx={{
                ...rowStyle(SILENT_COLUMNS),
                flex: 1,
                minWidth: 0,
                "&:hover": { bgcolor: "action.hover" },
              }}
            >
              <ButtonBase
                onClick={() => open(item)}
                aria-label={`${item.name}: ${formatPercent(item.signal_rate)} ${signal.toLowerCase()}, ${formatPercent(item.error_rate)} with an error`}
                sx={{
                  ...cell,
                  justifyContent: "flex-start",
                  textAlign: "left",
                }}
              >
                <NameCell name={item.name} chips={chip ? [chip] : []} />
              </ButtonBase>
              <RowTip
                lines={[
                  `${item.name}: ${formatPercent(item.error_rate)} with an error`,
                  Number.isFinite(errorAverage)
                    ? `${formatPercent(errorAverage)} across the project`
                    : null,
                ]}
                go="Click to open Error Feed"
              >
                <ButtonBase
                  onClick={() => {
                    // Error Feed opens on this project, not every project,
                    // over the page's period (its nearest range that holds
                    // it), not its own last 30 days.
                    const feed = useErrorFeedStore.getState();
                    if (projectId) feed.setSelectedProject(projectId);
                    if (Number.isFinite(periodDays))
                      feed.setTimeRange?.(errorFeedRange(periodDays));
                    navigate(paths.dashboard.errorFeed.root);
                  }}
                  aria-label={`${item.name}: ${formatPercent(item.error_rate)} with an error. Open Error Feed`}
                  sx={{
                    ...cell,
                    ...trackCell,
                    position: "relative",
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "flex-end",
                    gap: 0.75,
                  }}
                >
                  <Box
                    component="span"
                    sx={{ whiteSpace: "nowrap", color: "text.secondary" }}
                  >
                    {formatPercent(item.error_rate)}
                  </Box>
                  <Box
                    sx={{
                      flexShrink: 0,
                      height: 10,
                      width: at(item.error_rate, 80),
                      borderRadius: "2px",
                      bgcolor: "border.strong",
                    }}
                  />
                  {Number.isFinite(errorAverage) && (
                    <Box
                      aria-hidden="true"
                      sx={{
                        position: "absolute",
                        top: 0,
                        bottom: 0,
                        right: at(errorAverage, 80),
                        borderLeft: "1px dashed",
                        borderColor: "text.secondary",
                      }}
                    />
                  )}
                </ButtonBase>
              </RowTip>
              <RowTip
                lines={[
                  `${item.name}: ${formatPercent(item.signal_rate)} ${signal.toLowerCase()}`,
                  Number.isFinite(average)
                    ? `${formatPercent(average)} across the project`
                    : null,
                ]}
                go={
                  sessions
                    ? `Click to see the ${item.name} ${many}`
                    : `Click to open ${item.name}`
                }
              >
                <ButtonBase
                  onClick={() => (sessions ? navigate(sessions) : open(item))}
                  aria-label={`${item.name}: ${formatPercent(item.signal_rate)} ${signal.toLowerCase()}. ${sessions ? `Open its ${many}` : "Open the topic"}`}
                  sx={{
                    ...cell,
                    ...trackCell,
                    gridRow: { xs: 3, md: "auto" },
                    position: "relative",
                    height: 18,
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "flex-start",
                    borderLeft: "1px solid",
                    borderColor: "divider",
                    borderRadius: 0,
                  }}
                >
                  <Box
                    sx={{
                      height: 10,
                      width: at(item.signal_rate, 90),
                      borderRadius: "0 2px 2px 0",
                      // Expected here: hatched (its row is faded), never a
                      // problem.
                      ...(item.expected
                        ? { backgroundImage: hatch }
                        : { bgcolor: "status.info.solid" }),
                    }}
                  />
                  {Number.isFinite(average) && (
                    <Box
                      aria-hidden="true"
                      sx={{
                        position: "absolute",
                        top: 0,
                        bottom: 0,
                        left: at(average, 90),
                        borderLeft: "1px dashed",
                        borderColor: "text.secondary",
                      }}
                    />
                  )}
                </ButtonBase>
              </RowTip>
              <Box sx={{ textAlign: "right", fontWeight: 600 }}>
                {formatPercent(item.signal_rate)}
              </Box>
            </Box>
          );
          return (
            <React.Fragment key={item.topic_id}>
              <Box
                data-expected={item.expected ? "true" : undefined}
                sx={{
                  display: "flex",
                  alignItems: "center",
                  gap: 1,
                  ...(item.expected && handoffFaded),
                }}
              >
                {row}
                {ask && (
                  <Box sx={actionColumn}>
                    {askable && <AskTopicButton item={item} ask={ask} />}
                  </Box>
                )}
              </Box>
              {i === divideAt && (
                <Box sx={rowDivider}>{extra.others_label}</Box>
              )}
            </React.Fragment>
          );
        })}
      </Box>
    </>
  );
}
SilentView.propTypes = {
  data: PropTypes.object.isRequired,
  items: PropTypes.array.isRequired,
  open: PropTypes.func.isRequired,
  signals: PropTypes.array.isRequired,
  // Ask these sessions for a topic, or null (filters are applied).
  ask: PropTypes.func,
  // Switches Group by (the "See <topic> →" link to the other grouping).
  onLens: PropTypes.func,
  // Switches the card's Signal (the "See <topic> →" link to another one).
  onSignal: PropTypes.func,
  lensNames: PropTypes.object,
  // (row) => its topic's sessions in Sessions, or null.
  sessionsOf: PropTypes.func,
  projectId: PropTypes.string,
  units: PropTypes.object,
  // The page's period in days: Error Feed opens over it.
  periodDays: PropTypes.number,
};

// ---- Did your evals notice where users lost out? ------------------------

const MISS_TIP =
  "Missed: users are 5+ points below their average here, but the eval moved less than a third as much. A low eval that drops with users is “Both low” instead.";
const EVAL_CHIPS = {
  eval_missed: ["Eval missed this", "bad"],
  both_low: ["Both low", "neutral"],
  handoff_expected: ["Hand-off expected", "neutral"],
};
const EVAL_LINES = {
  eval_missed: "The eval does not check what went wrong here",
  both_low:
    "Both low: users and the eval are both 10+ points below their averages, so the eval sees it",
  handoff_expected:
    "Hand-off expected: handing over to a person is the right outcome here",
};
const evalLine = (item) =>
  EVAL_LINES[item.chip] ?? "The eval moves with users here";

// Unbroken runs of days that pass `keep`, as lists of day indexes.
function dayRuns(series, keep) {
  const out = [];
  let run = [];
  series.forEach((day, i) => {
    if (keep(day)) run.push(i);
    else {
      if (run.length) out.push(run);
      run = [];
    }
  });
  if (run.length) out.push(run);
  return out;
}

// The chart's range in points: whole tens around both lines, 20 at least.
function evalRange(series) {
  const values = series
    .flatMap((day) => [day.outcome, day.eval])
    .filter(Number.isFinite)
    .map((v) => v * 100);
  if (!values.length) return [0, 100];
  const hi = Math.min(100, Math.ceil((Math.max(...values) + 3) / 10) * 10);
  let lo = Math.max(0, Math.floor((Math.min(...values) - 5) / 10) * 10);
  if (hi - lo < 20) lo = Math.max(0, hi - 20);
  return [lo, hi];
}

// A mark's label above the chart: "Prompt v2.4 · Dec 11" for a release,
// "Tone v4 · eval changed" where the eval's own version changed.
const markLabel = (mark) =>
  mark.kind === "eval"
    ? `${mark.name} · eval changed`
    : `${mark.name} · ${utcDay(mark.t)}`;

// The labels' rows above the chart: a label starting within this share of
// the chart's width after the last one in a row goes on the next row.
const LABEL_ROOM = 0.3;
const LABEL_ROW = 16;

function labelRows(marks, span) {
  const rows = [];
  return marks.map((mark) => {
    const left = Math.min(mark.at, span) / span;
    let row = rows.findIndex((last) => left - last >= LABEL_ROOM);
    if (row < 0) row = Math.min(rows.length, 1);
    rows[row] = left;
    return { mark, left, row };
  });
}

/**
 * Users' resolution (solid) against the eval (dashed) day by day, with the
 * pink wedge where the eval missed what users lost, a dashed line at each
 * release and a heavier one where the eval's own version changed (`marks`,
 * from chartMarks). With a release users stepped down on (`step`), the wedge
 * counts only the gap that opened after it. `mini` drops the axes and the
 * labels.
 */
function EvalLines({
  series,
  height,
  label,
  mini = false,
  missed = false,
  muted = false,
  handoff = false,
  marks = [],
  step = null,
}) {
  const theme = useTheme();
  // The day under the pointer (the full chart's hover read-out), or null.
  const [hover, setHover] = useState(null);
  const W = mini ? 160 : 600;
  const [lo, hi] = evalRange(series);
  const span = Math.max(1, series.length - 1);
  const x = (i) => (Math.min(i, span) / span) * W;
  const y = (v) => (1 - (v * 100 - lo) / (hi - lo)) * height;
  const runs = (key) => dayRuns(series, (day) => Number.isFinite(day[key]));
  const path = (key) =>
    runs(key)
      .map((run) =>
        run
          .map((i, k) => `${k ? "L" : "M"}${x(i)},${y(series[i][key])}`)
          .join(""),
      )
      .join("");
  // A day with no reading on either side draws no line, so it gets a dot:
  // under a filter only a few days may have one.
  const users = seriesColor(theme, 0);
  const dots = [
    ["outcome", muted ? alpha(users, 0.4) : users],
    ["eval", theme.palette.text.secondary],
  ].flatMap(([key, stroke]) =>
    runs(key)
      .filter((run) => run.length === 1)
      .map(([i]) => ({ key, i, stroke })),
  );
  const wedges = missed ? missedRuns(series, step) : [];
  const ticks = mini ? [] : [lo, (lo + hi) / 2, hi];
  const labels = mini ? [] : labelRows(marks, span);
  const labelRoom = labels.length
    ? (Math.max(...labels.map((item) => item.row)) + 1) * LABEL_ROW
    : 0;
  const svg = (
    <svg
      width="100%"
      height={height}
      viewBox={`0 0 ${W} ${height}`}
      preserveAspectRatio="none"
      aria-hidden="true"
      style={{ display: "block", overflow: "visible" }}
    >
      {ticks.map((t) => (
        <line
          key={t}
          x1={0}
          x2={W}
          y1={y(t / 100)}
          y2={y(t / 100)}
          stroke={theme.palette.divider}
          strokeDasharray="3 3"
          vectorEffect="non-scaling-stroke"
        />
      ))}
      {mini && (
        <line
          x1={0}
          x2={W}
          y1={height}
          y2={height}
          stroke={theme.palette.divider}
          vectorEffect="non-scaling-stroke"
        />
      )}
      {wedges.map((run) => (
        <path
          key={run[0]}
          data-testid="eval-missed-wedge"
          d={`${run.map((i, k) => `${k ? "L" : "M"}${x(i)},${y(series[i].eval)}`).join("")}${[
            ...run,
          ]
            .reverse()
            .map((i) => `L${x(i)},${y(series[i].outcome)}`)
            .join("")}Z`}
          fill={alpha(theme.palette.status.danger.solid, 0.16)}
        />
      ))}
      {marks.map((mark) => (
        <line
          key={mark.key}
          data-testid={
            mark.kind === "eval" ? "eval-version-line" : "eval-release-line"
          }
          x1={x(mark.at)}
          x2={x(mark.at)}
          y1={0}
          y2={height}
          stroke={
            mark.kind === "eval"
              ? theme.palette.text.tertiary
              : theme.palette.text.disabled
          }
          strokeWidth={mark.kind === "eval" ? 1.5 : 1}
          strokeDasharray={mark.kind === "eval" ? "6 3" : "3 3"}
          vectorEffect="non-scaling-stroke"
        />
      ))}
      <path
        d={path("outcome")}
        fill="none"
        stroke={muted ? alpha(users, 0.4) : users}
        strokeWidth={mini ? 2 : 2.5}
        strokeLinecap="round"
        vectorEffect="non-scaling-stroke"
      />
      <path
        d={path("eval")}
        fill="none"
        stroke={theme.palette.text.secondary}
        strokeWidth={mini ? 1.5 : 2}
        strokeDasharray={mini ? "3 2" : "5 4"}
        strokeLinecap="round"
        opacity={handoff ? 0.45 : 1}
        vectorEffect="non-scaling-stroke"
      />
      {/* A zero-length round-capped stroke draws a round dot whatever the
          chart's stretch. */}
      {dots.map((dot) => (
        <path
          key={`${dot.key}-${dot.i}`}
          data-testid="eval-day-dot"
          d={`M${x(dot.i)},${y(series[dot.i][dot.key])}h0.01`}
          fill="none"
          stroke={dot.stroke}
          strokeWidth={mini ? 4 : 6}
          strokeLinecap="round"
          vectorEffect="non-scaling-stroke"
        />
      ))}
      {!mini && hover !== null && (
        <line
          data-testid="eval-day-guide"
          x1={x(hover)}
          x2={x(hover)}
          y1={0}
          y2={height}
          stroke={theme.palette.text.disabled}
          vectorEffect="non-scaling-stroke"
        />
      )}
    </svg>
  );
  if (mini) return svg;
  const days = series.map((day) => day.date).filter(Boolean);
  const dayMarks = days.length
    ? [days[0], days[Math.floor((days.length - 1) / 2)], days.at(-1)]
    : [];
  // The hover read-out (explore.js:1411-1420), in the theme's tooltip at
  // the pointer: the day, its releases, and users' and the eval's numbers,
  // with a guide line at the day.
  const onMove = (event) => {
    const box = event.currentTarget.getBoundingClientRect();
    if (!box.width) return;
    const at = Math.round(((event.clientX - box.left) / box.width) * span);
    setHover(Math.max(0, Math.min(series.length - 1, at)));
  };
  const day = hover !== null ? series[hover] : null;
  const readout = day ? (
    <Box data-testid="eval-day-readout">
      <Box sx={{ fontWeight: 500 }}>{shortDay(day.date)}</Box>
      {marksOnDay(marks, hover).map((name) => (
        <Box key={name}>{name}</Box>
      ))}
      <Stack direction="row" alignItems="center" gap={0.75}>
        <Swatch color={users} variant="line" />
        {`Resolved ${formatPercent(day.outcome)}`}
      </Stack>
      <Stack direction="row" alignItems="center" gap={0.75}>
        <Swatch color="currentColor" variant="dashed" />
        {`${label ?? "Eval"} ${formatPercent(day.eval)}`}
      </Stack>
    </Box>
  ) : (
    ""
  );
  return (
    <Box sx={{ display: "flex", gap: 1, pt: `${labelRoom}px` }}>
      <Box
        aria-hidden="true"
        sx={{
          position: "relative",
          width: 32,
          flexShrink: 0,
          height,
          typography: "s3",
          color: "text.secondary",
          textAlign: "right",
        }}
      >
        {ticks.map((t) => (
          <Box
            key={t}
            component="span"
            sx={{
              position: "absolute",
              right: 0,
              top: y(t / 100),
              transform: "translateY(-50%)",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {`${Math.round(t)}%`}
          </Box>
        ))}
      </Box>
      <Tooltip
        open={Boolean(day)}
        title={readout}
        followCursor
        disableInteractive
        describeChild
        placement="top"
      >
        <Box
          data-testid="eval-lines-chart"
          onMouseMove={onMove}
          onMouseLeave={() => setHover(null)}
          sx={{ flex: 1, minWidth: 0, position: "relative" }}
        >
          {labels.map(({ mark, left, row }) => (
            <Box
              key={mark.key}
              component="span"
              data-testid="eval-mark-label"
              aria-hidden="true"
              sx={{
                position: "absolute",
                top: -labelRoom + row * LABEL_ROW,
                // A label past the middle ends at its line instead.
                ...(left > 0.5
                  ? { right: `calc(${(1 - left) * 100}% + 4px)` }
                  : { left: `calc(${left * 100}% + 4px)` }),
                typography: "s3",
                lineHeight: `${LABEL_ROW}px`,
                whiteSpace: "nowrap",
                color: mark.kind === "eval" ? "text.primary" : "text.tertiary",
                fontWeight: mark.kind === "eval" ? 500 : 400,
              }}
            >
              {markLabel(mark)}
            </Box>
          ))}
          {svg}
          <Stack
            direction="row"
            justifyContent="space-between"
            aria-hidden="true"
            sx={{ mt: 0.5, typography: "s3", color: "text.secondary" }}
          >
            {dayMarks.map((date, i) => (
              <span key={`${date}-${i}`}>{shortDay(date)}</span>
            ))}
          </Stack>
        </Box>
      </Tooltip>
    </Box>
  );
}
EvalLines.propTypes = {
  // [{date, outcome, eval}]: rates 0–1 or null on a day with no reading.
  series: PropTypes.array.isRequired,
  height: PropTypes.number.isRequired,
  // The eval's name, for each day's hover.
  label: PropTypes.string,
  mini: PropTypes.bool,
  missed: PropTypes.bool,
  muted: PropTypes.bool,
  handoff: PropTypes.bool,
  // The releases and the eval's version change on these days (chartMarks).
  marks: PropTypes.array,
  // The release users stepped down on (releaseStep), or null.
  step: PropTypes.object,
};

function EvalChip({ chip, tip = false }) {
  const known = EVAL_CHIPS[chip];
  if (!known) return null;
  const [text, tone] = known;
  const pill = <Pill tone={tone}>{text}</Pill>;
  if (!tip) return pill;
  return (
    <Tooltip
      title={chip === "eval_missed" ? MISS_TIP : EVAL_LINES[chip]}
      arrow
      describeChild
    >
      <span>{pill}</span>
    </Tooltip>
  );
}
EvalChip.propTypes = {
  chip: PropTypes.string,
  // The chip's own tooltip (off inside a tile, whose tooltip says it).
  tip: PropTypes.bool,
};

const readings = (item) =>
  (item.series ?? []).some(
    (day) => Number.isFinite(day.outcome) || Number.isFinite(day.eval),
  );

/**
 * A topic page's answer ends on the release users stepped down on when the
 * eval missed it: " · since Prompt v2.4". The releases are the ones its
 * chart reads, so the answer and the chart's line agree.
 */
function TopicEvalsSince({ lead, projectId, evalChanged }) {
  const releases = useReleaseMarkers(projectId, seriesWindow(lead?.series), {
    enabled: lead?.chip === "eval_missed",
  });
  const since = evalsSince(lead, releases, evalChanged);
  return since ? ` · since ${since}` : null;
}
TopicEvalsSince.propTypes = {
  lead: PropTypes.object,
  projectId: PropTypes.string,
  evalChanged: PropTypes.object,
};

/**
 * The topic the eval misses most, drawn over 14 days, with the other missed
 * topics as small tiles; topics where the eval tracks users fold into
 * "N more · eval tracks users · Show".
 */
function EvalsView({ data, items, open, projectId }) {
  const theme = useTheme();
  const [all, setAll] = useState(false);
  const extra = data.extra ?? {};
  const label =
    (extra.evals ?? []).find((option) => option.id === extra.eval_id)?.label ??
    items[0]?.eval_label ??
    "Eval";
  const [lead, ...rest] = items;
  // The project's releases over the chart's days, and the eval's own
  // version change, as lines on every chart; the wedge counts only the gap
  // a release users stepped down on opened.
  const releases = useReleaseMarkers(projectId, seriesWindow(lead?.series));
  const marksOf = (item) =>
    chartMarks(item?.series ?? [], releases, extra.eval_changed);
  const leadMarks = marksOf(lead);
  const marksText = marksWords(leadMarks);
  const missed = (item) => item.chip === "eval_missed";
  const shown = all ? rest : rest.filter(missed).slice(0, 4);
  const folded = rest.length - shown.length;
  // One tile keeps its colour: the widest gap left that is not a hand-off.
  const marked = shown.find((item) => item.chip !== "handoff_expected");
  // The lead and every tile name the eval the same way ("Task completion
  // 77%"), never a bare "Eval".
  const numbers = (item) =>
    `Resolved ${formatPercent(item.outcome_rate)} · ${label} ${formatPercent(item.eval_rate)}`;
  const wedge = alpha(theme.palette.status.danger.solid, 0.16);
  return (
    <>
      <Legend
        items={[
          {
            color: seriesColor(theme, 0),
            variant: "line",
            label: "Resolved",
            tip: "Users' resolution rate",
          },
          {
            color: "text.secondary",
            variant: "dashed",
            label: "Eval",
            tip: `Eval: ${label}`,
          },
          items.some(missed) && {
            color: wedge,
            label: "Missed",
            tip: MISS_TIP,
          },
        ]}
      />
      <Stack direction="row" alignItems="center" gap={0.75} flexWrap="wrap">
        <Typography variant="s1" sx={{ fontWeight: 600 }}>
          {lead.name}
        </Typography>
        <EvalChip chip={lead.chip} tip />
        <Typography
          variant="s1"
          color="text.secondary"
          sx={{ ml: "auto", fontVariantNumeric: "tabular-nums" }}
        >
          {numbers(lead)}
        </Typography>
      </Stack>
      <ButtonBase
        onClick={() => open(lead)}
        disabled={!lead.topic_id}
        aria-label={`Open ${lead.name}: ${numbers(lead)}${marksText}`}
        sx={{
          display: "block",
          width: "100%",
          mt: 1,
          textAlign: "left",
          borderRadius: "6px",
          "&.Mui-focusVisible": {
            outline: "2px solid",
            outlineColor: "border.focus",
          },
        }}
      >
        {readings(lead) ? (
          <EvalLines
            series={lead.series}
            height={200}
            label={label}
            missed={missed(lead)}
            handoff={lead.chip === "handoff_expected"}
            marks={leadMarks}
            step={releaseStep(lead.series, leadMarks)}
          />
        ) : (
          <Typography variant="s1" color="text.secondary">
            No daily readings in this window.
          </Typography>
        )}
      </ButtonBase>
      {shown.length > 0 && (
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: "repeat(auto-fill, minmax(176px, 1fr))",
            gap: 1,
            mt: 1.5,
            ...fadeOthers,
          }}
        >
          {shown.map((item) => {
            const on = item === marked;
            const itemMarks = marksOf(item);
            return (
              <RowTip
                key={item.topic_id}
                lines={[item.name, numbers(item), evalLine(item)]}
                go={openGo(item.name)}
              >
                <ButtonBase
                  onClick={() => open(item)}
                  aria-label={`Open ${item.name}: ${numbers(item)}`}
                  data-tone={on ? "marked" : "muted"}
                  sx={{
                    display: "flex",
                    flexDirection: "column",
                    alignItems: "stretch",
                    gap: 0.75,
                    p: 1,
                    minWidth: 0,
                    border: "1px solid",
                    borderColor: "divider",
                    borderRadius: "6px",
                    textAlign: "left",
                    "&:hover": { bgcolor: "action.hover" },
                    "&.Mui-focusVisible": {
                      outline: "2px solid",
                      outlineColor: "border.focus",
                    },
                  }}
                >
                  {/* The chip sits under the name, so the name keeps the
                      tile's width. */}
                  <Stack gap={0.5} alignItems="flex-start" sx={{ minWidth: 0 }}>
                    <Typography
                      variant="s1"
                      noWrap
                      title={item.name}
                      sx={{ maxWidth: "100%" }}
                    >
                      {item.name}
                    </Typography>
                    <EvalChip chip={item.chip} />
                  </Stack>
                  <EvalLines
                    series={item.series ?? []}
                    height={44}
                    label={label}
                    mini
                    missed={on && missed(item)}
                    muted={!on}
                    handoff={item.chip === "handoff_expected"}
                    marks={itemMarks}
                    step={releaseStep(item.series ?? [], itemMarks)}
                  />
                  <Typography
                    variant="s2"
                    color={on ? "text.primary" : "text.secondary"}
                    sx={{ fontVariantNumeric: "tabular-nums" }}
                  >
                    {numbers(item)}
                  </Typography>
                </ButtonBase>
              </RowTip>
            );
          })}
        </Box>
      )}
      {rest.length > 0 && (folded > 0 || all) && (
        <Stack direction="row" alignItems="center" gap={1} sx={{ mt: 1 }}>
          {!all && (
            <Typography variant="s1" color="text.secondary">
              {`${formatCount(folded)} more · eval tracks users`}
            </Typography>
          )}
          <Button size="small" color="inherit" onClick={() => setAll(!all)}>
            {all ? "Show fewer" : "Show"}
          </Button>
        </Stack>
      )}
    </>
  );
}
EvalsView.propTypes = {
  data: PropTypes.object.isRequired,
  items: PropTypes.array.isRequired,
  open: PropTypes.func.isRequired,
  // Whose releases the charts draw.
  projectId: PropTypes.string,
};

// ---- Any view without its own chart -------------------------------------

const ROW_COLUMNS = "minmax(160px,1fr) minmax(160px,2fr) 130px 140px";

// A view the page does not know yet: its topics, with no number of their own.
function rowValue() {
  return [null, "–", ""];
}

function RowsView({ view, items, limit, open }) {
  const theme = useTheme();
  const values = items.map((item) => rowValue(view, item));
  const max = Math.max(0.00001, ...values.map(([n]) => Math.abs(n ?? 0)));
  return items.slice(0, limit).map((item, i) => {
    const [n, value, note] = values[i];
    return (
      <ButtonBase
        key={`${item.topic_id}-${i}`}
        disabled={!item.topic_id}
        onClick={() => open(item)}
        sx={rowStyle(ROW_COLUMNS)}
      >
        <NameCell name={item.name} />
        <Box sx={{ ...trackCell, display: "flex", alignItems: "center" }}>
          <Box
            sx={{
              height: 9,
              width: `${(100 * Math.abs(n ?? 0)) / max}%`,
              borderRadius: "3px",
              bgcolor: seriesColor(theme, 0),
              opacity: 0.72,
            }}
          />
        </Box>
        <Box sx={{ textAlign: "right", fontWeight: 600 }}>{value}</Box>
        <Box sx={{ textAlign: "right", color: "text.secondary" }}>{note}</Box>
      </ButtonBase>
    );
  });
}
RowsView.propTypes = {
  view: PropTypes.string.isRequired,
  items: PropTypes.array.isRequired,
  limit: PropTypes.number.isRequired,
  open: PropTypes.func.isRequired,
};

// The view's name in Ask's "From Explore: …" line.
const VIEW_NAMES = {
  fixfirst: "Fix first",
  silent: "Silent failures",
  evals: "Evals vs users",
};

/**
 * Ask these sessions for one topic: the hub's Ask with a Yes/No question
 * over every session Topics put in the topic in this window, and a way
 * back here. A topic is read by its date range alone, so with filters
 * applied it is not offered (null), rather than asking a wider question.
 */
function useAskTopic(scope, view) {
  const navigate = useNavigate();
  const location = useLocation();
  const client = useQueryClient();
  const filtered = Array.isArray(scope.filters) && scope.filters.length > 0;
  if (filtered) return null;
  return (item) => {
    const config = client.getQueryData(topicsKeys.config(scope.project_id));
    const lens = scope.lens === "short" ? "short" : "want";
    navigate(
      askLink(
        scope.project_id,
        {
          unit: config?.unit === "traces" ? "traces" : "sessions",
          topic: {
            lens,
            topicId: item.topic_id,
            name: item.name,
            total: Number.isFinite(item.sessions) ? item.sessions : null,
          },
          dateOption: "Custom",
          window: [scope.start, scope.end],
          label: item.name,
          source: "Topics",
          questions: [
            {
              question: `Was the request for “${item.name}” resolved?`,
              answerType: "yes_no",
            },
          ],
          writtenFrom: "resolution",
          back: {
            label: "Back to Explore",
            href: `${location.pathname}${location.search}`,
            from: `From Explore: ${VIEW_NAMES[view] || "Topics"}`,
          },
        },
        { target: "hub" },
      ),
    );
  };
}

// A topic row's own "Ask these sessions", beside the row it asks about.
function AskTopicButton({ item, ask, className }) {
  return (
    <Button
      size="small"
      color="inherit"
      className={className}
      onClick={() => ask(item)}
      aria-label={`Ask these sessions: ${item.name}`}
      sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
    >
      Ask these sessions
    </Button>
  );
}
AskTopicButton.propTypes = {
  item: PropTypes.object.isRequired,
  ask: PropTypes.func.isRequired,
  className: PropTypes.string,
};

// Ask these sessions opens the hub's Ask on the topic the gap is widest in,
// with a yes/no question an eval would answer. Create eval opens step 1 of
// that topic's fix plan (its Create eval drawer, the step outlined), as
// the design's "Create eval (for this)" does; with no topic, Evals.
// Ask's hand-off is kept in session storage, where a cohort's filter values
// never go, and dropping them would widen the question to every session in
// the window, so it is offered only with no filters applied.
// `waiting`: the view has not loaded, so the topic to ask about is not known
// yet; Ask waits rather than asking about every session.
function EvalsActions({ scope, lead, open, waiting = false }) {
  const navigate = useNavigate();
  const location = useLocation();
  const client = useQueryClient();
  const denied = useFeatureDenied(CAPABILITY.INSTANT_EVAL);
  const filtered = Array.isArray(scope.filters) && scope.filters.length > 0;
  const askTopic = useAskTopic(scope, "evals");
  const ask = () => {
    if (lead?.topic_id && askTopic) {
      askTopic(lead);
      return;
    }
    const config = client.getQueryData(topicsKeys.config(scope.project_id));
    const seed = {
      unit: config?.unit === "traces" ? "traces" : "sessions",
      filters: [],
      dateOption: "Custom",
      window: [scope.start, scope.end],
      label: `${shortDay(scope.start)} – ${shortDay(scope.end)}`,
      source: "Topics",
      questions: [
        {
          question: "Did the agent resolve what the user asked for?",
          answerType: "yes_no",
        },
      ],
      back: {
        label: "Back to Explore",
        href: `${location.pathname}${location.search}`,
        from: "From Explore: Evals vs users",
      },
    };
    navigate(askLink(scope.project_id, seed, { target: "hub" }));
  };
  return (
    <>
      {!filtered && (
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          startIcon={<Iconify icon="solar:magic-stick-3-linear" width={14} />}
          endIcon={denied ? <EnterpriseMark compact /> : undefined}
          onClick={ask}
          disabled={waiting}
          title={
            lead?.name
              ? `Ask a Yes/No question about every session in ${lead.name}`
              : undefined
          }
        >
          Ask these sessions
        </Button>
      )}
      <Button
        size="small"
        color="inherit"
        startIcon={<Iconify icon="solar:checklist-linear" width={14} />}
        onClick={() =>
          lead?.topic_id && open
            ? open(lead, "eval")
            : navigate(paths.dashboard.evals)
        }
        title={
          lead?.topic_id && open
            ? `Create an eval for ${lead.name}: step 1 of its fix plan`
            : "Opens Evals, where an eval is created for this project"
        }
      >
        Create eval
      </Button>
    </>
  );
}
EvalsActions.propTypes = {
  scope: PropTypes.object.isRequired,
  // The topic the eval misses most, which Ask asks about.
  lead: PropTypes.object,
  // Opens a topic page with an action ("eval": its Create eval step).
  open: PropTypes.func,
  waiting: PropTypes.bool,
};

const VIEWS = {
  moved: MovedView,
  trends: TrendsView,
  hurt: HurtView,
  fixfirst: FixFirstView,
  spend: SpendView,
  silent: SilentView,
  evals: EvalsView,
};

// The card's ⋯ (explore.js:431-435): Add to dashboard puts the view on
// Dashboards › Weekly AI review, drawn there with the same Topics read, as
// the map card's and a topic's Explore fold's buttons do. Picking a tile
// already opens a view full width, so the ⋯ has no Open full width.
function ExploreMore({ view, scope, measureId, title }) {
  const navigate = useNavigate();
  const [anchor, setAnchor] = useState(null);
  const [pending, setPending] = useState(false);
  const add = async () => {
    setAnchor(null);
    if (pending) return;
    setPending(true);
    try {
      const added = await addTopicsWidget({
        view: `explore:${view}`,
        projectId: scope.project_id,
        params: { lens: scope.lens, measure: measureId },
      });
      const where = `Dashboards › ${added?.dashboard_name || WEEKLY_REVIEW}`;
      enqueueSnackbar(
        title ? `Added to ${where}: “${title}”` : `Added to ${where}`,
        {
          variant: "success",
          action: added?.url
            ? () => (
                <Button
                  color="inherit"
                  size="small"
                  onClick={() => navigate(added.url)}
                >
                  Open Dashboards
                </Button>
              )
            : undefined,
        },
      );
    } catch (error) {
      enqueueSnackbar(
        actionErrorMessage(error, {
          fallback: "Couldn't add this view to a dashboard.",
        }),
        { variant: "error" },
      );
    } finally {
      setPending(false);
    }
  };
  return (
    <>
      <Tooltip title="More actions" arrow>
        <IconButton
          size="small"
          aria-label="More actions"
          aria-haspopup="menu"
          aria-expanded={Boolean(anchor)}
          onClick={(event) => setAnchor(event.currentTarget)}
        >
          <Iconify icon="solar:menu-dots-bold" width={14} />
        </IconButton>
      </Tooltip>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        <MenuItem onClick={add} disabled={pending}>
          <ListItemIcon>
            <Iconify icon="solar:add-square-linear" width={14} />
          </ListItemIcon>
          <ListItemText>Add to dashboard</ListItemText>
        </MenuItem>
      </Menu>
    </>
  );
}
ExploreMore.propTypes = {
  view: PropTypes.string.isRequired,
  scope: PropTypes.object.isRequired,
  measureId: PropTypes.string,
  title: PropTypes.string,
};

export default function LiveInsights({
  scope,
  view,
  onView,
  onOpen,
  split,
  onSplit,
  compare,
  onLens,
  canReport = false,
  lensNames,
  sessionsOf,
  units,
}) {
  const [signal, setSignal] = useState("reasked");
  const [evalId, setEvalId] = useState("");
  const [attributes, setAttributes] = useState(null);
  const [pairsOpen, setPairsOpen] = useState(false);
  const opts = { ...scope, view };
  if (view === "silent") opts.signal = signal;
  if (view === "evals" && evalId) opts.eval_id = evalId;
  if (view === "hurt" && attributes)
    opts.attributes = JSON.stringify(attributes);
  // With Split by on, Who is hit hardest checks that attribute alone.
  if (view === "hurt" && split) opts.split = JSON.stringify(split);
  if (!["moved", "hurt"].includes(view)) delete opts.measure;
  const query = useLiveRead("explore", opts);
  // Every pair is a heavier read: only on request, beside the ranked rows,
  // which stay on screen while it runs.
  const pairs = useLiveRead(
    "explore",
    { ...opts, grid: true },
    view === "hurt" && pairsOpen,
  );
  const data = query.data;
  const extra = data?.extra ?? {};
  // Fix first's Simulate fix waits for an environment that can replay the
  // cases; until then a row offers the topic's fix plan.
  const simulateReady = useSimulateReady(scope.project_id, {
    enabled: view === "fixfirst",
  });
  // A Fix first row's feature request names its period as the cards do
  // ("this week" over 7 days).
  const periodDays = Math.round(
    (Date.parse(scope.end) - Date.parse(scope.start)) / 86400000,
  );
  const rows = (data?.items ?? [])
    .filter((item) => item.topic_id || item.kind === "others")
    .map((item) =>
      view !== "fixfirst"
        ? item
        : {
            ...item,
            periodDays,
            ...(!simulateReady && item.action?.id === "simulate_fix"
              ? { simulate_waits: true }
              : {}),
          },
    );
  const lens = scope.lens === "short" ? "short" : "want";
  const open = (item, action) => onOpen({ ...item, lens }, action);
  // A topic row's "Ask these sessions" (Fix first, Silent failures).
  const askTopic = useAskTopic(scope, view);
  const signals = extra.signals?.length ? extra.signals : SIGNALS;
  const evals = extra.evals ?? [];
  const View = VIEWS[view] ?? RowsView;
  const picker =
    view === "hurt" && extra.attribute_catalog?.length > 0 && !extra.locked_to;
  const pairsControl = {
    open: pairsOpen,
    toggle: () => setPairsOpen(!pairsOpen),
    query: pairs,
  };
  // On a topic's page the evals view asks the design's question.
  const title =
    view === "evals" && scope.topic_id
      ? "Did your evals notice?"
      : data?.title ??
        DIAGNOSTICS.find((d) => d.id === view)?.title ??
        DIAGNOSTICS.find((d) => d.id === view)?.label;
  // The title's tooltip: how to read the card, its scope and its week.
  const week = `${shortDay(scope.start)} – ${shortDay(scope.end)}`;
  const how = [
    view === "moved" ? movedHow(extra) : VIEW_HOW[view],
    data?.scope_tag,
    week,
  ]
    .filter(Boolean)
    .join(" · ");
  // A report asking why a topic is worse for one group, from its row.
  const explain = (item, group) =>
    onOpen({ ...item, lens }, "report", null, {
      question: `Why is “${item.name}” worse on ${group}?`,
    });
  const retry = <Button onClick={() => query.refetch()}>Retry</Button>;
  // Why the server can't read the page's filters: no other part of the page
  // says so while a view shows.
  const refusal = filterRefusal(query.error);
  // A view draws its rows; Fix first also draws when every lost unit is in
  // no topic, as their Other row.
  const drawn =
    rows.length > 0 || (view === "fixfirst" && Number(extra.other_lost) > 0);
  return (
    <Box sx={panel}>
      <Stack
        {...row}
        sx={{ p: 2, borderBottom: "1px solid", borderColor: "divider" }}
      >
        <Stack
          direction="row"
          alignItems="center"
          gap={1}
          sx={{ flex: "1 1 180px", minWidth: 0, flexWrap: "wrap" }}
        >
          {/* The title and an ⓘ beside it carry how to read the card. */}
          <Tooltip title={how} arrow describeChild placement="bottom-start">
            <Stack
              direction="row"
              alignItems="center"
              gap={0.5}
              tabIndex={0}
              sx={{ minWidth: 0 }}
            >
              <Typography component="h2" sx={titleStyle}>
                {title}
              </Typography>
              <Iconify
                icon="solar:info-circle-linear"
                width={13}
                aria-hidden
                sx={{ color: "text.disabled", flexShrink: 0 }}
              />
            </Stack>
          </Tooltip>
          {data?.scope_tag && (
            <Box
              component="span"
              data-testid="explore-scope"
              sx={{
                typography: "s3",
                color: "text.secondary",
                border: "1px solid",
                borderColor: "divider",
                borderRadius: "4px",
                px: 0.75,
                whiteSpace: "nowrap",
              }}
            >
              {data.scope_tag}
            </Box>
          )}
        </Stack>
        {view === "hurt" && extra.locked_to && onSplit && (
          <Button size="small" color="inherit" onClick={() => onSplit(null)}>
            All attributes
          </Button>
        )}
        {view === "silent" && (
          <Choice
            label="Signal"
            options={signals}
            value={signal}
            onSelect={setSignal}
          />
        )}
        {picker && (
          <AttributePicker
            catalog={extra.attribute_catalog}
            checked={extra.checked ?? []}
            defaults={extra.default_attributes ?? []}
            onApply={setAttributes}
          />
        )}
        {view === "evals" && (
          <EvalsActions
            scope={scope}
            lead={rows.find((item) => item.topic_id)}
            open={open}
            waiting={!data}
          />
        )}
        {view === "evals" && evals.length > 1 && (
          <Choice
            label="Eval"
            options={evals.map((option) =>
              option.default
                ? { ...option, count: "Default", detail: option.detail }
                : option,
            )}
            value={evalId || extra.eval_id}
            onSelect={setEvalId}
            caption="For this card only; the toolbar keeps its measure."
          />
        )}
        {/* A topic page's fold has its own Add to dashboard. */}
        {onView && (
          <ExploreMore
            view={view}
            scope={scope}
            measureId={scope.measure}
            title={title}
          />
        )}
      </Stack>
      {query.isError ? (
        <Alert severity="warning" action={mayRetry(refusal) ? retry : null}>
          {refusal ?? "Could not load this view."}
        </Alert>
      ) : query.isLoading ? (
        <Skeleton height={240} variant="rounded" />
      ) : failedView(data) ? (
        <Alert severity="warning" action={retry}>
          {/* explore.js topicSection: a topic page's view that can't draw. */}
          {scope.topic_id
            ? "This view is not available for this topic."
            : `${title} could not be drawn for this grouping.`}
        </Alert>
      ) : (
        <Box sx={{ p: 2 }}>
          <Stack {...row} sx={{ mb: 1 }}>
            {data?.answer?.text && (
              <Typography variant="m3" sx={{ fontWeight: 600 }}>
                {data.answer.text}
                {view === "evals" && scope.topic_id && (
                  <TopicEvalsSince
                    lead={rows.find((item) => item.topic_id)}
                    projectId={scope.project_id}
                    evalChanged={extra.eval_changed}
                  />
                )}
              </Typography>
            )}
            {view === "evals" && extra.eval_changed && (
              <EvalChangedLink
                scope={scope}
                evalId={extra.eval_id}
                changed={extra.eval_changed}
              />
            )}
          </Stack>
          {notesFor(data, view, drawn).map((note) => (
            <Typography
              key={note}
              variant="s1"
              color="text.secondary"
              display="block"
              sx={{ mb: 1 }}
            >
              {note}
            </Typography>
          ))}
          {drawn && (
            <View
              view={view}
              data={data}
              items={rows}
              limit={rows.length}
              open={open}
              signals={signals}
              pairs={pairsControl}
              ask={askTopic}
              explain={view === "hurt" && canReport ? explain : undefined}
              compare={view === "moved" ? compare : undefined}
              filtered={(scope.filters ?? []).length > 0}
              onLens={onLens}
              onSignal={setSignal}
              lensNames={lensNames}
              sessionsOf={sessionsOf}
              projectId={scope.project_id}
              units={units}
              periodDays={periodDays}
              onSort={
                onView
                  ? () => onView("bars", { sort: "unresolved" })
                  : undefined
              }
            />
          )}
          {data?.sorting_note && (
            <Typography
              variant="s1"
              color="text.secondary"
              display="block"
              sx={{ mt: 1 }}
            >
              {data.sorting_note}
            </Typography>
          )}
        </Box>
      )}
      {/* On a topic page the view sits in its Explore fold: no way back. */}
      {onView && (
        <Box sx={{ px: 2, pb: 2 }}>
          <Button size="small" color="inherit" onClick={() => onView("bars")}>
            Back to Outcome bars
          </Button>
        </Box>
      )}
    </Box>
  );
}
LiveInsights.propTypes = {
  scope: PropTypes.object.isRequired,
  // The toolbar measure. What moved and Who is hit hardest read the measure
  // the server used from their own answer, which can fall back to another.
  measure: PropTypes.object.isRequired,
  view: PropTypes.string.isRequired,
  // (view, params): shows another view, with page params to set; none on a
  // topic page's Explore fold, which has no way back.
  onView: PropTypes.func,
  // (item, action, example, params): opens a topic or a hand-off.
  onOpen: PropTypes.func.isRequired,
  // Split by's property: Who is hit hardest checks it alone.
  split: PropTypes.object,
  // Sets Split by (null clears it: "All attributes").
  onSplit: PropTypes.func,
  // {options, value, onPick}: What moved's anchors pick the compare.
  compare: PropTypes.object,
  // Switches Group by (Struggles with no error's "See <topic> →").
  onLens: PropTypes.func,
  // Whether the person may start a report (Explain in Reports on a row).
  canReport: PropTypes.bool,
  // {grouping id: its name}, as the toolbar names the groupings.
  lensNames: PropTypes.object,
  // (row) => the address of its topic's sessions, or null.
  sessionsOf: PropTypes.func,
  // The project's unit words ({one, many}).
  units: PropTypes.object,
};
