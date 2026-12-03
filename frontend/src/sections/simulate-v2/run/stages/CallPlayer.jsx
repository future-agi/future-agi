/*
  The call, to listen to: one lane per speaker, markers where it went wrong,
  and the transcript one click away. The scenario list says which call to open;
  this says where in it to listen.

  A simulated call has no recording, so Play reads the transcript aloud with the
  browser's own voice and the lanes are drawn from the turns (callTimeline.js).
  A hosted call would play its stereo recording, one channel per lane.
*/
import PropTypes from "prop-types";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { alpha, useTheme } from "@mui/material/styles";
import { Box, Button, Stack, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { barsOf, fmtTime, timelineOf, trackAt } from "./callTimeline";
import useParticipantTrack from "./useParticipantTrack";

const SPEEDS = [1, 1.5, 2];
const W = 1000;
const LANE_H = 56;
const TOP = 22;
const WORKER_H = 30;
const BAR_H = 16;

const speak = (text, role, speed) => {
  try {
    const synth = window.speechSynthesis;
    if (!synth) return;
    synth.cancel();
    const u = new window.SpeechSynthesisUtterance(text);
    u.rate = Math.min(2, speed);
    u.pitch = role === "agent" ? 1 : 0.8;
    synth.speak(u);
  } catch {
    /* no speech available */
  }
};
const hush = () => {
  try {
    window.speechSynthesis?.cancel();
  } catch {
    /* nothing to stop */
  }
};

export default function CallPlayer({
  task,
  stepIndex,
  live,
  callerName,
  agentName,
  transcript,
  after,
  embedded = false,
  canListenLive = true,
}) {
  const theme = useTheme();
  const steps = useMemo(
    () => (live ? task.steps.slice(0, stepIndex + 1) : task.steps),
    [live, task.steps, stepIndex],
  );
  const timeline = useMemo(
    () => timelineOf(steps, task.callLog?.calls),
    [steps, task.callLog?.calls],
  );
  const { turns, total } = timeline;
  /* A multi-agent app's workers, on the same clock — only once observed. */
  const fullTrack = useParticipantTrack(task);
  const track = useMemo(
    () => (live ? trackAt(fullTrack, total) : fullTrack),
    [live, fullTrack, total],
  );
  const markers = useMemo(
    () =>
      track
        ? [...timeline.markers, ...track.markers].sort((a, b) => a.at - b.at)
        : timeline.markers,
    [timeline.markers, track],
  );
  const [t, setT] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [speed, setSpeed] = useState(1);
  const [showText, setShowText] = useState(false);
  const lastTurn = useRef(-1);

  /* A live call has no playhead to drag: it sits at the edge, and Listen reads new turns. */
  const head = live ? total : t;
  const current = useMemo(() => {
    let c = null;
    for (const x of turns) if (x.start <= head + 0.05) c = x;
    return c;
  }, [turns, head]);

  useEffect(() => {
    if (live || !playing) return undefined;
    const id = setInterval(() => {
      setT((v) => {
        const next = v + 0.1 * speed;
        if (next >= total) {
          setPlaying(false);
          return total;
        }
        return next;
      });
    }, 100);
    return () => clearInterval(id);
  }, [playing, live, speed, total]);

  /* Read each turn as the playhead enters it (or as it arrives, when live). */
  useEffect(() => {
    if (!playing || !current) return;
    if (lastTurn.current === current.index) return;
    lastTurn.current = current.index;
    speak(current.text, current.role, speed);
  }, [playing, current, speed]);
  useEffect(() => () => hush(), []);
  useEffect(() => {
    if (!playing) {
      hush();
      lastTurn.current = -1;
    }
  }, [playing]);
  /* Another call, another recording. */
  useEffect(() => {
    setT(0);
    setPlaying(false);
    lastTurn.current = -1;
  }, [task.id]);

  const toggle = () => {
    if (!playing && !live && t >= total - 0.2) setT(0);
    setPlaying((p) => !p);
  };
  const seek = useCallback(
    (e) => {
      if (live) return;
      const r = e.currentTarget.getBoundingClientRect();
      setT(
        Math.max(0, Math.min(total, ((e.clientX - r.left) / r.width) * total)),
      );
      lastTurn.current = -1;
    },
    [live, total],
  );
  const flags = markers.filter(
    (m) =>
      m.kind === "flag" ||
      m.kind === "pause" ||
      m.kind === "cutin" ||
      m.kind === "timeout",
  );
  const nextFlag = () => {
    if (!flags.length) return;
    const f = flags.find((m) => m.at > head + 0.3) || flags[0];
    setT(Math.max(0, f.at - 0.4));
    lastTurn.current = -1;
  };

  /* A live call keeps a steady scale, so its bars don't swell while it is short. */
  const span = live ? Math.max(total, 40) : total;
  const x = (s) => (s / span) * W;
  const colors = {
    agent: theme.palette.primary.main,
    customer: alpha(theme.palette.text.secondary, 0.75),
    actor: alpha(theme.palette.warning.main, 0.8),
    worker: alpha(theme.palette.primary.main, 0.55),
  };
  const mark = {
    flag: theme.palette.error.main,
    cutin: theme.palette.warning.main,
    pause: theme.palette.warning.main,
    tool: theme.palette.primary.main,
    handoff: theme.palette.primary.main,
    return: theme.palette.text.secondary,
    timeout: theme.palette.error.main,
  };
  const hasActor = turns.some((u) => u.role === "actor");
  const lanes = [
    { role: "customer", label: callerName || "Caller" },
    {
      role: "agent",
      id: track?.coordinator.id,
      label: track ? track.coordinator.name : agentName || "Your agent",
    },
    ...(track?.workers || []).map((w) => ({
      role: "worker",
      id: w.id,
      label: w.name,
      h: WORKER_H,
      worker: w,
    })),
    ...(hasActor ? [{ role: "actor", label: "Actor" }] : []),
  ];
  let yy = TOP;
  const rows = lanes.map((lane) => {
    const h = lane.h || LANE_H;
    const row = { ...lane, y: yy, h, cy: yy + h / 2 };
    yy += h + 6;
    return row;
  });
  const H = yy;
  const bodyH = yy - 6 - TOP;
  const rowOf = (id) => rows.find((r) => r.id === id);
  const flagged = markers.filter((m) => m.kind === "flag").length;

  return (
    <Box
      sx={{ display: "flex", flexDirection: "column", minHeight: 0, flex: 1 }}
    >
      <Box
        sx={{
          borderBottom: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.25}
          sx={{ px: 2.5, pt: 1.5 }}
        >
          <Tooltip
            arrow
            title={
              live && !canListenLive
                ? "Plays when the call ends"
                : live
                  ? "Listen live: reads each line as it arrives, in the browser's voice"
                  : "Play: reads the call aloud in the browser's voice"
            }
          >
            <Box component="span" sx={{ display: "inline-flex" }}>
              <Button
                variant="contained"
                size="small"
                disabled={live && !canListenLive}
                onClick={toggle}
                aria-label={playing ? "Pause" : live ? "Listen live" : "Play"}
                sx={{
                  minWidth: 0,
                  width: 32,
                  height: 32,
                  borderRadius: "50%",
                  p: 0,
                }}
              >
                <Iconify
                  icon={playing ? "solar:pause-bold" : "solar:play-bold"}
                  width={16}
                />
              </Button>
            </Box>
          </Tooltip>
          <Typography
            sx={{
              typography: "s3",
              fontVariantNumeric: "tabular-nums",
              color: "text.secondary",
            }}
          >
            {live
              ? `${fmtTime(total)} · live`
              : `${fmtTime(t)} / ${fmtTime(total)}`}
          </Typography>
          {flagged > 0 && (
            <Typography
              sx={{
                typography: "s3",
                fontWeight: 600,
                color: "error.main",
                px: 1,
                borderRadius: 10,
                bgcolor: alpha(theme.palette.error.main, 0.1),
              }}
            >
              {flagged === 1 ? "1 flag" : `${flagged} flags`}
            </Typography>
          )}
          {lanes
            .filter((lane) => lane.role !== "worker")
            .map((lane) => (
              <Stack
                key={lane.role}
                direction="row"
                alignItems="center"
                spacing={0.5}
                sx={{ minWidth: 0 }}
              >
                <Box
                  sx={{
                    width: 8,
                    height: 8,
                    borderRadius: "50%",
                    bgcolor: colors[lane.role],
                    flexShrink: 0,
                  }}
                />
                <Typography
                  noWrap
                  sx={{
                    typography: "s3",
                    color: "text.secondary",
                    maxWidth: 150,
                  }}
                >
                  {lane.label}
                </Typography>
              </Stack>
            ))}
          <Box sx={{ flex: 1 }} />
          {!live && (
            <>
              <Button
                size="small"
                color="inherit"
                variant="outlined"
                onClick={() =>
                  setSpeed(SPEEDS[(SPEEDS.indexOf(speed) + 1) % SPEEDS.length])
                }
                sx={{ minWidth: 0, px: 1, typography: "s3" }}
              >
                {`${speed}×`}
              </Button>
              {flags.length > 0 && (
                <Button
                  size="small"
                  color="inherit"
                  variant="outlined"
                  onClick={nextFlag}
                  sx={{ typography: "s3" }}
                >
                  Next flag
                </Button>
              )}
            </>
          )}
        </Stack>

        <Box sx={{ px: 2.5, pt: 0.5 }}>
          <svg
            viewBox={`0 0 ${W} ${H}`}
            style={{
              width: "100%",
              height: "auto",
              display: "block",
              cursor: live ? "default" : "pointer",
            }}
            role="img"
            aria-label="Call lanes: one per speaker, with markers"
            onClick={seek}
          >
            {rows.map((lane) =>
              lane.role === "worker" ? (
                <g key={lane.id}>
                  <rect
                    x="0"
                    y={lane.y}
                    width={W}
                    height={lane.h}
                    rx="4"
                    fill={alpha(theme.palette.text.secondary, 0.05)}
                  />
                  <rect
                    x={x(lane.worker.start)}
                    y={lane.cy - BAR_H / 2}
                    width={Math.max(
                      3,
                      x(lane.worker.end) - x(lane.worker.start),
                    )}
                    height={BAR_H}
                    rx="4"
                    fill={alpha(
                      lane.worker.state === "timeout"
                        ? theme.palette.error.main
                        : theme.palette.primary.main,
                      lane.worker.state === "timeout" ? 0.22 : 0.3,
                    )}
                  />
                  {lane.worker.ticks.map((c, i) => (
                    <circle
                      key={i}
                      cx={x(c.at)}
                      cy={lane.cy}
                      r="3.5"
                      fill={
                        c.bad
                          ? theme.palette.error.main
                          : theme.palette.primary.main
                      }
                    >
                      <title>{c.label}</title>
                    </circle>
                  ))}
                  <text
                    x="8"
                    y={lane.cy + 4}
                    fontSize="13"
                    fontWeight="600"
                    fill={theme.palette.text.secondary}
                    stroke={theme.palette.background.paper}
                    strokeWidth="3"
                    paintOrder="stroke"
                  >
                    {lane.label}
                  </text>
                </g>
              ) : (
                <g key={lane.role}>
                  <rect
                    x="0"
                    y={lane.y}
                    width={W}
                    height={lane.h}
                    rx="4"
                    fill={alpha(
                      lane.role === "agent"
                        ? theme.palette.primary.main
                        : theme.palette.text.secondary,
                      0.05,
                    )}
                  />
                  {turns
                    .filter((u) => u.role === lane.role)
                    .map((u) =>
                      barsOf(u).map((b, i, arr) => {
                        const bx =
                          x(u.start) +
                          ((x(u.end) - x(u.start)) * i) / arr.length;
                        const bh = b * (lane.h - 8);
                        return (
                          <rect
                            key={`${u.id}-${i}`}
                            x={bx}
                            y={lane.cy - bh / 2}
                            width={Math.min(
                              3,
                              Math.max(
                                1.6,
                                ((x(u.end) - x(u.start)) / arr.length) * 0.62,
                              ),
                            )}
                            height={bh}
                            rx="1"
                            fill={colors[lane.role]}
                            opacity={u.failed ? 1 : 0.85}
                          />
                        );
                      }),
                    )}
                </g>
              ),
            )}
            {markers.map((m, i) =>
              m.kind === "pause" ? (
                <rect
                  key={i}
                  x={x(m.at)}
                  y={TOP}
                  width={Math.max(2, x(m.to) - x(m.at))}
                  height={bodyH}
                  fill={alpha(mark.pause, 0.14)}
                >
                  <title>{m.label}</title>
                </rect>
              ) : null,
            )}
            {markers
              .filter((m) => m.kind === "handoff" || m.kind === "return")
              .map((m, i, arr) => {
                const dx =
                  6 *
                  arr
                    .slice(0, i)
                    .filter(
                      (o) => o.kind === m.kind && Math.abs(o.at - m.at) < 0.4,
                    ).length;
                const a = rowOf(m.from);
                const b = rowOf(m.to);
                if (!a || !b) return null;
                const down = b.y > a.y;
                const y1 = down ? a.y + a.h : a.y;
                const y2 = down ? b.cy - BAR_H / 2 : b.y + b.h;
                const tip = y2;
                const dir = down ? 1 : -1;
                const c = mark[m.kind];
                return (
                  <g key={`l${i}`}>
                    <line
                      x1={x(m.at) + dx}
                      x2={x(m.at) + dx}
                      y1={y1}
                      y2={tip - dir * 4}
                      stroke={c}
                      strokeWidth="1.5"
                      strokeDasharray={m.kind === "return" ? "3 3" : undefined}
                    />
                    <path
                      d={`M${x(m.at) + dx} ${tip} l-3.5 ${-dir * 6} h7 z`}
                      fill={c}
                    >
                      <title>{m.label}</title>
                    </path>
                  </g>
                );
              })}
            {markers
              .filter((m) =>
                ["flag", "cutin", "tool", "timeout"].includes(m.kind),
              )
              .map((m, i) => (
                <g key={`m${i}`}>
                  {m.kind !== "tool" && m.kind !== "timeout" && (
                    <line
                      x1={x(m.at)}
                      x2={x(m.at)}
                      y1={TOP - 4}
                      y2={H - 4}
                      stroke={mark[m.kind]}
                      strokeWidth="1.5"
                      strokeDasharray="3 3"
                    />
                  )}
                  <circle
                    cx={x(m.at)}
                    cy={m.kind === "tool" ? TOP + (LANE_H + 6) + LANE_H + 4 : 9}
                    r="5"
                    fill={mark[m.kind]}
                  >
                    <title>{m.label}</title>
                  </circle>
                </g>
              ))}
            <line
              x1={x(head)}
              x2={x(head)}
              y1={TOP - 6}
              y2={H - 2}
              stroke={theme.palette.text.primary}
              strokeWidth="2"
            />
          </svg>
        </Box>

        <Stack
          direction="row"
          alignItems="baseline"
          spacing={1.5}
          sx={{ px: 2.5, pb: 1.25, pt: 0.5 }}
        >
          <Typography
            sx={{ typography: "s2", flex: 1, minWidth: 0 }}
            noWrap={!showText}
          >
            {current ? (
              <>
                <Box
                  component="span"
                  sx={{
                    fontWeight: 600,
                    color:
                      current.role === "agent"
                        ? "primary.main"
                        : "text.secondary",
                    mr: 1,
                  }}
                >
                  {current.role === "agent"
                    ? "Agent"
                    : current.role === "actor"
                      ? "Actor"
                      : "Caller"}
                </Box>
                {current.text}
              </>
            ) : (
              <Box component="span" sx={{ color: "text.tertiary" }}>
                {live ? "Waiting for the call" : "Press play to listen"}
              </Box>
            )}
          </Typography>
          {!embedded && (
            <Button
              size="small"
              color="inherit"
              onClick={() => setShowText((v) => !v)}
              sx={{ typography: "s3", flexShrink: 0 }}
            >
              {showText ? "Hide transcript" : "Show transcript"}
            </Button>
          )}
        </Stack>
      </Box>
      {!embedded && (
        <Box sx={{ flex: 1, overflow: "auto" }}>
          {showText ? (
            transcript
          ) : (
            <Box sx={{ p: 2.5 }}>
              <Typography
                sx={{
                  typography: "s3",
                  fontWeight: 600,
                  color: "text.tertiary",
                  mb: 0.75,
                }}
              >
                Moments
              </Typography>
              {markers.length === 0 ? (
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  Nothing flagged so far.
                </Typography>
              ) : (
                <Stack spacing={0.25}>
                  {markers.map((m, i) => {
                    const turn = [...turns]
                      .reverse()
                      .find((u) => u.start <= m.at + 0.05);
                    return (
                      <Stack
                        key={i}
                        direction="row"
                        alignItems="baseline"
                        spacing={1.25}
                        onClick={() => {
                          if (live) return;
                          setT(Math.max(0, m.at - 0.4));
                          lastTurn.current = -1;
                        }}
                        sx={{
                          py: 1,
                          px: 1,
                          borderRadius: 1,
                          cursor: live ? "default" : "pointer",
                          "&:hover": {
                            bgcolor: live ? undefined : "action.hover",
                          },
                        }}
                      >
                        <Box
                          sx={{
                            width: 8,
                            height: 8,
                            borderRadius: "50%",
                            bgcolor: mark[m.kind],
                            flexShrink: 0,
                            alignSelf: "center",
                          }}
                        />
                        <Typography
                          sx={{
                            typography: "s3",
                            color: "text.tertiary",
                            fontVariantNumeric: "tabular-nums",
                            width: 34,
                            flexShrink: 0,
                          }}
                        >
                          {fmtTime(m.at)}
                        </Typography>
                        <Typography
                          sx={{
                            typography: "s2",
                            fontWeight: 600,
                            flexShrink: 0,
                          }}
                        >
                          {m.label}
                        </Typography>
                        {turn &&
                          !["tool", "handoff", "return", "timeout"].includes(
                            m.kind,
                          ) && (
                            <Typography
                              noWrap
                              sx={{
                                typography: "s3",
                                color: "text.secondary",
                                minWidth: 0,
                              }}
                            >
                              {turn.text}
                            </Typography>
                          )}
                      </Stack>
                    );
                  })}
                </Stack>
              )}
              {after}
            </Box>
          )}
          {showText && after && <Box sx={{ px: 2.5, pb: 2.5 }}>{after}</Box>}
        </Box>
      )}
    </Box>
  );
}
CallPlayer.propTypes = {
  task: PropTypes.object.isRequired,
  stepIndex: PropTypes.number,
  live: PropTypes.bool,
  callerName: PropTypes.string,
  agentName: PropTypes.string,
  transcript: PropTypes.node,
  after: PropTypes.node,
  embedded: PropTypes.bool,
  canListenLive: PropTypes.bool,
};
