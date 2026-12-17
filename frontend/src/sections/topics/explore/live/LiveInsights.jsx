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
  Link,
  ListItemText,
  Menu,
  MenuItem,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
  useTheme,
} from "@mui/material";
import Iconify from "src/components/iconify";
import EnterpriseMark from "src/components/capability-gate/EnterpriseMark";
import { CAPABILITY, useFeatureDenied } from "src/hooks/useCapabilities";
import { paths } from "src/routes/paths";
import { seriesColor } from "src/theme/data-colors";
import { askLink } from "src/sections/projects/observeHandoff";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import EvalChangedLink from "src/sections/topics/why/EvalChangedLink";
import { refOpens, seeWhyTip } from "src/sections/topics/why/whyEntry";
import { panel, titleStyle, TopicChip } from "../TopicAttention";
import { Choice } from "../TopicsScope";
import {
  anchorText,
  compactUsd,
  shortDay,
  stepText,
  waterfall,
} from "../exploreModel";
import { topicsKeys } from "../api/topicsKeys";
import { useLiveRead } from "./liveApi";
import { DIAGNOSTICS, compactCount } from "./liveModel";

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
const PAGE = 12;
const TRENDS_PAGE = 20;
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

function Swatch({ color, variant = "box" }) {
  const shape = {
    box: { width: 8, height: 8, borderRadius: "2px", bgcolor: color },
    dashed: { width: 12, borderTop: "1px dashed", borderColor: color },
    tick: { width: 2, height: 10, borderRadius: "1px", bgcolor: color },
  };
  return <Box component="span" aria-hidden="true" sx={shape[variant]} />;
}
Swatch.propTypes = {
  color: PropTypes.string.isRequired,
  variant: PropTypes.oneOf(["box", "dashed", "tick"]),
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
function ColumnHeads({ columns, labels }) {
  return (
    <Box
      sx={{
        display: { xs: "none", md: "grid" },
        gridTemplateColumns: columns,
        gap: 1.5,
        px: 0.75,
        pb: 0.5,
        typography: "s2",
        color: "text.secondary",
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
}
ColumnHeads.propTypes = {
  columns: PropTypes.string.isRequired,
  labels: PropTypes.array.isRequired,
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
const SMALL_COLUMNS = "minmax(0,1fr) 96px";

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

function WaterfallColumn({ column, unit, color, onClick, expanded, onWhy }) {
  const anchor = column.from === undefined;
  const text = anchor
    ? anchorText(column.value, unit)
    : stepText(column.value, unit);
  const tone = TONE_WORDS[column.tone];
  const cause = column.item?.why?.cause;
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
  const sx = {
    flex: "1 1 0",
    minWidth: 72,
    maxWidth: 168,
    display: "flex",
    flexDirection: "column",
    alignItems: "stretch",
    justifyContent: "flex-start",
    p: 0.5,
    borderRadius: "6px",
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
  const button = (
    <ButtonBase
      onClick={onClick}
      aria-label={label}
      aria-expanded={expanded}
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
  if (!stacked) return button;
  // The cause opens its explanation, beside the step's own way to the
  // topic, so it sits under the step rather than inside it.
  return (
    <Box
      sx={{
        flex: "1 1 0",
        minWidth: 72,
        maxWidth: 168,
        display: "flex",
        flexDirection: "column",
      }}
    >
      {button}
      <Tooltip title={seeWhyTip(column.item.why)} arrow describeChild>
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
};

function MovedView({ data, open }) {
  const theme = useTheme();
  const [more, setMore] = useState(false);
  const model = waterfall(data.items, data.extra);
  if (!model) return null;
  const colors = toneColors(theme);
  const all = data.items ?? [];
  const folded = new Set(
    all.find((item) => item.kind === "others")?.children ?? [],
  );
  const smaller = all.filter(
    (item) => item.topic_id && folded.has(item.topic_id),
  );
  const tones = new Set(model.columns.map((column) => column.tone));
  const toggle = () => setMore(!more);
  return (
    <>
      <Legend
        items={[
          tones.has("worse") && {
            color: colors.worse,
            label: "Worse",
            tip: "The topic was served worse",
          },
          tones.has("better") && {
            color: colors.better,
            label: "Better",
            tip: "The topic was served better",
          },
          tones.has("volume") && {
            color: colors.volume,
            label: "Volume",
            tip: "More or fewer people asked about the topic",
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
        }}
      >
        {model.columns.map((column) => {
          const onClick =
            column.kind === "step"
              ? () => open(column.item)
              : column.kind === "others" && smaller.length
                ? toggle
                : undefined;
          // A step whose change is explained, or fits a change by timing,
          // names its cause as a way into the explanation.
          const onWhy =
            column.kind === "step" && refOpens(column.item?.why)
              ? () => open(column.item, "why")
              : undefined;
          return (
            <WaterfallColumn
              key={column.key}
              column={column}
              unit={model.unit}
              color={colors[column.tone]}
              onClick={onClick}
              expanded={column.kind === "others" ? more : undefined}
              onWhy={onWhy}
            />
          );
        })}
      </Box>
      {smaller.length > 0 && (
        <Button size="small" color="inherit" onClick={toggle}>
          {more
            ? "Hide smaller changes"
            : `Show ${smaller.length} smaller ${smaller.length === 1 ? "change" : "changes"}`}
        </Button>
      )}
      {more &&
        smaller.map((item) => (
          <ButtonBase
            key={item.topic_id}
            onClick={() => open(item)}
            aria-label={`${item.name}: ${stepText(item.value, model.unit)}`}
            sx={rowStyle(SMALL_COLUMNS)}
          >
            <NameCell name={item.name} />
            <Box sx={{ textAlign: "right", color: "text.secondary" }}>
              {stepText(item.value, model.unit)}
            </Box>
          </ButtonBase>
        ))}
    </>
  );
}
MovedView.propTypes = {
  data: PropTypes.object.isRequired,
  open: PropTypes.func.isRequired,
};

// ---- New, growing or fading: one small chart per topic -------------------

const KIND_WORDS = {
  new: "New",
  grow: "Growing",
  fade: "Fading",
  steady: "Steady",
};

function TrendTile({ item, days, now, before, short, onOpen }) {
  const daily = Array.isArray(item.daily) ? item.daily : [];
  const peak = Math.max(1, ...daily);
  const change = item.is_new ? null : item.pct_change;
  const badge = Number.isFinite(change)
    ? `${change < 0 ? "↓" : "↑"} ${Math.round(Math.abs(change) * 100) || "<1"}%`
    : null;
  const kind = KIND_WORDS[item.kind];
  const bar = (n, j, color) => (
    <Box
      key={j}
      title={`${days[j] ? `${shortDay(days[j])}: ` : ""}${formatCount(n)}`}
      sx={{
        flex: 1,
        height: n ? `${Math.max(4, (100 * n) / peak)}%` : "1px",
        bgcolor: n ? color : "divider",
        borderRadius: "1.5px",
      }}
    />
  );
  return (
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
          <Pill tone={short && change > 0 ? "bad" : "neutral"}>{badge}</Pill>
        )}
      </Stack>
    </ButtonBase>
  );
}
TrendTile.propTypes = {
  item: PropTypes.object.isRequired,
  days: PropTypes.array.isRequired,
  now: PropTypes.string.isRequired,
  before: PropTypes.string.isRequired,
  short: PropTypes.bool,
  onOpen: PropTypes.func.isRequired,
};

function TrendsView({ data, items, limit, open }) {
  const short = data.extra?.row_lens === "short";
  const days = data.extra?.days ?? [];
  const moving = short ? "status.danger.solid" : "status.info.solid";
  const calm = "status.info.border";
  const before = "status.neutral.border";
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
            tip: "This week, on a steady or fading topic",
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
        {items.slice(0, limit).map((item) => (
          <TrendTile
            key={item.topic_id}
            item={item}
            days={days}
            now={item.kind === "new" || item.kind === "grow" ? moving : calm}
            before={before}
            short={short}
            onOpen={() => open(item)}
          />
        ))}
      </Box>
    </>
  );
}
TrendsView.propTypes = {
  data: PropTypes.object.isRequired,
  items: PropTypes.array.isRequired,
  limit: PropTypes.number.isRequired,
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

// Which attributes "Who is hit hardest" compares. The server's default set
// goes back as no list at all, so it is never cut to the request's limit.
function AttributePicker({ catalog, checked, defaults, onApply }) {
  const [anchor, setAnchor] = useState(null);
  const [picked, setPicked] = useState(checked);
  const toggle = (key) => setPicked((now) => flip(now, key));
  const isDefault = sameKeys(picked, defaults);
  const tooMany = !isDefault && picked.length > MAX_ATTRIBUTES;
  const apply = () => {
    setAnchor(null);
    onApply(isDefault ? null : picked);
  };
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
          width={12}
          sx={{ color: "text.secondary", flexShrink: 0 }}
        />
      </ButtonBase>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        MenuListProps={{ "aria-label": "Attributes to compare", dense: true }}
      >
        {catalog.map((entry) => {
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
// behind "Show all pairs". Topics with no worse group fold into one line.
const worseCell = {
  bgcolor: "status.danger.bg",
  color: "status.danger.fg",
  fontWeight: 600,
};
function PairsGrid({ grid }) {
  const ratio = grid.mode === "ratio";
  const columns = grid.columns ?? [];
  const rows = (grid.rows ?? []).filter((topic) => !topic.quiet);
  if (!columns.length || !rows.length)
    return (
      <Typography variant="s1" color="text.secondary" display="block">
        No group in these topics is clearly worse than the rest of its topic.
      </Typography>
    );
  const cellText = (cell) => {
    if (!cell || cell.too_few) return "–";
    if (!ratio) return formatPercent(cell.value);
    return Number.isFinite(cell.ratio) ? `${cell.ratio.toFixed(1)}x` : "–";
  };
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
              <th scope="row">{topic.name}</th>
              <td>{formatPercent(topic.all)}</td>
              {(topic.cells ?? []).map((cell, j) => (
                <Box
                  component="td"
                  key={j}
                  sx={cell?.worse ? worseCell : undefined}
                >
                  {cellText(cell)}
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
    </Box>
  );
}
PairsGrid.propTypes = {
  grid: PropTypes.object.isRequired,
};

function PairsPanel({ query }) {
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
  return <PairsGrid grid={grid} />;
}
PairsPanel.propTypes = {
  query: PropTypes.object.isRequired,
};

const pct1 = (value) =>
  Number.isFinite(value) ? `${(value * 100).toFixed(1)}%` : "–";
// The group a row is about: the server's own words ("Prompt v2.4"), else
// the attribute and its value.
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

function HurtView({ data, items, limit, open, pairs }) {
  const short = data.extra?.row_lens === "short";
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
        labels={[
          "",
          short ? "How often it happens" : "0–100%",
          "",
          {
            text: "Gap",
            align: "right",
            tip: short
              ? "How many times as often as everyone else"
              : "Points above (+) or below (−) the rest of the topic",
          },
        ]}
      />
      {items.slice(0, limit).map((item, i) => {
        const group = groupOf(item);
        const value = short ? pct1(item.value) : formatPercent(item.value);
        const rest = short ? pct1(item.rest) : formatPercent(item.rest);
        const gap = short
          ? `${Number(item.ratio ?? 0).toFixed(1)}x`
          : gapPoints(item);
        const marked = item === worst;
        return (
          <ButtonBase
            key={`${item.topic_id}-${i}`}
            onClick={() => open(item)}
            aria-label={`${item.name}, ${group}: ${value} vs ${rest} for the rest`}
            sx={rowStyle(HURT_COLUMNS)}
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
                  bgcolor: marked ? "status.danger.solid" : "text.disabled",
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
            <Box sx={{ textAlign: "right", fontWeight: 600 }}>{value}</Box>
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
        );
      })}
      {pairs && (
        <Button
          size="small"
          color="inherit"
          onClick={pairs.toggle}
          aria-expanded={pairs.open}
          startIcon={<Iconify icon={arrow} width={14} />}
          sx={{ mt: 1 }}
        >
          {pairs.open ? "Hide all pairs" : "Show all pairs"}
        </Button>
      )}
      {pairs?.open && <PairsPanel query={pairs.query} />}
    </>
  );
}
HurtView.propTypes = {
  data: PropTypes.object.isRequired,
  items: PropTypes.array.isRequired,
  limit: PropTypes.number.isRequired,
  open: PropTypes.func.isRequired,
  pairs: PropTypes.object,
};

// ---- What to fix first: topics by sessions lost --------------------------

const FIX_COLUMNS = "minmax(200px,1.3fr) minmax(160px,2fr) 88px";
// The red bar already says a topic got worse, so its chip is left out.
const fixChips = (item) =>
  (item.chips ?? []).filter((id) => id !== "got_worse").slice(0, 2);

// One Fix first row: the topic, what it lost and the running share. A topic
// failing with no error raised (a silent failure, whose action the server
// names "ask") can be asked about directly, beside its row.
function FixRow({ item, peak, worse, open, ask }) {
  const silent =
    item.action?.id === "ask" || (item.chips ?? []).includes("silent_failure");
  return (
    <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
      <ButtonBase
        onClick={() => open(item, "fix")}
        aria-label={`${item.name}: ${formatCount(item.lost)} lost, ${formatPercent(item.running_share)} of everything lost so far`}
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
      {ask && silent && item.topic_id && (
        <AskTopicButton item={item} ask={ask} />
      )}
    </Box>
  );
}
FixRow.propTypes = {
  item: PropTypes.object.isRequired,
  peak: PropTypes.number.isRequired,
  worse: PropTypes.bool,
  open: PropTypes.func.isRequired,
  ask: PropTypes.func,
};

function FixFirstView({ data, items, limit, open, ask }) {
  const extra = data.extra ?? {};
  const ranked = items.filter((item) => item.ranked !== false);
  const notRanked =
    extra.not_ranked ?? items.filter((item) => item.ranked === false);
  const peak = Math.max(1, ...ranked.map((item) => item.lost ?? 0));
  const worse = (item) => (item.chips ?? []).includes("got_worse");
  const shown = ranked.slice(0, limit);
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
      <ColumnHeads
        columns={FIX_COLUMNS}
        labels={[
          "",
          { text: "Lost", tip: extra.lost_note },
          {
            text: "Cumulative",
            align: "right",
            tip: "Share of everything lost, adding up from the top",
          },
        ]}
      />
      {shown.map((item, i) => (
        <React.Fragment key={item.topic_id}>
          <FixRow
            item={item}
            peak={peak}
            worse={worse(item)}
            open={open}
            ask={ask}
          />
          {i === 2 && shown.length > 3 && (
            <Box sx={rowDivider}>
              Top 3 · {formatPercent(extra.top3_share)} of everything lost
            </Box>
          )}
        </React.Fragment>
      ))}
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
      {extra.hidden_lost > 0 && (
        <Typography variant="s1" color="text.secondary" display="block">
          {`The total also counts ${formatCount(extra.hidden_lost)} lost in hidden topics.`}
        </Typography>
      )}
      {notRankedNote && (
        <Tooltip
          title="Handing these to a person is expected, so they are not counted as lost."
          arrow
          describeChild
        >
          <Typography
            variant="s1"
            color="text.secondary"
            display="block"
            sx={{ mt: 1 }}
          >
            {notRankedNote}
          </Typography>
        </Tooltip>
      )}
    </>
  );
}
FixFirstView.propTypes = {
  data: PropTypes.object.isRequired,
  items: PropTypes.array.isRequired,
  limit: PropTypes.number.isRequired,
  open: PropTypes.func.isRequired,
  // Ask these sessions for a topic, or null (filters are applied).
  ask: PropTypes.func,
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

function SpendView({ data, items, limit, open }) {
  const extra = data.extra ?? {};
  const voice = Boolean(extra.voice);
  const spendOf = (item) => (voice ? item.call_hours : item.spend_usd);
  const unservedOf = (item) =>
    voice ? item.unserved_call_hours : item.unserved_spend_usd;
  const amount = (value) => (voice ? hours(value) : compactUsd(value));
  const peak = Math.max(0.0001, ...items.map((item) => item.spend_share ?? 0));
  const what = voice ? "call time" : "spend";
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
      {items.slice(0, limit).map((item) => {
        const spend = spendOf(item) ?? 0;
        const unserved = Math.min(spend, unservedOf(item) ?? 0);
        return (
          <ButtonBase
            key={item.topic_id}
            onClick={() => open(item)}
            aria-label={`${item.name}: ${amount(spendOf(item))}, ${formatPercent(item.spend_share)} of ${what} for ${formatPercent(item.session_share)} of sessions`}
            sx={rowStyle(SPEND_COLUMNS)}
          >
            <NameCell name={item.name} />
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
                {item.overspend ? (
                  <Box sx={{ flex: 1, bgcolor: "status.danger.solid" }} />
                ) : (
                  <>
                    <Box
                      sx={{
                        flex: Math.max(0, spend - unserved),
                        bgcolor: "status.info.border",
                      }}
                    />
                    <Box
                      sx={{
                        flex: unserved,
                        bgcolor: "status.info.solid",
                      }}
                    />
                  </>
                )}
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
        );
      })}
    </>
  );
}
SpendView.propTypes = {
  data: PropTypes.object.isRequired,
  items: PropTypes.array.isRequired,
  limit: PropTypes.number.isRequired,
  open: PropTypes.func.isRequired,
};

// ---- Struggles with no error: errors to the left, the signal to the right

const SILENT_COLUMNS =
  "minmax(180px,1.2fr) minmax(100px,1fr) minmax(140px,1.4fr) 56px";

function SilentView({ data, items, limit, open, signals, ask }) {
  const extra = data.extra ?? {};
  const signal =
    signals.find((option) => option.id === extra.signal)?.label ?? "Signal";
  const average = extra.avg_signal_rate;
  const peak = Math.max(
    0.0001,
    Number.isFinite(average) ? average : 0,
    ...items.flatMap((item) => [item.error_rate ?? 0, item.signal_rate ?? 0]),
  );
  const at = (value, room) =>
    `${(room * (Number.isFinite(value) ? value : 0)) / peak}%`;
  const shown = items.slice(0, limit);
  // The quiet topics lead; the rest go under the server's own heading.
  const divideAt =
    extra.others_label && shown.length > extra.silent_count
      ? extra.silent_count - 1
      : -1;
  return (
    <>
      <Legend
        items={[
          Number.isFinite(average) && {
            color: "text.secondary",
            variant: "dashed",
            label: "Average",
            tip: `${formatPercent(average)} across the project`,
          },
        ]}
      />
      <ColumnHeads
        columns={SILENT_COLUMNS}
        labels={["", { text: "Errors", align: "right" }, signal, ""]}
      />
      {shown.map((item, i) => {
        const chip = item.expected
          ? "expected_handoff"
          : item.silent
            ? "no_errors"
            : null;
        // A quiet topic (not one where a handover is expected) can be
        // asked about directly.
        const askable = ask && item.topic_id && !item.expected;
        const row = (
          <ButtonBase
            onClick={() => open(item)}
            aria-label={`${item.name}: ${formatPercent(item.signal_rate)} ${signal.toLowerCase()}, ${formatPercent(item.error_rate)} with an error`}
            sx={{ ...rowStyle(SILENT_COLUMNS), flex: 1, minWidth: 0 }}
          >
            <NameCell name={item.name} chips={chip ? [chip] : []} />
            <Box
              sx={{
                ...trackCell,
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
            </Box>
            <Box
              sx={{
                ...trackCell,
                gridRow: { xs: 3, md: "auto" },
                position: "relative",
                height: 18,
                display: "flex",
                alignItems: "center",
                borderLeft: "1px solid",
                borderColor: "divider",
              }}
            >
              <Box
                sx={{
                  height: 10,
                  width: at(item.signal_rate, 90),
                  borderRadius: "0 2px 2px 0",
                  bgcolor: item.expected
                    ? "text.disabled"
                    : "status.info.solid",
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
            </Box>
            <Box sx={{ textAlign: "right", fontWeight: 600 }}>
              {formatPercent(item.signal_rate)}
            </Box>
          </ButtonBase>
        );
        return (
          <React.Fragment key={item.topic_id}>
            <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
              {row}
              {askable && <AskTopicButton item={item} ask={ask} />}
            </Box>
            {i === divideAt && <Box sx={rowDivider}>{extra.others_label}</Box>}
          </React.Fragment>
        );
      })}
    </>
  );
}
SilentView.propTypes = {
  data: PropTypes.object.isRequired,
  items: PropTypes.array.isRequired,
  limit: PropTypes.number.isRequired,
  open: PropTypes.func.isRequired,
  signals: PropTypes.array.isRequired,
  // Ask these sessions for a topic, or null (filters are applied).
  ask: PropTypes.func,
};

// ---- Evals vs users, and any view without its own chart ------------------

const ROW_COLUMNS = "minmax(160px,1fr) minmax(160px,2fr) 130px 140px";

function rowValue(view, item) {
  if (view === "evals")
    return [
      item.gap,
      `${formatPercent(item.eval_rate)} eval`,
      `${formatPercent(item.outcome_rate)} resolved`,
    ];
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
function AskTopicButton({ item, ask }) {
  return (
    <Button
      size="small"
      color="inherit"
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
};

// Ask these sessions opens the hub's Ask on the topic the gap is widest in,
// with a yes/no question an eval would answer; Create eval opens Evals.
// Ask's hand-off is kept in session storage, where a cohort's filter values
// never go, and dropping them would widen the question to every session in
// the window, so it is offered only with no filters applied.
function EvalsActions({ scope, lead }) {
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
          startIcon={<Iconify icon="solar:magic-stick-3-linear" width={16} />}
          endIcon={denied ? <EnterpriseMark compact /> : undefined}
          onClick={ask}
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
        startIcon={<Iconify icon="solar:checklist-linear" width={16} />}
        onClick={() => navigate(paths.dashboard.evals)}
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
};

const VIEWS = {
  moved: MovedView,
  trends: TrendsView,
  hurt: HurtView,
  fixfirst: FixFirstView,
  spend: SpendView,
  silent: SilentView,
};

export default function LiveInsights({ scope, view, onView, onOpen }) {
  const [signal, setSignal] = useState("reasked");
  const [evalId, setEvalId] = useState("");
  const [limit, setLimit] = useState(view === "trends" ? TRENDS_PAGE : PAGE);
  const [attributes, setAttributes] = useState(null);
  const [pairsOpen, setPairsOpen] = useState(false);
  const opts = { ...scope, view };
  if (view === "silent") opts.signal = signal;
  if (view === "evals" && evalId) opts.eval_id = evalId;
  if (view === "hurt" && attributes)
    opts.attributes = JSON.stringify(attributes);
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
  const rows = (data?.items ?? []).filter(
    (item) => item.topic_id || item.kind === "others",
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
  const paged =
    view === "moved"
      ? 0
      : view === "fixfirst"
        ? rows.filter((item) => item.ranked !== false).length
        : rows.length;
  const retry = <Button onClick={() => query.refetch()}>Retry</Button>;
  return (
    <Box sx={panel}>
      <Stack
        {...row}
        sx={{ p: 2, borderBottom: "1px solid", borderColor: "divider" }}
      >
        <Typography component="h2" sx={{ ...titleStyle, flex: "1 1 180px" }}>
          {data?.title ?? DIAGNOSTICS.find((d) => d.id === view)?.label}
        </Typography>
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
          />
        )}
        {view === "evals" && evals.length > 1 && (
          <Choice
            label="Eval"
            options={evals}
            value={evalId || extra.eval_id}
            onSelect={setEvalId}
          />
        )}
        {/* On a topic page the view sits in its Explore fold: no way back. */}
        {onView && (
          <Button size="small" color="inherit" onClick={() => onView("bars")}>
            Back to topics
          </Button>
        )}
      </Stack>
      {query.isError ? (
        <Alert severity="warning" action={retry}>
          Could not load this view.
        </Alert>
      ) : query.isLoading ? (
        <Skeleton height={240} variant="rounded" />
      ) : failedView(data) ? (
        <Alert severity="warning" action={retry}>
          Could not draw this view.
        </Alert>
      ) : (
        <Box sx={{ p: 2 }}>
          <Stack {...row} sx={{ mb: 1 }}>
            {data?.answer?.text && (
              <Typography variant="m3" sx={{ fontWeight: 600 }}>
                {data.answer.text}
              </Typography>
            )}
            <Typography variant="s1" color="text.secondary">
              {data?.scope_tag}
            </Typography>
            {view === "evals" && extra.eval_changed && (
              <EvalChangedLink
                scope={scope}
                evalId={extra.eval_id}
                changed={extra.eval_changed}
              />
            )}
          </Stack>
          {notesFor(data, view, rows.length > 0).map((note) => (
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
          {rows.length > 0 && (
            <View
              view={view}
              data={data}
              items={rows}
              limit={limit}
              open={open}
              signals={signals}
              pairs={pairsControl}
              ask={askTopic}
            />
          )}
          {paged > limit && (
            <Button size="small" onClick={() => setLimit(limit + PAGE)}>
              Show more
            </Button>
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
    </Box>
  );
}
LiveInsights.propTypes = {
  scope: PropTypes.object.isRequired,
  // The toolbar measure. What moved and Who is hit hardest read the measure
  // the server used from their own answer, which can fall back to another.
  measure: PropTypes.object.isRequired,
  view: PropTypes.string.isRequired,
  // Back to topics; none on a topic page's Explore fold.
  onView: PropTypes.func,
  onOpen: PropTypes.func.isRequired,
};
