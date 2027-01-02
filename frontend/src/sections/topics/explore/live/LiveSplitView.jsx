import React, { useState } from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import {
  Box,
  Button,
  ButtonBase,
  Stack,
  Tooltip,
  Typography,
  useTheme,
} from "@mui/material";
import { alpha } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import { seriesColor } from "src/theme/data-colors";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { metric } from "../exploreModel";
import { panel, titleStyle } from "../TopicAttention";
import { cutMiddle, propertyFromSuggestion, splitBadge } from "../api/splitApi";
import { splitTriggerTip } from "./splitPicker";
import {
  OTHER_NAME,
  blockedSuggestions,
  position,
  restRow,
  scopeLine,
  splitNotes,
  splitRows,
  splitScale,
  valueKey,
} from "./splitView";

const row = { direction: "row", alignItems: "center", gap: 1 };
const small = { typography: "s1", fontSize: 10, color: "text.secondary" };
const quiet = { typography: "s1", color: "text.tertiary" };
const ellipsis = {
  overflow: "hidden",
  textOverflow: "ellipsis",
  whiteSpace: "nowrap",
};
const focusRing = {
  outline: "2px solid",
  outlineOffset: -2,
  outlineColor: "border.focus",
};
const GRID = "minmax(150px,1.3fr) minmax(220px,3fr) minmax(96px,120px)";
// How many topics with a clear gap get a picture of their own.
const TILES = 3;
// A session can hold many tool calls: say how one is counted.
const MULTI_KEY = /(^|\.)tool[._]name$/;
const MULTI_NOTE =
  "A session can call many tools. Each session is counted once, under the tool it called most, so the groups add up to the topic.";
const GAP_TIP =
  "A flagged row shows the value that is clearly worse and by how much. Other rows show how far apart their values are.";

// A value's mark: its shape (circle, square, diamond, triangle, down
// triangle), filled, or a ring for the fold of many small values.
const SHAPE_SX = {
  circle: { borderRadius: "50%" },
  square: { borderRadius: "2px" },
  diamond: { borderRadius: "2px", transform: "rotate(45deg) scale(.8)" },
  triangle: { clipPath: "polygon(50% 2%,100% 94%,0 94%)" },
  down: { clipPath: "polygon(0 6%,100% 6%,50% 98%)" },
};

function Mark({ shape = "circle", color, ring = false, size = 10 }) {
  const fill = ring
    ? { bgcolor: "background.paper", border: "2px solid", borderColor: color }
    : { bgcolor: color };
  return (
    <Box
      component="span"
      aria-hidden="true"
      sx={{
        display: "inline-block",
        boxSizing: "border-box",
        flexShrink: 0,
        width: size,
        height: size,
        ...SHAPE_SX[ring ? "circle" : shape],
        ...fill,
      }}
    />
  );
}
Mark.propTypes = {
  shape: PropTypes.string,
  color: PropTypes.string,
  ring: PropTypes.bool,
  size: PropTypes.number,
};

// The colour of one value's mark: red when the server calls it clearly
// worse, green when clearly better, else its shade in the key.
function useMarks(key) {
  const theme = useTheme();
  const base = seriesColor(theme, 0);
  const { danger, success } = theme.palette.status;
  // On the dark page a light shade nearly vanishes, so it starts higher.
  const low = theme.palette.mode === "dark" ? 0.7 : 0.45;
  const items = new Map(key.items.map((item) => [item.v, item]));
  const shade = (item) =>
    alpha(base, low + ((1 - low) * item.index) / Math.max(1, item.count - 1));
  const colorOf = (cell, item) => {
    if (cell.worse) return danger.solid;
    if (cell.better) return success.solid;
    return item ? shade(item) : base;
  };
  return {
    base,
    worse: danger.solid,
    better: success.solid,
    shade,
    of(cell) {
      const item = items.get(cell.v);
      return {
        shape: item?.shape ?? "circle",
        ring: cell.other && !cell.worse && !cell.better,
        color: colorOf(cell, item),
      };
    },
  };
}

// "12 points" on a rate, "18%" on any other measure.
function gapWords(gap, unit) {
  const size = Math.round(Math.abs(gap ?? 0) * 100);
  if (unit !== "pct") return `${size}%`;
  return `${size} ${size === 1 ? "point" : "points"}`;
}

// The other values of a row with a gap, named (or counted) with their range.
function othersRange(others, unit) {
  if (!others.length) return null;
  const values = others.map((cell) => cell.value);
  const a = Math.min(...values);
  const b = Math.max(...values);
  const text =
    metric(a, unit) === metric(b, unit)
      ? metric(a, unit)
      : `${metric(a, unit)}–${metric(b, unit)}`;
  const names =
    others.length > 3
      ? `the other ${others.length} values`
      : others.map((cell) => cell.name).join(", ");
  return {
    a,
    b,
    full: `${names} ${text}`,
    shown: others.length > 3 ? `others ${text}` : `${names} ${text}`,
  };
}

function Legend({ marks }) {
  return (
    <Stack {...row} sx={{ ...small, whiteSpace: "nowrap", flexWrap: "wrap" }}>
      {[
        ["Worse", marks.worse],
        ["Better", marks.better],
        ["Same", marks.base],
      ].map(([name, color]) => (
        <Stack key={name} direction="row" alignItems="center" gap={0.75}>
          <Mark shape="square" color={color} size={8} />
          <span>{name}</span>
        </Stack>
      ))}
    </Stack>
  );
}
Legend.propTypes = { marks: PropTypes.object.isRequired };

// A topic with a clear gap as a picture: the worse value and by how much,
// and every value's reading as a bar.
function GapTile({ entry, unit, units, to, splitName }) {
  const { topic, worst, cells } = entry;
  const valued = cells.filter((cell) => Number.isFinite(cell.value));
  const high =
    unit === "pct" ? 1 : Math.max(...valued.map((cell) => cell.value), 0) || 1;
  const width = (cell) =>
    Number.isFinite(cell.value) ? Math.min(100, (100 * cell.value) / high) : 0;
  const gap = gapWords(worst.gap, unit);
  const versus = `${metric(worst.value, unit)} vs ${metric(worst.rest, unit)}`;
  return (
    <Box
      component={RouterLink}
      to={to}
      aria-label={`${topic.name}: ${splitName} ${worst.name} is ${gap} worse than the rest of the topic`}
      sx={{
        display: "block",
        p: 1.5,
        border: "1px solid",
        borderColor: "status.danger.border",
        borderRadius: "8px",
        color: "text.primary",
        textDecoration: "none",
        minWidth: 0,
        "&:hover": { bgcolor: "action.hover" },
        "&:focus-visible": focusRing,
      }}
    >
      <Typography variant="s1" noWrap sx={{ fontWeight: 500 }}>
        {topic.name}
      </Typography>
      <Typography
        variant="m1"
        component="div"
        noWrap
        sx={{ color: "status.danger.fg", fontWeight: 600 }}
      >
        {`${worst.name} ↓${gap}`}
      </Typography>
      <Box
        sx={small}
        title={`${metric(worst.value, unit)} against ${metric(worst.rest, unit)} for the rest of the topic`}
      >
        {versus}
      </Box>
      <Stack gap={0.5} sx={{ mt: 1 }}>
        {cells.map((cell) => (
          <Box
            key={cell.v}
            title={`${topic.name} · ${cell.name} · ${metric(cell.value, unit)} · ${formatCount(cell.sessions)} ${units.many}`}
            sx={{
              display: "grid",
              gridTemplateColumns: "minmax(48px,90px) 1fr 44px",
              alignItems: "center",
              gap: 1,
              ...small,
            }}
          >
            <Box sx={ellipsis}>{cell.name}</Box>
            <Box
              sx={{ height: 8, bgcolor: "action.hover", borderRadius: "2px" }}
            >
              <Box
                sx={{
                  height: 1,
                  borderRadius: "2px",
                  width: `${width(cell)}%`,
                  bgcolor: (theme) =>
                    cell === worst
                      ? theme.palette.status.danger.solid
                      : alpha(seriesColor(theme, 0), 0.6),
                }}
              />
            </Box>
            <Box
              sx={{
                textAlign: "right",
                color: cell === worst ? "status.danger.fg" : "text.secondary",
                fontWeight: cell === worst ? 600 : 400,
              }}
            >
              {metric(cell.value, unit)}
            </Box>
          </Box>
        ))}
      </Stack>
    </Box>
  );
}
GapTile.propTypes = {
  entry: PropTypes.object.isRequired,
  unit: PropTypes.string,
  units: PropTypes.object.isRequired,
  to: PropTypes.string.isRequired,
  splitName: PropTypes.string.isRequired,
};

// Why a row's gap column reads as it does, for its tooltip.
function gapTipOf(entry, values, splitName, unit, units) {
  const { worst } = entry;
  if (worst)
    return `${splitName} ${worst.name}: ${gapWords(worst.gap, unit)} worse than the rest of the topic`;
  if (values.length === 1)
    return `Only one value of ${splitName} in this topic, so there is nothing to compare`;
  if (!values.length) return undefined;
  const low = metric(Math.min(...values), unit);
  const high = metric(Math.max(...values), unit);
  return `Values run from ${low} to ${high}. None is clearly worse than the rest of the topic on 30 or more ${units.many}.`;
}

// One value's dot on the axis, with its numbers in the tooltip.
function Dot({ cell, topic, splitName, unit, units, marks, scale }) {
  const mark = marks.of(cell);
  const size = mark.shape === "triangle" || mark.shape === "down" ? 13 : 10;
  const rest = Number.isFinite(cell.rest)
    ? ` (rest of this ${topic.is_other ? "row" : "topic"} ${metric(cell.rest, unit)})`
    : "";
  const notes = [
    cell.other && "many small values folded together, never called out",
    cell.tooFew && `too few ${units.many} to call out`,
  ].filter(Boolean);
  const tip = [
    topic.name,
    `${splitName}: ${cell.name}`,
    `${metric(cell.value, unit)}${rest}`,
    `${formatCount(cell.sessions)} ${units.many}${
      cell.measured < cell.sessions
        ? `, ${formatCount(cell.measured)} with a value`
        : ""
    }`,
    ...notes,
  ].join(" · ");
  let tone;
  if (cell.worse) tone = "worse";
  else if (cell.better) tone = "better";
  return (
    <Box
      component="span"
      data-tone={tone}
      title={tip}
      sx={{
        position: "absolute",
        bottom: 9 - size / 2 + 1,
        left: `${position(cell.value, scale)}%`,
        ml: `${-size / 2}px`,
        lineHeight: 0,
      }}
    >
      <Mark {...mark} size={size} />
    </Box>
  );
}
Dot.propTypes = {
  cell: PropTypes.object.isRequired,
  topic: PropTypes.object.isRequired,
  splitName: PropTypes.string.isRequired,
  unit: PropTypes.string,
  units: PropTypes.object.isRequired,
  marks: PropTypes.object.isRequired,
  scale: PropTypes.object.isRequired,
};

// A label on the axis that grows away from its anchor: to the left
// (`toLeft`) or to the right of `at` (%).
function AxisLabel({ at, toLeft, children, sx, title }) {
  return (
    <Box
      component="span"
      title={title}
      sx={{
        ...small,
        position: "absolute",
        top: 0,
        left: `${at}%`,
        transform: toLeft
          ? "translateX(calc(-100% + 5px))"
          : "translateX(-5px)",
        maxWidth: "48%",
        ...ellipsis,
        ...sx,
      }}
    >
      {children}
    </Box>
  );
}
AxisLabel.propTypes = {
  at: PropTypes.number.isRequired,
  toLeft: PropTypes.bool,
  children: PropTypes.node,
  sx: PropTypes.object,
  title: PropTypes.string,
};

// One topic: its dots on the shared axis, joined by its range, and its gap
// (the worse value and by how much) or how far apart its values are.
function DotRow({ entry, scale, unit, units, marks, to, splitName, compact }) {
  const { topic, cells, worst } = entry;
  const valued = cells.filter((cell) => Number.isFinite(cell.value));
  const values = valued.map((cell) => cell.value);
  const others = valued.filter((cell) => cell !== worst);
  const range = othersRange(others, unit);
  const worstLow = Boolean(worst && range && worst.value <= range.a);
  const labels = !compact && Boolean(worst);
  const start = values.length ? position(Math.min(...values), scale) : 0;
  const end = values.length ? position(Math.max(...values), scale) : 0;
  const said = worst
    ? `${worst.name} ${gapWords(worst.gap, unit)} worse`
    : entry.gapLabel || "no clear gap";
  // The sessions in no topic have no page to open.
  const link = to
    ? {
        component: RouterLink,
        to,
        "aria-label": `${topic.name}, ${said}`,
      }
    : {};
  return (
    <Box
      {...link}
      data-split-row={topic.id}
      sx={{
        display: "grid",
        gridTemplateColumns: GRID,
        alignItems: "center",
        columnGap: 1.5,
        px: 2,
        minHeight: compact ? 34 : 44,
        borderBottom: "1px solid",
        borderColor: "divider",
        color: to ? "text.primary" : "text.secondary",
        textDecoration: "none",
        ...(to && {
          "&:hover": { bgcolor: "action.hover" },
          "&:focus-visible": focusRing,
        }),
      }}
    >
      <Stack {...row} sx={{ minWidth: 0 }}>
        <Typography
          variant="s1"
          noWrap
          title={
            to
              ? topic.name
              : `${formatCount(entry.sessions)} ${units.many} in none of the topics`
          }
          sx={{ fontWeight: to ? 500 : 400 }}
        >
          {topic.name}
        </Typography>
        <Box component="span" sx={{ ...small, flexShrink: 0 }}>
          {metric(entry.value, unit)}
        </Box>
      </Stack>
      <Box
        sx={{ position: "relative", height: compact ? 18 : 34, minWidth: 0 }}
      >
        {values.length > 1 && (
          <Box
            sx={{
              position: "absolute",
              bottom: 8,
              height: 2,
              bgcolor: "divider",
              left: `${start}%`,
              width: `${Math.max(0.5, end - start)}%`,
            }}
          />
        )}
        {valued.map((cell) => (
          <Dot
            key={cell.v}
            cell={cell}
            topic={topic}
            splitName={splitName}
            unit={unit}
            units={units}
            marks={marks}
            scale={scale}
          />
        ))}
        {labels && (
          <AxisLabel
            at={position(worst.value, scale)}
            toLeft={worstLow}
            sx={{ color: "status.danger.fg", fontWeight: 600 }}
          >
            {`${worst.name} ${metric(worst.value, unit)}`}
          </AxisLabel>
        )}
        {labels && range && (
          <AxisLabel
            at={position(worstLow ? range.a : range.b, scale)}
            toLeft={!worstLow}
            title={range.full}
          >
            {range.shown}
          </AxisLabel>
        )}
      </Box>
      <Box
        sx={{ textAlign: "right", minWidth: 0 }}
        title={to ? gapTipOf(entry, values, splitName, unit, units) : undefined}
      >
        {worst ? (
          <Box
            component="span"
            sx={{
              display: "inline-flex",
              flexDirection: "column",
              alignItems: "flex-end",
              maxWidth: "100%",
              px: 0.75,
              py: 0.25,
              borderRadius: "4px",
              bgcolor: "status.danger.bg",
              color: "status.danger.fg",
              typography: "s3",
              lineHeight: "14px",
            }}
          >
            <Box component="span" sx={{ maxWidth: "100%", ...ellipsis }}>
              {worst.name}
            </Box>
            <Box
              component="span"
              sx={{ fontWeight: 600, whiteSpace: "nowrap" }}
            >
              {entry.gapLabel || `↓${gapWords(worst.gap, unit)}`}
            </Box>
          </Box>
        ) : (
          <Box component="span" sx={quiet}>
            {entry.gapLabel}
          </Box>
        )}
      </Box>
    </Box>
  );
}
DotRow.propTypes = {
  entry: PropTypes.object.isRequired,
  scale: PropTypes.object.isRequired,
  unit: PropTypes.string,
  units: PropTypes.object.isRequired,
  marks: PropTypes.object.isRequired,
  // The topic's page; none for the sessions in no topic.
  to: PropTypes.string,
  splitName: PropTypes.string.isRequired,
  compact: PropTypes.bool,
};

function Heading({ title, tip, children }) {
  return (
    <Stack
      {...row}
      flexWrap="wrap"
      justifyContent="space-between"
      sx={{ px: 2, pt: 1.5, pb: 1 }}
    >
      <Stack {...row} gap={0.75} sx={{ minWidth: 0 }}>
        <Typography component="h2" sx={titleStyle}>
          {title}
        </Typography>
        {tip && (
          <Tooltip title={tip} arrow describeChild>
            <Box
              component="span"
              tabIndex={0}
              aria-label="How split view is read"
              sx={{ display: "inline-flex", color: "text.tertiary" }}
            >
              <Iconify icon="solar:info-circle-linear" width={13} />
            </Box>
          </Tooltip>
        )}
      </Stack>
      {children}
    </Stack>
  );
}
Heading.propTypes = {
  title: PropTypes.string.isRequired,
  tip: PropTypes.string,
  children: PropTypes.node,
};

function Footer({ children }) {
  return (
    <Stack
      {...row}
      justifyContent="flex-end"
      sx={{ px: 2, py: 1, borderTop: "1px solid", borderColor: "divider" }}
    >
      {children}
    </Stack>
  );
}
Footer.propTypes = { children: PropTypes.node };

function BackToBars({ onBack }) {
  return (
    <Button
      size="small"
      onClick={onBack}
      title="Back to outcome bars (turns Split by off)"
    >
      Back to bars
    </Button>
  );
}
BackToBars.propTypes = { onBack: PropTypes.func.isRequired };

// The words a blocked split says: the server's reason and the way on.
function blockedMessage(blocked, splitName) {
  if (blocked.reason === "single_value_filter")
    return `${blocked.message} Remove the filter to compare every ${splitName} value, or split by an attribute that still varies.`;
  if (blocked.reason === "no_values")
    return `${blocked.message} Pick another attribute in Split by, or choose None.`;
  return blocked.message;
}

/**
 * A split the server could not draw: the filter keeps one value of the key,
 * no unit records the key, or the property can't be split. It says why and
 * offers a way on: other splits, removing the filter, or the bars.
 */
function Blocked({
  breakdown,
  title,
  splitName,
  onBack,
  onSplit,
  onRemoveFilter,
}) {
  const { blocked, property } = breakdown;
  const suggestions = blockedSuggestions(blocked, property?.key);
  const oneValue = blocked.reason === "single_value_filter";
  const none = blocked.reason === "no_values";
  return (
    <Box component="section" aria-label="Split view" sx={panel}>
      <Heading title={title} />
      <Box sx={{ px: 2, pb: 1.5 }}>
        <Typography variant="s1" color="text.secondary" role="status">
          {blockedMessage(blocked, splitName)}
        </Typography>
        {(oneValue || none) && (
          <Typography variant="s1" component="div" sx={{ ...quiet, mt: 1.5 }}>
            {oneValue ? `One value of ${splitName}` : "No values recorded"}
          </Typography>
        )}
        {suggestions.length > 0 && (
          <Stack {...row} flexWrap="wrap" sx={{ mt: 1.25 }}>
            <Typography variant="s1" sx={quiet}>
              Split by
            </Typography>
            {suggestions.map((item) => (
              <Button
                key={item.key}
                size="small"
                variant="outlined"
                // Titled as the Split by trigger titles the same key, with
                // its name and the picker's kind ("prompt_version (Prompt
                // version) · System").
                title={splitTriggerTip({
                  ...propertyFromSuggestion(item),
                  ...(item.type && { type: item.type }),
                })}
                onClick={() => onSplit(item)}
              >
                {cutMiddle(item.label || item.key, 28)}
              </Button>
            ))}
          </Stack>
        )}
      </Box>
      <Footer>
        {oneValue && onRemoveFilter && (
          <Button
            size="small"
            onClick={onRemoveFilter}
            title={`Remove the filter on ${splitName}`}
          >
            Remove filter
          </Button>
        )}
        <BackToBars onBack={onBack} />
      </Footer>
    </Box>
  );
}
Blocked.propTypes = {
  breakdown: PropTypes.object.isRequired,
  title: PropTypes.string.isRequired,
  splitName: PropTypes.string.isRequired,
  onBack: PropTypes.func.isRequired,
  onSplit: PropTypes.func.isRequired,
  onRemoveFilter: PropTypes.func,
};

function ValueKey({ valuesKey, marks, splitName }) {
  return (
    <Stack
      {...row}
      flexWrap="wrap"
      columnGap={1.75}
      rowGap={0.5}
      aria-label={`Values of ${splitName}`}
      sx={{ typography: "s1", color: "text.secondary" }}
    >
      {valuesKey.items.map((item) => (
        <Stack key={item.v} direction="row" alignItems="center" gap={0.625}>
          <Mark shape={item.shape} color={marks.shade(item)} />
          <span>{item.name}</span>
        </Stack>
      ))}
      {valuesKey.fold && (
        <Stack
          direction="row"
          alignItems="center"
          gap={0.625}
          title="Many small values folded together, never called out"
        >
          <Mark ring color={marks.base} />
          <span>{OTHER_NAME}</span>
        </Stack>
      )}
    </Stack>
  );
}
ValueKey.propTypes = {
  valuesKey: PropTypes.object.isRequired,
  marks: PropTypes.object.isRequired,
  splitName: PropTypes.string.isRequired,
};

function AxisHead({ scale, unit, splitName, property }) {
  return (
    <Box
      sx={{
        display: "grid",
        gridTemplateColumns: GRID,
        alignItems: "center",
        columnGap: 1.5,
        px: 2,
        py: 0.875,
        bgcolor: "background.neutral",
        borderTop: "1px solid",
        borderBottom: "1px solid",
        borderColor: "divider",
        ...small,
      }}
    >
      <Box
        component="span"
        title={`One dot per value of ${splitName} · ${splitBadge(property)}`}
      >
        Topic
      </Box>
      <Box sx={{ position: "relative", height: 16 }} aria-hidden="true">
        {scale.ticks.map((tick) => (
          <Box
            key={tick}
            component="span"
            sx={{
              position: "absolute",
              left: `${position(tick, scale)}%`,
              transform: "translateX(-50%)",
              color: "text.tertiary",
            }}
          >
            {metric(tick, unit)}
          </Box>
        ))}
      </Box>
      <Box sx={{ textAlign: "right" }} title={GAP_TIP}>
        Gap
      </Box>
    </Box>
  );
}
AxisHead.propTypes = {
  scale: PropTypes.object.isRequired,
  unit: PropTypes.string,
  splitName: PropTypes.string.isRequired,
  property: PropTypes.object,
};

// The one value of a split that has a single one, so nothing was compared;
// null where there are more (Other's small values are several).
function onlyValue(breakdown) {
  const held = (breakdown?.values ?? []).filter((value) => value.sessions > 0);
  if (held.some((value) => value.is_other)) return null;
  const named = held.filter((value) => !value.is_unset);
  return named.length === 1 ? named[0].label || named[0].v : null;
}

function QuietToggle({ count, open, compared, onToggle }) {
  const words = `${formatCount(count)} ${count === 1 ? "topic" : "topics"}${compared ? ": no big difference" : ""}`;
  return (
    <ButtonBase
      onClick={onToggle}
      aria-expanded={open}
      title="Their dots sit together"
      sx={{
        display: "flex",
        width: 1,
        justifyContent: "flex-start",
        gap: 1,
        px: 2,
        py: 1,
        borderBottom: open ? "1px solid" : 0,
        borderColor: "divider",
        typography: "s1",
        "&:hover": { bgcolor: "action.hover" },
        "&.Mui-focusVisible": focusRing,
      }}
    >
      <Iconify
        icon={
          open ? "solar:alt-arrow-up-linear" : "solar:alt-arrow-down-linear"
        }
        width={13}
      />
      <Box component="span" sx={{ fontWeight: 500 }}>
        {words}
      </Box>
      <Box component="span" sx={{ ml: "auto", color: "primary.main" }}>
        {open ? "Hide" : "Show"}
      </Box>
    </ButtonBase>
  );
}
QuietToggle.propTypes = {
  count: PropTypes.number.isRequired,
  open: PropTypes.bool,
  // False where the split has one value: nothing was compared.
  compared: PropTypes.bool,
  onToggle: PropTypes.func.isRequired,
};

/**
 * Split view: each topic's values as dots on one axis, the topics with a
 * clear gap first (as pictures, then as rows with their gap), and the
 * others folded under "N topics: no big difference".
 */
export default function LiveSplitView({
  breakdown,
  topics,
  withOther = true,
  measure,
  lens,
  units = { one: "session", many: "sessions" },
  topicPath,
  filterCount = 0,
  keyFiltered = false,
  onBack,
  onSplit,
  onRemoveFilter,
}) {
  const [showQuiet, setShowQuiet] = useState(false);
  const valuesKey = valueKey(breakdown);
  const marks = useMarks(valuesKey);
  const property = breakdown?.property ?? {};
  const splitName = String(property.label || property.key || "");
  const title = `${lens?.name ?? "Topics"} · ${measure?.label ?? "Measure"} by ${splitName}`;
  if (breakdown?.blocked)
    return (
      <Blocked
        breakdown={breakdown}
        title={title}
        splitName={splitName}
        onBack={onBack}
        onSplit={onSplit}
        onRemoveFilter={onRemoveFilter}
      />
    );
  const unit = measure?.unit;
  const rows = splitRows(breakdown, topics, measure);
  const hot = rows.filter((entry) => !entry.quiet);
  const calm = rows.filter((entry) => entry.quiet);
  const rest = withOther ? restRow(breakdown, lens?.id, measure) : null;
  const scale = splitScale(rest ? [...rows, rest] : rows, unit);
  const only = onlyValue(breakdown);
  const clear = unit === "pct" ? "8 points" : "12%";
  const notes = splitNotes(breakdown);
  if (MULTI_KEY.test(property.key ?? "")) notes.push(MULTI_NOTE);
  const scope = scopeLine(breakdown, filterCount, units, keyFiltered);
  const tip = `One dot per value of ${splitName}. Red is clearly worse than the rest of the same topic, green clearly better. A value turns red when it is ${clear} or more worse than the other values of the same topic, on 30 or more ${units.many}. ${OTHER_NAME} and Not set are never called out.`;
  const dotRow = (entry, compact) => (
    <DotRow
      key={entry.topic.id}
      entry={entry}
      scale={scale}
      unit={unit}
      units={units}
      marks={marks}
      splitName={splitName}
      to={entry === rest ? undefined : topicPath(entry.topic)}
      compact={compact}
    />
  );
  return (
    <Box component="section" aria-label="Split view" sx={panel}>
      <Heading title={title} tip={tip}>
        <Legend marks={marks} />
      </Heading>
      <Stack gap={0.5} sx={{ px: 2, pb: 1 }}>
        {scope && (
          <Stack
            {...row}
            gap={0.75}
            title={scope.tip}
            data-testid="split-scope"
            sx={{ typography: "s1", color: "text.secondary" }}
          >
            <Iconify icon="solar:filter-linear" width={13} />
            <span>
              <Box
                component="b"
                sx={{ fontWeight: 600, color: "text.primary" }}
              >
                {scope.count}
              </Box>
              {scope.text}
            </span>
          </Stack>
        )}
        {notes.length > 0 && (
          <Typography variant="s1" sx={quiet}>
            {notes.join(" ")}
          </Typography>
        )}
        {(valuesKey.marked || valuesKey.fold) && (
          <ValueKey valuesKey={valuesKey} marks={marks} splitName={splitName} />
        )}
      </Stack>
      {hot.length > 0 ? (
        <Box
          sx={{
            display: "grid",
            gap: 1.5,
            px: 2,
            pb: 1.5,
            gridTemplateColumns: {
              xs: "minmax(0,1fr)",
              md: `repeat(${Math.min(TILES, hot.length)},minmax(0,1fr))`,
            },
          }}
        >
          {hot.slice(0, TILES).map((entry) => (
            <GapTile
              key={entry.topic.id}
              entry={entry}
              unit={unit}
              units={units}
              splitName={splitName}
              to={topicPath(entry.topic)}
            />
          ))}
        </Box>
      ) : (
        <Typography variant="s1" sx={{ ...quiet, px: 2, pb: 1.5 }}>
          {only === null
            ? "No clear gap"
            : `Only one ${splitName} in this period (${only}), so there is nothing to compare`}
        </Typography>
      )}
      <Box sx={{ overflowX: "auto" }}>
        <Box sx={{ minWidth: 520 }}>
          <AxisHead
            scale={scale}
            unit={unit}
            splitName={splitName}
            property={property}
          />
          {hot.map((entry) => dotRow(entry, false))}
          {calm.length > 0 && (
            <QuietToggle
              count={calm.length}
              open={showQuiet}
              compared={only === null}
              onToggle={() => setShowQuiet((open) => !open)}
            />
          )}
          {showQuiet && calm.map((entry) => dotRow(entry, true))}
          {/* Those in none of the topics, so the values' counts add up. */}
          {rest && dotRow(rest, true)}
        </Box>
      </Box>
      <Footer>
        <BackToBars onBack={onBack} />
      </Footer>
    </Box>
  );
}
LiveSplitView.propTypes = {
  /** The split read (E14): its property, values, rows or why it is blocked. */
  breakdown: PropTypes.object.isRequired,
  /** The topics the page shows, joined to the split's rows by id. */
  topics: PropTypes.array.isRequired,
  /** Draws the sessions in none of the topics too (not while searching). */
  withOther: PropTypes.bool,
  measure: PropTypes.object,
  lens: PropTypes.object,
  /** What the project counts: {one, many}. */
  units: PropTypes.object,
  topicPath: PropTypes.func.isRequired,
  /** How many filters narrow the page; a filtered split says so. */
  filterCount: PropTypes.number,
  // A filter is on the split's own key: its tip says how many values it kept.
  keyFiltered: PropTypes.bool,
  /** Turns Split by off. */
  onBack: PropTypes.func.isRequired,
  /** Splits by a suggestion ({key, label}). */
  onSplit: PropTypes.func.isRequired,
  /** Removes the filters on the split key, when one blocks the split. */
  onRemoveFilter: PropTypes.func,
};
