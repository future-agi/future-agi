/*
  The live view of a multi-agent run: the caller, the coordinator and each
  worker left to right, a ring on whoever is speaking or working, an arrow
  for each hand-off as it happens — and the conversation underneath, with the
  hand-offs where they fell. The people are drawn from the same data as the
  call player's lanes (callTimeline.js trackOf), so the two never disagree.
*/
import PropTypes from "prop-types";
import { useEffect, useMemo, useRef } from "react";
import { alpha, useTheme } from "@mui/material/styles";
import { Box, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { dash, pulse } from "../../components/primitives";
import { timelineOf, trackAt } from "./callTimeline";
import useParticipantTrack from "./useParticipantTrack";

const COL = 132;
const AVATAR = 36;

const initialsOf = (name = "") =>
  name
    .split(/\s+/)
    .map((w) => w[0])
    .filter(Boolean)
    .slice(0, 2)
    .join("")
    .toUpperCase();

/* The hand-off arrows, over the avatars: out on a curve, back on a wider one. */
function Arrows({ nodes, markers, height, live, hot, colors }) {
  const index = Object.fromEntries(nodes.map((n, i) => [n.id, i]));
  const cx = (id) => (index[id] + 0.5) * COL;
  return (
    <svg
      width={nodes.length * COL}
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
          <g key={`${m.kind}-${m.to}-${i}`}>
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
  live: PropTypes.bool,
  hot: PropTypes.object,
  colors: PropTypes.object,
};

function Person({ node, state }) {
  const theme = useTheme();
  const active = state === "Speaking" || state === "Working";
  const bad = state === "No answer";
  const tone = bad
    ? theme.palette.error.main
    : node.kind === "caller"
      ? theme.palette.text.secondary
      : theme.palette.primary.main;
  return (
    <Stack alignItems="center" sx={{ width: COL, minWidth: 0 }}>
      <Box sx={{ position: "relative", width: AVATAR, height: AVATAR }}>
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
            width: AVATAR,
            height: AVATAR,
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
            <Iconify icon="solar:user-linear" width={18} />
          ) : (
            initialsOf(node.name)
          )}
        </Box>
      </Box>
      <Typography
        noWrap
        sx={{
          typography: "s3",
          fontWeight: 600,
          mt: 0.75,
          maxWidth: COL - 12,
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
Person.propTypes = { node: PropTypes.object, state: PropTypes.string };

function Bubble({ turn, who }) {
  const isAgent = turn.role === "agent";
  const isActor = turn.role === "actor";
  return (
    <Stack
      direction="row"
      sx={{ justifyContent: isAgent ? "flex-end" : "flex-start" }}
    >
      <Box
        sx={{
          maxWidth: "76%",
          px: 1.75,
          py: 1.125,
          borderRadius: "8px",
          border: isActor ? "1px dashed" : "1px solid",
          borderColor: (t) =>
            turn.failed
              ? "status.danger.border"
              : isAgent
                ? alpha(t.palette.primary.main, 0.3)
                : isActor
                  ? t.palette.text.disabled
                  : t.palette.divider,
          bgcolor: isAgent ? "status.discovery.bg" : "background.paper",
        }}
      >
        <Typography
          sx={{
            typography: "s3",
            fontWeight: 600,
            mb: 0.25,
            color: isAgent ? "primary.main" : "text.tertiary",
          }}
        >
          {who}
        </Typography>
        <Typography
          sx={{
            typography: "s2",
            ...(isActor && { fontStyle: "italic", color: "text.secondary" }),
          }}
        >
          {turn.text}
        </Typography>
      </Box>
    </Stack>
  );
}
Bubble.propTypes = { turn: PropTypes.object, who: PropTypes.string };

function HandoffRow({ marker }) {
  const color =
    marker.kind === "timeout"
      ? "error.main"
      : marker.kind === "return"
        ? "text.tertiary"
        : "primary.main";
  return (
    <Stack direction="row" alignItems="center" spacing={1.25}>
      <Box sx={{ flex: 1, borderTop: "1px solid", borderColor: "divider" }} />
      <Stack direction="row" alignItems="center" spacing={0.5} sx={{ color }}>
        <Iconify
          icon={
            marker.kind === "timeout"
              ? "solar:clock-circle-linear"
              : "solar:arrow-right-linear"
          }
          width={14}
        />
        <Typography sx={{ typography: "s3", fontWeight: 600, color }}>
          {marker.label}
        </Typography>
      </Stack>
      <Box sx={{ flex: 1, borderTop: "1px solid", borderColor: "divider" }} />
    </Stack>
  );
}
HandoffRow.propTypes = { marker: PropTypes.object };

export default function MultiStage({ task, stepIndex, live }) {
  const theme = useTheme();
  const scrollRef = useRef(null);
  const steps = useMemo(
    () => (live ? task.steps.slice(0, stepIndex + 1) : task.steps),
    [live, task.steps, stepIndex],
  );
  const { turns, total } = useMemo(
    () => timelineOf(steps, task.callLog?.calls),
    [steps, task.callLog?.calls],
  );
  const fullTrack = useParticipantTrack(task);
  const track = useMemo(() => trackAt(fullTrack, total), [fullTrack, total]);

  const callerName = task.persona?.name || "Caller";
  const coordName = fullTrack?.coordinator.name || "Agent";
  const nodes = useMemo(
    () => [
      { id: "caller", kind: "caller", name: callerName },
      {
        id: fullTrack?.coordinator.id || "agent",
        kind: "coordinator",
        name: coordName,
      },
      ...(fullTrack?.workers || []).map((w) => ({
        id: w.id,
        kind: "worker",
        name: w.name,
      })),
    ],
    [fullTrack, callerName, coordName],
  );

  const lastTurn = turns[turns.length - 1];
  const working = (track?.workers || []).filter((w) => !w.done);
  const stateOf = (n) => {
    if (n.kind === "worker") {
      const w = track?.workers.find((x) => x.id === n.id);
      if (!w) return "Idle";
      if (w.done) return w.state === "timeout" ? "No answer" : "Done";
      return "Working";
    }
    if (!live) return "Idle";
    if (n.kind === "caller")
      return lastTurn && lastTurn.role !== "agent" ? "Speaking" : "Idle";
    return lastTurn?.role === "agent"
      ? "Speaking"
      : working.length
        ? "Waiting"
        : "Idle";
  };

  /* Arrows: the caller's ask, then each hand-off and return as it fell. */
  const arrows = useMemo(
    () => [
      ...(turns.length
        ? [
            {
              kind: "handoff",
              from: "caller",
              to: nodes[1].id,
              label: `${callerName} → ${coordName}`,
            },
          ]
        : []),
      ...(track?.markers || []),
    ],
    [turns.length, track, nodes, callerName, coordName],
  );
  const hot = [...arrows].reverse().find((m) => m.kind === "handoff" && m.at);
  const hotLive = hot && working.some((w) => w.id === hot.to) ? hot : null;
  const reach = Math.max(
    1,
    ...(fullTrack?.markers || []).map((m) =>
      Math.abs(
        nodes.findIndex((n) => n.id === m.to) -
          nodes.findIndex((n) => n.id === m.from),
      ),
    ),
  );
  const arcH = Math.round(0.75 * (28 + 10 * reach)) + 8;
  const colors = {
    handoff: theme.palette.primary.main,
    return: alpha(theme.palette.text.secondary, 0.8),
    timeout: theme.palette.error.main,
  };

  /* The conversation with the hand-offs where they fell. */
  const items = useMemo(
    () =>
      [
        ...turns.map((u) => ({ at: u.start, turn: u })),
        ...(track?.markers || []).map((m) => ({ at: m.at, marker: m })),
      ].sort((a, b) => a.at - b.at),
    [turns, track],
  );
  useEffect(() => {
    scrollRef.current?.scrollTo({ top: 999999, behavior: "smooth" });
  }, [items.length]);

  return (
    <Box
      sx={{
        flex: 1,
        minHeight: 0,
        display: "flex",
        flexDirection: "column",
        bgcolor: "background.neutral",
      }}
    >
      <Stack
        direction="row"
        alignItems="flex-start"
        sx={{
          px: 2.5,
          pt: 1.5,
          pb: 1.25,
          borderBottom: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
        }}
      >
        <Box sx={{ flex: 1, minWidth: 0, overflowX: "auto", pt: 0.5 }}>
          <Box
            sx={{
              position: "relative",
              width: nodes.length * COL,
              pt: `${arcH + 4}px`,
            }}
          >
            <Arrows
              nodes={nodes}
              markers={arrows}
              height={arcH}
              live={!!live}
              hot={hotLive}
              colors={colors}
            />
            <Stack direction="row">
              {nodes.map((n) => (
                <Person key={n.id} node={n} state={stateOf(n)} />
              ))}
            </Stack>
          </Box>
        </Box>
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
      </Stack>

      <Box ref={scrollRef} sx={{ flex: 1, overflow: "auto", p: 2.5 }}>
        <Stack spacing={1.5}>
          {items.map((it) =>
            it.marker ? (
              <HandoffRow
                key={`${it.marker.kind}-${it.marker.to}`}
                marker={it.marker}
              />
            ) : (
              <Bubble
                key={it.turn.id}
                turn={it.turn}
                who={
                  it.turn.role === "agent"
                    ? coordName
                    : it.turn.role === "actor"
                      ? "Actor"
                      : callerName
                }
              />
            ),
          )}
        </Stack>
      </Box>
    </Box>
  );
}
MultiStage.propTypes = {
  task: PropTypes.object,
  stepIndex: PropTypes.number,
  live: PropTypes.bool,
};
