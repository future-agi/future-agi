/*
  The live view of a multi-agent run: the caller, the coordinator and each
  worker left to right, a ring on whoever is speaking or working, an arrow
  for each hand-off as it happens — and the conversation underneath, with the
  hand-offs where they fell. The people are drawn from the same data as the
  call player's lanes (callTimeline.js trackOf), so the two never disagree.
*/
import PropTypes from "prop-types";
import { useEffect, useMemo, useRef, useState } from "react";
import { alpha } from "@mui/material/styles";
import { Box, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import ParticipantGraph from "../ParticipantGraph";
import {
  graphArrowsOf,
  graphNodesOf,
  stateOfNode,
} from "../participantGraphData";
import { timelineOf, trackAt } from "./callTimeline";
import useParticipantTrack from "./useParticipantTrack";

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
  const scrollRef = useRef(null);
  const [picked, setPicked] = useState(null);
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
    () => graphNodesOf(fullTrack, callerName),
    [fullTrack, callerName],
  );
  const lastTurn = turns[turns.length - 1];
  const states = Object.fromEntries(
    nodes.map((n) => [n.id, stateOfNode(n, { track, lastTurn, live })]),
  );

  const arrows = useMemo(
    () => graphArrowsOf({ nodes, track, hasTurns: !!turns.length, callerName }),
    [nodes, track, turns.length, callerName],
  );
  const working = (track?.workers || []).filter((w) => !w.done);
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

  /* The conversation with the hand-offs where they fell. */
  const items = useMemo(() => {
    const all = [
      ...turns.map((u) => ({ at: u.start, turn: u })),
      ...(track?.markers || []).map((m) => ({ at: m.at, marker: m })),
    ].sort((a, b) => a.at - b.at);
    const who = nodes.find((n) => n.id === picked);
    if (!who) return all;
    const w = track?.workers.find((x) => x.id === who.id);
    return all.filter((it) => {
      if (it.marker)
        return it.marker.from === who.id || it.marker.to === who.id;
      const t = it.turn;
      if (who.kind === "caller")
        return t.role !== "agent" && t.role !== "actor";
      if (who.kind === "coordinator") return t.role === "agent";
      return !!w && t.start <= w.end && t.end >= w.start;
    });
  }, [turns, track, nodes, picked]);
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
      <Box
        sx={{
          px: 2.5,
          pt: 1.5,
          pb: 1.25,
          borderBottom: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
        }}
      >
        <ParticipantGraph
          nodes={nodes}
          arrows={arrows}
          states={states}
          reach={reach}
          hot={hotLive}
          live={!!live}
          selected={picked}
          onSelect={setPicked}
        />
      </Box>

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
