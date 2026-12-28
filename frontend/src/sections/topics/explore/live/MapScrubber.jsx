import React, { useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  IconButton,
  Menu,
  MenuItem,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { WEEK, formatDay, windowLabel } from "./mapLayers";

// Under the live map: its 14 days on a track with a one-week bracket (the
// days drawn), Play, the releases on their days and, with Compare on, last
// week as a dashed bracket. The smaller maps (a topic page's) keep a range
// pill and Play instead.

const clamp = (value, low, high) => Math.max(low, Math.min(high, value));

// Every second day is named, ending on the last day; the month only on the
// first name and where it changes.
function tickName(days, i) {
  const day = formatDay(days[i]);
  if (i === 1 || days[i]?.slice(0, 7) !== days[i - 2]?.slice(0, 7)) return day;
  return day.split(" ")[1] ?? day;
}

// How near the bracket a release counts as at its edge, as a share of the
// track.
const NEAR_EDGE = 0.12;

/**
 * Where a release's label sits against the week's bracket (days `start` to
 * `start + length` of `n`): "up", above the track, inside it; "left" of
 * its line just before the bracket's start; otherwise "right" of it, just
 * past the bracket's end too. Far from the bracket, a label before it goes
 * left and one after it right, as the design places them.
 */
function releaseSide(i, start, length, n) {
  const at = i / n;
  const from = start / n;
  const to = (start + length) / n;
  if (at > from + 0.001 && at < to - 0.001) return "up";
  if (at <= from && from - at < NEAR_EDGE) return "left";
  if (at >= to && at - to < NEAR_EDGE) return "right";
  return at < from ? "left" : "right";
}

function PlayButton({ playing, onPlay }) {
  const label = playing ? "Pause" : "Play the 14 days";
  return (
    <Tooltip title={label} arrow>
      <IconButton
        size="small"
        aria-label={label}
        onClick={() => onPlay(!playing)}
      >
        <Iconify
          icon={playing ? "solar:pause-linear" : "solar:play-linear"}
          width={14}
        />
      </IconButton>
    </Tooltip>
  );
}

PlayButton.propTypes = {
  playing: PropTypes.bool.isRequired,
  onPlay: PropTypes.func.isRequired,
};

/** The smaller maps' range: This week, Last week or Last 14 days. */
function RangePill({ days, startsAt = null, start, length, onWindow }) {
  const [anchor, setAnchor] = useState(null);
  const n = days.length;
  const choices = [
    {
      label: "This week",
      detail: windowLabel(days, n - WEEK, WEEK, startsAt),
      start: n - WEEK,
      length: WEEK,
    },
    {
      label: "Last week",
      detail: windowLabel(days, 0, WEEK, startsAt),
      start: 0,
      length: WEEK,
    },
    { label: "Last 14 days", detail: null, start: 0, length: n },
  ];
  return (
    <>
      <Button
        size="small"
        color="inherit"
        variant="outlined"
        aria-haspopup="menu"
        endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={13} />}
        onClick={(event) => setAnchor(event.currentTarget)}
      >
        {windowLabel(days, start, length, startsAt)}
      </Button>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        onKeyDown={(event) => event.stopPropagation()}
        MenuListProps={{ "aria-label": "Days shown" }}
      >
        {choices.map((choice) => (
          <MenuItem
            key={choice.label}
            selected={choice.start === start && choice.length === length}
            onClick={() => {
              setAnchor(null);
              onWindow(choice.start, choice.length);
            }}
          >
            <Box sx={{ flex: 1 }}>{choice.label}</Box>
            {choice.detail && (
              <Typography variant="s3" color="text.secondary" sx={{ pl: 2 }}>
                {choice.detail}
              </Typography>
            )}
          </MenuItem>
        ))}
      </Menu>
    </>
  );
}

RangePill.propTypes = {
  days: PropTypes.array.isRequired,
  startsAt: PropTypes.string,
  start: PropTypes.number.isRequired,
  length: PropTypes.number.isRequired,
  onWindow: PropTypes.func.isRequired,
};

export default function MapScrubber({
  days,
  startsAt = null,
  start,
  length,
  onWindow,
  playing,
  onPlay,
  canPlay = true,
  markers = [],
  compare = false,
  ghostRange = null,
  small = false,
}) {
  const track = useRef(null);
  const drag = useRef(null);
  const n = days.length;
  if (n < 2) return null;
  const at = (i) => `${(100 * i) / n}%`;
  const dayAt = (clientX) => {
    const box = track.current.getBoundingClientRect();
    return Math.floor(((clientX - box.left) / Math.max(1, box.width)) * n);
  };
  const move = (next) => {
    onPlay(false);
    onWindow(clamp(next, 0, n - length), length);
  };
  // A press on the week's days (on the bracket or above or below it, the
  // whole height of the track) grabs the week: it moves by the distance
  // dragged, never jumping its end to the pointer. A press on any other day
  // is a click on that day.
  const grab = (event) => {
    if (event.button !== undefined && event.button !== 0) return;
    const day = dayAt(event.clientX);
    if (day < start || day >= start + length) return;
    onPlay(false);
    event.currentTarget.setPointerCapture?.(event.pointerId);
    drag.current = { x: event.clientX, start, moved: false };
  };
  const pull = (event) => {
    const held = drag.current;
    if (!held || held.done) return;
    const box = track.current.getBoundingClientRect();
    const step = Math.round(
      ((event.clientX - held.x) / Math.max(1, box.width)) * n,
    );
    if (step) held.moved = true;
    const next = clamp(held.start + step, 0, n - length);
    if (next !== start) onWindow(next, length);
  };
  const release = () => {
    if (!drag.current) return;
    // The click that ends the press reads it, then it is let go.
    drag.current.done = true;
    setTimeout(() => {
      drag.current = null;
    }, 0);
  };
  const frame = {
    px: 1.5,
    py: small ? 0.5 : 0.75,
    borderTop: "1px solid",
    borderColor: "divider",
  };
  if (small)
    return (
      <Stack direction="row" alignItems="center" gap={1} sx={frame}>
        <RangePill
          days={days}
          startsAt={startsAt}
          start={start}
          length={length}
          onWindow={(s, l) => {
            onPlay(false);
            onWindow(s, l);
          }}
        />
        {canPlay && <PlayButton playing={playing} onPlay={onPlay} />}
      </Stack>
    );
  // The bracket spans the days the rings draw: the week before the one
  // shown, or the week before a release (`ghostRange`, [from, to)).
  let ghost = null;
  if (compare && ghostRange && ghostRange[1] > ghostRange[0])
    ghost = { from: ghostRange[0], to: ghostRange[1] };
  else if (compare && length === WEEK && start >= 1)
    ghost = { from: Math.max(0, start - WEEK), to: start };
  return (
    <Stack direction="row" alignItems="center" gap={1.5} sx={frame}>
      {canPlay && <PlayButton playing={playing} onPlay={onPlay} />}
      <Box
        ref={track}
        role="slider"
        tabIndex={0}
        aria-label="Week shown"
        aria-valuemin={0}
        aria-valuemax={n - length}
        aria-valuenow={start}
        aria-valuetext={windowLabel(days, start, length, startsAt)}
        onKeyDown={(event) => {
          const step = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
          if (!step) return;
          event.preventDefault();
          move(start + step);
        }}
        onPointerDown={grab}
        onPointerMove={pull}
        onPointerUp={release}
        onPointerCancel={release}
        onClick={(event) => {
          // A press on the week itself moves it only by dragging.
          if (drag.current) return;
          move(dayAt(event.clientX) - length + 1);
        }}
        sx={{
          position: "relative",
          flex: 1,
          minWidth: 0,
          height: 34,
          cursor: "pointer",
          userSelect: "none",
          "&:focus-visible": {
            outline: (t) => `2px solid ${t.palette.border.focus}`,
            outlineOffset: 2,
          },
        }}
      >
        <Box
          sx={{
            position: "absolute",
            left: 0,
            right: 0,
            top: 9,
            height: 2,
            borderRadius: 1,
            bgcolor: "action.hover",
          }}
        />
        {days.map((day, i) => (
          <React.Fragment key={day}>
            <Box
              sx={{
                position: "absolute",
                top: 7,
                left: at(i + 0.5),
                width: "1px",
                height: 6,
                bgcolor: "divider",
              }}
            />
            {i % 2 === 1 && (
              <Typography
                variant="s1"
                color="text.secondary"
                sx={{
                  position: "absolute",
                  top: 13,
                  left: at(i + 0.5),
                  transform: "translateX(-50%)",
                  whiteSpace: "nowrap",
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {tickName(days, i)}
              </Typography>
            )}
          </React.Fragment>
        ))}
        {markers.map((mark) => {
          const i = days.indexOf(mark.date);
          if (i < 0) return null;
          const side = releaseSide(i, start, length, n);
          return (
            <Tooltip key={mark.date} title={mark.title ?? mark.label} arrow>
              <Box
                sx={{
                  position: "absolute",
                  top: -2,
                  left: at(i),
                  height: 20,
                  borderLeft: "1px dashed",
                  borderColor: "text.disabled",
                  zIndex: 2,
                }}
              >
                <Typography
                  variant="s3"
                  color="text.secondary"
                  data-side={side}
                  sx={{
                    position: "absolute",
                    // Never on the week's bracket: inside it the label
                    // rises above the track; outside it, it sits beside its
                    // line on the side away from the bracket.
                    ...(side === "left" ? { right: 8 } : { left: 4 }),
                    top: side === "up" ? -14 : -2,
                    whiteSpace: "nowrap",
                    bgcolor: "background.paper",
                    pr: 0.25,
                  }}
                >
                  {mark.label}
                </Typography>
              </Box>
            </Tooltip>
          );
        })}
        {ghost && (
          <Box
            aria-hidden="true"
            data-ghost={`${ghost.from}-${ghost.to}`}
            sx={{
              position: "absolute",
              top: 3,
              height: 14,
              left: at(ghost.from),
              width: at(ghost.to - ghost.from),
              border: "1px dashed",
              borderColor: "text.disabled",
              borderRadius: 0.5,
              pointerEvents: "none",
            }}
          />
        )}
        <Tooltip title="Drag to move the week" arrow>
          <Box
            aria-hidden="true"
            sx={{
              position: "absolute",
              top: 3,
              height: 14,
              left: at(start),
              width: at(length),
              border: "1px solid",
              borderColor: "border.selected",
              borderRadius: 0.5,
              bgcolor: "action.selected",
              cursor: "grab",
              zIndex: 1,
            }}
          />
        </Tooltip>
      </Box>
    </Stack>
  );
}

MapScrubber.propTypes = {
  // The map's days (ISO dates), oldest first, and when the first begins.
  days: PropTypes.array.isRequired,
  startsAt: PropTypes.string,
  // The window drawn: its first day's index and its length in days.
  start: PropTypes.number.isRequired,
  length: PropTypes.number.isRequired,
  onWindow: PropTypes.func.isRequired,
  playing: PropTypes.bool.isRequired,
  onPlay: PropTypes.func.isRequired,
  // Play is off under reduced motion.
  canPlay: PropTypes.bool,
  // Releases on their days: {date, label, title}.
  markers: PropTypes.array,
  // Compare with last week: the week before as a dashed bracket.
  compare: PropTypes.bool,
  // The days the Compare rings draw, [from, to): the week before a
  // release when comparing with one. Else the week before the one shown.
  ghostRange: PropTypes.arrayOf(PropTypes.number),
  // A smaller map (a topic page's): a range pill and Play.
  small: PropTypes.bool,
};
