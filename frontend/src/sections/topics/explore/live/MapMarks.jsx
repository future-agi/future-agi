import React from "react";
import PropTypes from "prop-types";
import { Box, ButtonBase, Typography } from "@mui/material";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { OUTCOME_KEYS } from "./mapScale";
import {
  cardSpot,
  dotLayers,
  failedWords,
  formatDay,
  groupName,
  percent,
} from "./mapLayers";

// The marks of the live conversation map that are not halos: the dots
// (hollow when placed since the nightly refresh), the group labels and the
// hover cards over a dot or a group.

// A three-pixel paper-coloured halo around the text, so a label reads over
// dots and grid lines without a box.
function textHalo(theme) {
  const paper = theme.palette.background.paper;
  return [
    `-1px -1px 0 ${paper}`,
    `1px -1px 0 ${paper}`,
    `-1px 1px 0 ${paper}`,
    `1px 1px 0 ${paper}`,
    `0 0 4px ${paper}`,
  ].join(", ");
}

function Dot({ color, size = 8 }) {
  return (
    <Box
      component="span"
      aria-hidden="true"
      sx={{
        width: size,
        height: size,
        borderRadius: "50%",
        flexShrink: 0,
        alignSelf: "center",
        bgcolor: color,
      }}
    />
  );
}

Dot.propTypes = {
  color: PropTypes.string.isRequired,
  size: PropTypes.number,
};

const BACKGROUND = {
  emerging: "status.discovery.bg",
  added: "action.hover",
};

/** One label: plain text on a paper-coloured text halo; a suggested group
 * or a topic still sorting is a small callout. */
export function MapLabel({
  label,
  dim,
  unit,
  unitOne,
  onClick,
  onHover,
  pointer = null,
  selecting,
}) {
  const { kind, name, count, group, whole, left, top } = label;
  const { topic } = group;
  const callout = kind === "emerging" || kind === "added";
  const since = topic.since ? ` · ${topic.since}` : "";
  const what = kind === "lobe" ? `${name}, failing part` : name;
  const moving = kind === "move";
  const grew = label.badge ? `, ${label.badge.text}` : "";
  const word = count === 1 && unitOne ? unitOne : unit;
  return (
    <ButtonBase
      aria-label={
        moving ? name : `${what}, ${formatCount(count)} ${word}${grew}`
      }
      aria-pressed={kind === "lobe" ? undefined : Boolean(label.selected)}
      onClick={onClick}
      onMouseEnter={() => onHover(label)}
      onMouseLeave={() => onHover(null)}
      onFocus={() => onHover(label)}
      onBlur={() => onHover(null)}
      {...pointer}
      // Not in sx: that writes a new CSS rule for every place it is in, some
      // hundred a second while the map turns.
      style={{ left, top }}
      sx={{
        position: "absolute",
        // A button has the browser's own font, not the page's.
        fontFamily: "inherit",
        gap: 0.75,
        px: callout ? 0.75 : 0,
        borderRadius: 0.5,
        alignItems: "baseline",
        whiteSpace: "nowrap",
        pointerEvents: selecting ? "none" : undefined,
        opacity: dim ? 0.4 : 1,
        textShadow: callout ? "none" : textHalo,
        bgcolor: BACKGROUND[kind] ?? "transparent",
        "&:focus-visible": {
          outline: (t) => `2px solid ${t.palette.border.focus}`,
        },
      }}
    >
      {kind === "lobe" && <Dot color="status.danger.solid" />}
      <Typography
        component="span"
        variant="s1"
        sx={{
          fontWeight: dim ? 400 : 500,
          color: kind === "emerging" ? "status.discovery.fg" : "text.primary",
        }}
      >
        {label.said ?? name}
      </Typography>
      {kind === "emerging" && (
        <Typography
          component="span"
          variant="s3"
          sx={{ color: "status.discovery.fg" }}
        >
          Suggested · {formatCount(count)}
          {since}
        </Typography>
      )}
      {kind === "added" && (
        <Typography component="span" variant="s3" color="text.secondary">
          Sorting
        </Typography>
      )}
      {!callout && !moving && (
        <Typography
          component="span"
          variant="s3"
          color="text.secondary"
          sx={{ fontVariantNumeric: "tabular-nums" }}
        >
          {formatCount(count)}
        </Typography>
      )}
      {kind === "group" && topic.flags?.new && (
        <Typography
          component="span"
          variant="s3"
          sx={{ color: "status.discovery.fg", fontWeight: 500 }}
        >
          New{since}
        </Typography>
      )}
      {label.badge && (
        <Typography
          component="span"
          variant="s3"
          title={
            label.badge.up
              ? `Grew by 30% or more against last week, compared with the other ${unit}`
              : "Smaller because suggested groups were split out of it"
          }
          // More people asking is no fault: grey, as in the group's panel.
          sx={{ color: "text.secondary", fontWeight: 500 }}
        >
          {label.badge.text}
        </Typography>
      )}
      {whole && (
        <Box
          component="span"
          sx={{ display: "inline-flex", alignItems: "center", gap: 0.5 }}
        >
          <Dot color="status.danger.solid" size={6} />
          <Typography component="span" variant="s3" color="text.secondary">
            {percent(whole.whole_share ?? 0.9)} {whole.name}
          </Typography>
        </Box>
      )}
    </ButtonBase>
  );
}

MapLabel.propTypes = {
  label: PropTypes.object.isRequired,
  dim: PropTypes.bool,
  unit: PropTypes.string.isRequired,
  // The unit for a count of one ("1 call"); else `unit`.
  unitOne: PropTypes.string,
  onClick: PropTypes.func.isRequired,
  onHover: PropTypes.func.isRequired,
  // What a press and a move on it do to the map under it.
  pointer: PropTypes.object,
  selecting: PropTypes.bool,
};

/** The outcome mix of a group as one thin bar, in the project's words. */
function MixBar({ mix, labels, colors }) {
  const total = OUTCOME_KEYS.reduce((sum, key) => sum + (mix[key] ?? 0), 0);
  if (!total) return null;
  const parts = OUTCOME_KEYS.filter((key) => mix[key] > 0);
  const word = (key) => `${labels[key] ?? key} ${percent(mix[key] / total)}`;
  const words = parts.map(word);
  return (
    <Box
      role="img"
      aria-label={words.join(", ")}
      sx={{
        display: "flex",
        height: 6,
        mt: 0.75,
        borderRadius: 0.5,
        overflow: "hidden",
      }}
    >
      {parts.map((key) => (
        <Box key={key} sx={{ flex: mix[key], bgcolor: colors[key] }} />
      ))}
    </Box>
  );
}

MixBar.propTypes = {
  mix: PropTypes.object.isRequired,
  labels: PropTypes.object.isRequired,
  colors: PropTypes.object.isRequired,
};

const CARD = {
  position: "absolute",
  pointerEvents: "none",
  zIndex: 2,
  width: 280,
  maxWidth: "90%",
  p: 1.5,
  bgcolor: "background.paper",
  border: "1px solid",
  borderColor: "divider",
  borderRadius: 1,
  boxShadow: (t) => t.customShadows?.dropdown,
};

/** The card over a dot: its group, then how it ended, its day and the value
 * being coloured (never cut), its summary, and what it stands for. */
export function PointCard({ hover, frame, avoid, describe, meta, color }) {
  const { point, group, at } = hover;
  const labels = meta.outcome_labels ?? {};
  const unit = meta.unit_label?.many ?? "sessions";
  const one = meta.unit_label?.one ?? "session";
  // What this very dot stands for: not every dot stands for as many.
  const stands = Math.round(point.sessions ?? meta.sessions_per_point ?? 1);
  const ended = labels[point.outcome] ?? point.outcome;
  const bits = [
    point.outcome === "unclear" ? null : ended,
    formatDay(point.date ?? point.day),
    describe ? describe(point) : null,
  ];
  const spot = cardSpot(at, [280, 160], frame, avoid);
  return (
    <Box sx={CARD} style={spot}>
      <Box sx={{ display: "flex", alignItems: "center", gap: 0.75 }}>
        <Dot color={color} />
        <Typography variant="s3" color="text.secondary" noWrap>
          {groupName(group.topic)}
        </Typography>
      </Box>
      <Typography variant="s3" color="text.secondary" component="div">
        {bits.filter(Boolean).join(" · ")}
      </Typography>
      <Typography
        variant="s1"
        sx={{
          mt: 0.5,
          display: "-webkit-box",
          WebkitLineClamp: 6,
          WebkitBoxOrient: "vertical",
          overflow: "hidden",
        }}
      >
        {point.label}
      </Typography>
      <Typography variant="s3" color="text.disabled" sx={{ mt: 0.75 }}>
        {stands > 1
          ? `This dot ≈ ${formatCount(stands)} ${unit} like this. `
          : ""}
        Click to read the {one}.
      </Typography>
    </Box>
  );
}

PointCard.propTypes = {
  hover: PropTypes.object.isRequired,
  frame: PropTypes.object.isRequired,
  avoid: PropTypes.array,
  describe: PropTypes.func,
  meta: PropTypes.object.isRequired,
  color: PropTypes.string.isRequired,
};

/** The card over a group's label or halo: its size, how much of it
 * failed, its outcome mix, and what a click does. */
export function GroupCard({ hover, frame, avoid, meta, color, colors }) {
  const { group, lobe, at } = hover;
  const unit = meta.unit_label?.many ?? "sessions";
  const labels = meta.outcome_labels ?? {};
  const size = lobe ? lobe.size : group.topic.size;
  const mix = lobe ? lobe.outcome_mix : group.topic.outcomeMix;
  const failed = failedWords(
    lobe ? { outcomeMix: mix, size } : group.topic,
    labels,
  );
  const words = lobe ? null : group.topic.words;
  const spot = cardSpot(at, [280, 104], frame, avoid);
  return (
    <Box sx={CARD} style={spot}>
      <Box sx={{ display: "flex", alignItems: "center", gap: 0.75 }}>
        <Dot color={lobe ? "status.danger.solid" : color} />
        <Typography variant="s1" sx={{ fontWeight: 500 }} noWrap>
          {lobe ? lobe.name : groupName(group.topic)}
        </Typography>
      </Box>
      {words && (
        <Typography variant="s3" color="text.secondary" component="div">
          Common words: {words}
        </Typography>
      )}
      {Number.isFinite(size) && (
        <Typography variant="s1" sx={{ mt: 0.5 }}>
          {formatCount(size)} {unit}
          {failed && ` · ${failed}`}
        </Typography>
      )}
      {mix && <MixBar mix={mix} labels={labels} colors={colors} />}
      <Typography variant="s3" color="text.disabled" sx={{ mt: 0.75 }}>
        Click to see what this group means.
      </Typography>
    </Box>
  );
}

GroupCard.propTypes = {
  hover: PropTypes.object.isRequired,
  frame: PropTypes.object.isRequired,
  avoid: PropTypes.array,
  meta: PropTypes.object.isRequired,
  color: PropTypes.string.isRequired,
  colors: PropTypes.object.isRequired,
};

/** A group's dots: filled, or hollow when placed since the nightly
 * refresh; a dot outside an isolated legend item draws at 12%. */
export function MapDots({ points, colorOf, size, opacityOf }) {
  const layers = dotLayers(points, colorOf, size, opacityOf);
  return layers.map((layer) => (
    <path
      key={layer.key}
      d={layer.d}
      stroke={layer.color}
      fill="none"
      strokeLinecap="round"
      strokeWidth={layer.hollow ? 1.3 : size}
      opacity={layer.opacity}
    />
  ));
}

MapDots.propTypes = {
  points: PropTypes.array.isRequired,
  colorOf: PropTypes.func.isRequired,
  size: PropTypes.number.isRequired,
  opacityOf: PropTypes.func,
};
