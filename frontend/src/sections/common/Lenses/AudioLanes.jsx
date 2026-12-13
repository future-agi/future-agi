// The audio lanes of the Call lens: one reused
// `MultiTrackAudioPlayer` per run, each its documented [caller, agent] pair,
// registered on one SyncClock. The players' own transport is hidden (the
// lens transport drives every lane); lane heights are fixed, so nothing
// shifts while the audio loads. A lane without a recording keeps its slot
// and says why; a text-only lane says it is not comparable on latency.
import React, { useCallback, useEffect, useMemo, useRef } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Skeleton,
  Stack,
  Typography,
  alpha,
  useTheme,
} from "@mui/material";
import MultiTrackAudioPlayer from "src/components/multi-track-audio-player/MultiTrackAudioPlayer";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { fmtDuration } from "src/sections/common/Media/mediaRef";
import { useSeekableUrls } from "src/sections/common/Media/seekableUrl";
import LaneLabel from "./LaneLabel";

export const TRACK_H = 22;
export const LANE_H = TRACK_H * 2 + 6;
// Phone Call (Task compare opt-in): each track is a 44px seek target.
const PHONE_TRACK_H = 44;
// IT-R2 G4 P6: a lane with no audio (text only / missing) is one slim row,
// so the transcript keeps the room.
export const NOTICE_H = 36;
/** The audio lanes' height for these calls (stable while loading). */
export const audioLanesHeight = (lanes, calls, gap = 6) =>
  (lanes ?? []).reduce((h, l, i) => {
    const state = laneAudioState(calls?.[l.runId]);
    return (
      h +
      (state === "text" || state === "missing" ? NOTICE_H : LANE_H) +
      (i ? gap : 0)
    );
  }, 0);
import { grey as dsGrey } from "src/theme/palette";
const CALLER_GREY = { light: dsGrey[600], dark: dsGrey[400] };

/** The ended line under a lane label: `Ended: resolved · 1 m 48 s`. */
export function endedLine(call, { passed } = {}) {
  if (!call) return "";
  const how =
    passed === true
      ? "resolved"
      : passed === false
        ? "not resolved"
        : call.ended_reason ?? call.status;
  return `Ended: ${how} · ${fmtDuration(call.duration_ms)}`;
}

function FitZoom({ instance, duration, containerRef, open }) {
  const last = useRef({ instance: null, px: 0 });
  // wavesurfer-multitrack defaults to 10 px per second (horizontal scroll);
  // fit the whole call into the lane width and keep it fitted on resize.
  useEffect(() => {
    const mt = instance?.multitrack;
    const el = containerRef.current;
    if (!mt || !el || !duration || !open) return undefined;
    const fitToWidth = () => {
      const w = el.offsetWidth;
      if (!w || w < 40) return;
      const px = Math.max(0.05, (w - 4) / duration);
      if (
        last.current.instance === instance &&
        Math.abs(px - last.current.px) < 0.02
      )
        return;
      try {
        mt.zoom(px);
        last.current = { instance, px };
      } catch {
        /* not ready */
      }
    };
    fitToWidth();
    const frame = requestAnimationFrame(fitToWidth);
    const ro =
      typeof ResizeObserver === "undefined"
        ? null
        : new ResizeObserver(fitToWidth);
    ro?.observe(el);
    return () => {
      cancelAnimationFrame(frame);
      ro?.disconnect();
    };
  }, [instance, duration, containerRef, open]);
  return null;
}

FitZoom.propTypes = {
  instance: PropTypes.object,
  duration: PropTypes.number,
  containerRef: PropTypes.object,
  open: PropTypes.bool,
};

function LaneAudio({
  lane,
  call,
  clock,
  agentColor,
  callerColor,
  axisSeconds,
  mark,
  phone = false,
  open = true,
}) {
  const containerRef = useRef(null);
  const [instance, setInstance] = React.useState(null);
  // Exact seeks (turns, Align on turns, drift correction) need a seekable
  // source: see Media/seekableUrl.js.
  const seekable = useSeekableUrls([
    call.recording?.caller?.url,
    call.recording?.agent?.url,
  ]);
  const trackUrls = useMemo(
    () => [
      {
        url: seekable.urls[0],
        name: "Caller",
        color: callerColor,
        peaks: call.recording?.caller?.peaks,
      },
      {
        url: seekable.urls[1],
        name: "Agent",
        color: agentColor,
        peaks: call.recording?.agent?.peaks,
      },
    ],
    [call, agentColor, callerColor, seekable.urls],
  );
  const onInstance = useCallback(
    (inst) => {
      setInstance(inst);
      clock.register(lane.runId, inst);
    },
    [clock, lane.runId],
  );
  useEffect(
    () => () => {
      if (instance) clock.unregister(lane.runId, instance.multitrack);
    },
    [clock, lane.runId, instance],
  );
  const trackHeight = phone ? PHONE_TRACK_H : TRACK_H;
  const laneHeight = phone ? trackHeight * 2 + 6 : LANE_H;
  const seekableTrack = phone && open && instance && axisSeconds > 0;
  const seek = (seconds) =>
    clock.seek(Math.max(0, Math.min(axisSeconds, seconds)));
  return (
    <Box
      ref={containerRef}
      role={seekableTrack ? "group" : undefined}
      aria-label={
        seekableTrack ? `Seek recording for ${lane.label}` : undefined
      }
      tabIndex={seekableTrack ? 0 : undefined}
      onClickCapture={
        seekableTrack
          ? (e) => {
              if (e.target.closest?.("button, a, input")) return;
              const { left, width } = e.currentTarget.getBoundingClientRect();
              if (width <= 4) return;
              e.stopPropagation();
              seek(((e.clientX - left) / (width - 4)) * axisSeconds);
            }
          : undefined
      }
      onKeyDown={
        seekableTrack
          ? (e) => {
              if (e.currentTarget !== e.target) return;
              const time = {
                ArrowLeft: clock.time() - 5,
                ArrowRight: clock.time() + 5,
                Home: 0,
                End: axisSeconds,
              }[e.key];
              if (time == null) return;
              e.preventDefault();
              e.stopPropagation();
              seek(time);
            }
          : undefined
      }
      data-lane-audio={lane.runId}
      sx={{
        position: "relative",
        height: laneHeight,
        overflow: "hidden",
        cursor: seekableTrack ? "pointer" : undefined,
        minWidth: 0,
        flex: 1,
        // The reused player's own transport is driven by the lens transport.
        "& > .MuiStack-root > .MuiStack-root": { display: "none" },
        "& > .MuiStack-root > .MuiBox-root": {
          minHeight: `${laneHeight}px !important`,
          height: laneHeight,
          borderBottom: 0,
        },
        "& > .MuiStack-root > .MuiBox-root > .MuiBox-root:last-of-type": {
          minHeight: "0 !important",
        },
        "& .MuiTypography-s1": { typography: "s3" },
      }}
    >
      {seekable.ready ? (
        <MultiTrackAudioPlayer
          id={call.call_id}
          trackUrls={trackUrls}
          height={trackHeight}
          allowDownload={false}
          onInstance={onInstance}
        />
      ) : (
        <Box
          sx={{
            height: laneHeight,
            borderRadius: 0.5,
            bgcolor: "background.neutral",
          }}
        />
      )}
      <FitZoom
        instance={instance}
        duration={axisSeconds || (call.duration_ms ?? 0) / 1000}
        containerRef={containerRef}
        open={!phone || open}
      />
      {/* IT-R1 G4: the differing turn, on every lane's waveform. */}
      {mark && axisSeconds > 0 ? (
        <Box
          aria-hidden
          data-diff-mark={mark.label}
          sx={{
            position: "absolute",
            top: 0,
            bottom: 0,
            left: `${Math.min(100, (mark.startMs / 1000 / axisSeconds) * 100)}%`,
            width: `${Math.max(0.6, ((mark.endMs - mark.startMs) / 1000 / axisSeconds) * 100)}%`,
            bgcolor: (t) => alpha(t.palette.warning.main, 0.16),
            borderLeft: "2px solid",
            borderColor: "warning.main",
            pointerEvents: "none",
            zIndex: 2,
          }}
        >
          <Typography
            typography="s3"
            sx={{
              position: "absolute",
              top: 0,
              left: 2,
              px: 0.25,
              fontSize: 11,
              lineHeight: "14px",
              color: "warning.dark",
              bgcolor: "background.paper",
              whiteSpace: "nowrap",
            }}
          >
            {mark.label}
          </Typography>
        </Box>
      ) : null}
    </Box>
  );
}

LaneAudio.propTypes = {
  lane: PropTypes.object.isRequired,
  call: PropTypes.object.isRequired,
  clock: PropTypes.object.isRequired,
  agentColor: PropTypes.string,
  callerColor: PropTypes.string,
  axisSeconds: PropTypes.number,
  mark: PropTypes.object,
  phone: PropTypes.bool,
  open: PropTypes.bool,
};

function LaneNotice({ icon, color, text, tip, phone }) {
  return (
    <CustomTooltip show={Boolean(tip)} title={tip} size="small" arrow>
      <Stack
        direction="row"
        alignItems="center"
        gap={0.75}
        sx={{
          height: phone ? "auto" : NOTICE_H,
          px: 1.5,
          py: phone ? 1 : undefined,
          flex: 1,
          minWidth: 0,
          borderRadius: 0.5,
          border: "1px dashed",
          borderColor: color === "warning" ? "warning.main" : "divider",
          bgcolor: (t) =>
            color === "warning"
              ? t.palette.mode === "dark"
                ? "rgba(245, 158, 11, 0.12)"
                : "rgba(245, 158, 11, 0.08)"
              : "background.neutral",
        }}
      >
        <Iconify
          icon={icon}
          width={16}
          sx={{
            color: color === "warning" ? "warning.dark" : "text.disabled",
            flexShrink: 0,
          }}
        />
        <Typography
          typography="s2"
          color={color === "warning" ? "warning.dark" : "text.secondary"}
          noWrap={!phone}
          sx={phone ? { minWidth: 0, overflowWrap: "anywhere" } : undefined}
        >
          {text}
        </Typography>
      </Stack>
    </CustomTooltip>
  );
}

LaneNotice.propTypes = {
  icon: PropTypes.string,
  color: PropTypes.string,
  text: PropTypes.string,
  tip: PropTypes.string,
  phone: PropTypes.bool,
};

/** What a lane can play: `audio` · `missing` · `text` · `loading`. */
export function laneAudioState(call) {
  if (!call) return "loading";
  if (call.depth === "text_only") return "text";
  if (!call.recording?.agent?.url && !call.recording?.caller?.url)
    return "missing";
  return "audio";
}

/**
 * @param {{lanes: object[], calls: Object<string, object|null>,
 *   clock: object, passedByRun?: Object<string, boolean>,
 *   labelWidth?: number}} props
 */
export default function AudioLanes({
  lanes,
  calls,
  clock,
  passedByRun = {},
  labelWidth = 220,
  marks = {},
  phone = false,
  open = true,
}) {
  const theme = useTheme();
  const callerColor =
    theme.palette.mode === "dark" ? CALLER_GREY.dark : CALLER_GREY.light;
  // One time axis for every lane (px per second from the longest call), so
  // the playheads line up and a longer call reads longer.
  const axisSeconds = Math.max(
    0,
    ...lanes.map((l) => (calls[l.runId]?.duration_ms ?? 0) / 1000),
  );
  return (
    <Stack gap={0.75} data-audio-lanes="">
      {lanes.map((lane) => {
        const call = calls[lane.runId];
        const state = laneAudioState(call);
        const status = endedLine(call, { passed: passedByRun[lane.runId] });
        const tracks =
          state === "audio" ? (
            <LaneAudio
              lane={lane}
              call={call}
              clock={clock}
              callerColor={callerColor}
              agentColor={lane.color}
              axisSeconds={axisSeconds}
              mark={marks[lane.runId] ?? null}
              phone={phone}
              open={open}
            />
          ) : null;
        const notice =
          state === "text" ? (
            <LaneNotice
              phone={phone}
              icon={
                phone
                  ? "solar:chat-round-line-linear"
                  : "solar:chat-square-linear"
              }
              text="Text only · not comparable on latency"
              tip="This run played the scenario as text, so there is no recording and no response gap to measure. Its transcript still lines up below."
            />
          ) : state === "missing" ? (
            <LaneNotice
              phone={phone}
              icon={
                phone ? "solar:danger-triangle-linear" : "solar:danger-triangle-linear"
              }
              color="warning"
              text={`Recording missing${call?.latency_source === "provider" ? " · latency reported by the provider" : ""}`}
              tip="The provider kept no recording for this call. The other lanes still play; this lane's latency comes from the provider's own numbers."
            />
          ) : null;
        if (phone) {
          const fullText = { minWidth: 0, overflowWrap: "anywhere" };
          return (
            <Stack
              key={lane.runId}
              data-lane={lane.runId}
              data-lane-state={state}
              gap={0.5}
              sx={{
                minWidth: 0,
                py: 1,
                borderBottom: "1px solid",
                borderColor: "divider",
              }}
            >
              <Typography typography="s1" fontWeight={600} sx={fullText}>
                {lane.label}
              </Typography>
              {status ? (
                <Typography
                  typography="s3"
                  color="text.secondary"
                  sx={fullText}
                >
                  {status}
                </Typography>
              ) : null}
              {state === "loading" ? (
                <Skeleton width="100%" height={36} />
              ) : (
                notice
              )}
              {tracks ? (
                <Box
                  sx={{
                    display: "grid",
                    gridTemplateColumns: "40px minmax(0,1fr)",
                    gap: 1,
                    minWidth: 0,
                  }}
                >
                  {/* One label per track, the same height as its track. */}
                  <Stack aria-hidden gap="6px" data-track-labels="">
                    {["Caller", "Agent"].map((label) => (
                      <Stack
                        key={label}
                        justifyContent="center"
                        sx={{ height: PHONE_TRACK_H, minWidth: 0 }}
                      >
                        <Typography typography="s3" color="text.secondary">
                          {label}
                        </Typography>
                      </Stack>
                    ))}
                  </Stack>
                  {tracks}
                </Box>
              ) : null}
            </Stack>
          );
        }
        return (
          <Stack
            key={lane.runId}
            direction="row"
            alignItems="center"
            gap={1}
            sx={{ minWidth: 0 }}
            data-lane={lane.runId}
            data-lane-state={state}
          >
            <Box sx={{ width: labelWidth, flexShrink: 0, minWidth: 0 }}>
              <LaneLabel lane={lane} sub={status} />
            </Box>
            <Stack
              aria-hidden={state !== "audio"}
              sx={{
                width: 40,
                flexShrink: 0,
                height:
                  state === "text" || state === "missing" ? NOTICE_H : LANE_H,
                justifyContent: "space-around",
              }}
            >
              {state === "audio"
                ? ["Caller", "Agent"].map((t) => (
                    <Typography
                      key={t}
                      typography="s3"
                      color="text.disabled"
                      noWrap
                      sx={{ lineHeight: `${TRACK_H}px` }}
                    >
                      {t}
                    </Typography>
                  ))
                : null}
            </Stack>
            {state === "loading" ? (
              <Box
                sx={{
                  height: LANE_H,
                  flex: 1,
                  borderRadius: 0.5,
                  bgcolor: "background.neutral",
                }}
              />
            ) : (
              notice ?? tracks
            )}
          </Stack>
        );
      })}
    </Stack>
  );
}

AudioLanes.propTypes = {
  lanes: PropTypes.arrayOf(PropTypes.object).isRequired,
  calls: PropTypes.object.isRequired,
  clock: PropTypes.object.isRequired,
  passedByRun: PropTypes.object,
  labelWidth: PropTypes.number,
  marks: PropTypes.object,
  phone: PropTypes.bool,
  open: PropTypes.bool,
};
