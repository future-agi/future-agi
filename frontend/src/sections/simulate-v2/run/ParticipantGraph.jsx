/*
  One picture of a multi-agent call: the caller, the coordinator and each
  worker left to right, a ring on whoever is speaking or working, and an
  arrow for each hand-off (dashed on the way back). The live strip and the
  Participants view both draw it, so names, order, colours and arrows agree.
    compact: smaller people, for a strip above something else.
    live:    the ring pulses, the newest hand-off flows, a Live tag shows.
  Picking a person calls onSelect(id); picking them again calls it with null.
*/
import PropTypes from "prop-types";
import { alpha, useTheme } from "@mui/material/styles";
import { Box, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { dash, pulse } from "../components/primitives";

const SIZES = {
  regular: { col: 132, avatar: 36 },
  compact: { col: 120, avatar: 28 },
};

const initialsOf = (name = "") =>
  name
    .split(/\s+/)
    .map((w) => w[0])
    .filter(Boolean)
    .slice(0, 2)
    .join("")
    .toUpperCase();

function Arrows({ nodes, markers, height, col, live, hot, colors }) {
  const index = Object.fromEntries(nodes.map((n, i) => [n.id, i]));
  const cx = (id) => (index[id] + 0.5) * col;
  return (
    <svg
      width={nodes.length * col}
      height={height}
      style={{ position: "absolute", left: 0, top: 0, overflow: "visible" }}
      aria-hidden
    >
      {markers.map((m, i) => {
        if (index[m.from] == null || index[m.to] == null) return null;
        const back = m.kind !== "handoff";
        const d = Math.abs(index[m.to] - index[m.from]);
        const dir = index[m.to] > index[m.from] ? 1 : -1;
        const x1 = cx(m.from) + dir * (back ? -8 : 8);
        const x2 = cx(m.to) - dir * (back ? -8 : 8);
        const y = height - 2;
        const k = 12 + 10 * d + (back ? 8 : 0);
        const c = colors[m.kind];
        const flowing = live && hot === m;
        return (
          <g key={`${m.kind}-${m.from}-${m.to}-${i}`}>
            <Box
              component="path"
              d={`M${x1} ${y} C${x1} ${y - k} ${x2} ${y - k} ${x2} ${y - 5}`}
              fill="none"
              stroke={c}
              strokeWidth="1.5"
              strokeDasharray={back || flowing ? "4 3" : undefined}
              sx={flowing ? { animation: `${dash} 1s linear infinite` } : null}
            />
            <path d={`M${x2} ${y} l-3.5 -6 h7 z`} fill={c}>
              <title>{m.label}</title>
            </path>
          </g>
        );
      })}
    </svg>
  );
}
Arrows.propTypes = {
  nodes: PropTypes.array,
  markers: PropTypes.array,
  height: PropTypes.number,
  col: PropTypes.number,
  live: PropTypes.bool,
  hot: PropTypes.object,
  colors: PropTypes.object,
};

function Person({ node, state, size, picked, onSelect }) {
  const theme = useTheme();
  const active = state === "Speaking" || state === "Working";
  const bad = state === "No answer";
  const tone = bad
    ? theme.palette.error.main
    : node.kind === "caller"
      ? theme.palette.text.secondary
      : theme.palette.primary.main;
  const { col, avatar } = size;
  return (
    <Stack
      component={onSelect ? "button" : "div"}
      type={onSelect ? "button" : undefined}
      aria-pressed={onSelect ? !!picked : undefined}
      onClick={onSelect}
      alignItems="center"
      sx={{
        width: col,
        minWidth: 0,
        p: 0,
        border: 0,
        bgcolor: "transparent",
        font: "inherit",
        color: "inherit",
        cursor: onSelect ? "pointer" : "default",
        outline: "none",
        "&:focus-visible .pg-name": {
          outline: "2px solid",
          outlineColor: "primary.main",
        },
        "&:hover .pg-name": onSelect ? { bgcolor: "action.hover" } : null,
      }}
    >
      <Box sx={{ position: "relative", width: avatar, height: avatar }}>
        {(active || bad) && (
          <Box
            sx={{
              position: "absolute",
              inset: -4,
              borderRadius: "50%",
              border: "2px solid",
              borderColor: tone,
              animation: active ? `${pulse} 1.4s ease-in-out infinite` : "none",
            }}
          />
        )}
        <Box
          sx={{
            width: avatar,
            height: avatar,
            borderRadius: "50%",
            display: "grid",
            placeItems: "center",
            bgcolor: alpha(tone, state === "Idle" ? 0.06 : 0.12),
            color: state === "Idle" ? "text.disabled" : tone,
            typography: "s2",
            fontWeight: 600,
          }}
        >
          {node.kind === "caller" ? (
            <Iconify icon="solar:user-linear" width={avatar / 2} />
          ) : (
            initialsOf(node.name)
          )}
        </Box>
      </Box>
      <Typography
        noWrap
        className="pg-name"
        sx={{
          typography: "s3",
          fontWeight: 600,
          mt: 0.75,
          px: 0.75,
          borderRadius: "4px",
          maxWidth: col - 12,
          bgcolor: picked ? "action.selected" : "transparent",
          color: state === "Idle" ? "text.tertiary" : "text.primary",
        }}
      >
        {node.name}
      </Typography>
      <Typography
        sx={{
          typography: "s3",
          color: bad ? "error.main" : "text.tertiary",
        }}
      >
        {state}
      </Typography>
    </Stack>
  );
}
Person.propTypes = {
  node: PropTypes.object,
  state: PropTypes.string,
  size: PropTypes.object,
  picked: PropTypes.bool,
  onSelect: PropTypes.func,
};

export default function ParticipantGraph({
  nodes,
  arrows,
  states,
  reach = 1,
  hot = null,
  live = false,
  compact = false,
  hideTag = false,
  selected = null,
  onSelect,
}) {
  const theme = useTheme();
  const size = SIZES[compact ? "compact" : "regular"];
  const arcH = Math.round(0.75 * (28 + 10 * reach)) + 8;
  const colors = {
    handoff: theme.palette.primary.main,
    return: alpha(theme.palette.text.secondary, 0.8),
    timeout: theme.palette.error.main,
  };
  return (
    <Stack direction="row" alignItems="flex-start">
      <Box sx={{ flex: 1, minWidth: 0, overflowX: "auto", pt: 0.5 }}>
        <Box
          sx={{
            position: "relative",
            width: nodes.length * size.col,
            pt: `${arcH + 4}px`,
          }}
        >
          <Arrows
            nodes={nodes}
            markers={arrows}
            height={arcH}
            col={size.col}
            live={live}
            hot={hot}
            colors={colors}
          />
          <Stack direction="row">
            {nodes.map((n) => (
              <Person
                key={n.id}
                node={n}
                size={size}
                state={states[n.id] || "Idle"}
                picked={selected === n.id}
                onSelect={
                  onSelect && (() => onSelect(selected === n.id ? null : n.id))
                }
              />
            ))}
          </Stack>
        </Box>
      </Box>
      {!hideTag && (
        <Stack
          direction="row"
          alignItems="center"
          spacing={0.625}
          sx={{ pt: 0.5, flexShrink: 0 }}
        >
          <Box
            sx={{
              width: 6,
              height: 6,
              borderRadius: "50%",
              bgcolor: live ? "status.success.solid" : "text.tertiary",
            }}
          />
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            {live ? "Live" : "Ended"}
          </Typography>
        </Stack>
      )}
    </Stack>
  );
}
ParticipantGraph.propTypes = {
  nodes: PropTypes.array.isRequired,
  arrows: PropTypes.array.isRequired,
  /* id → Idle | Speaking | Waiting | Working | Done | No answer */
  states: PropTypes.object.isRequired,
  /* The longest hop, in people, sets how tall the arcs are. */
  reach: PropTypes.number,
  /* The hand-off that is flowing right now. */
  hot: PropTypes.object,
  live: PropTypes.bool,
  compact: PropTypes.bool,
  /* Leave out the Live / Ended tag. */
  hideTag: PropTypes.bool,
  selected: PropTypes.string,
  onSelect: PropTypes.func,
};
