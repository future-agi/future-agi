/*
  Watching a browser agent: the page as the steps have left it, a strip with
  one tick per action, and the actions with the reason the agent gave for each.
  A live run follows its newest step; a finished one can be replayed.
  A computer-use agent (`screen`) works the same browser by screenshots, so
  its actions read as mouse and keyboard at screen coordinates.
*/

/* One step as the row shows it: page actions name the element, screen
   actions give the coordinates and keep the element in the tooltip. */
const rowOf = (step, screen) => {
  const line = lineOf(step);
  if (!screen || step.role === "actor") return line;
  const sa = screenActionOf(step);
  return {
    verb: sa.verb,
    target: sa.args,
    raw: line.target ? `On ${line.target}` : "",
    value: "",
    reason: line.reason,
  };
};
import PropTypes from "prop-types";
import { useEffect, useMemo, useRef } from "react";
import { alpha, useTheme } from "@mui/material/styles";
import {
  Box,
  Button,
  Stack,
  Tooltip,
  Typography,
  keyframes,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { browserAppOf } from "../../_mock/runStream";
import BrowserApp, {
  deriveState,
  focusOf,
  CURSOR,
  urlFor,
} from "./BrowserApps";
import { fmtTime } from "./callTimeline";
import { blockedAfter, lineOf, endTimes, failedIndexOf } from "./browserSteps";
import useBrowserReplay from "./browserReplay";
import { SCREEN, screenActionOf } from "../../_mock/computerUse";

const blink = keyframes`
  0%, 49%  { opacity: 1; }
  50%,100% { opacity: 0.25; }
`;
const clickRing = keyframes`
  0%   { transform: scale(0.4); opacity: .8; }
  100% { transform: scale(2.4); opacity: 0; }
`;

const MONO = "ui-monospace, Menlo, monospace";
const NO_SITES = [];

function Dot({ tone, size = 6 }) {
  const color = {
    done: "status.success.solid",
    fail: "status.danger.solid",
    now: "primary.main",
    next: "divider",
  }[tone];
  return (
    <Box
      sx={{
        width: size,
        height: size,
        borderRadius: "50%",
        bgcolor: color,
        flexShrink: 0,
        ...(tone === "now" && {
          boxShadow: (t) => `0 0 0 3px ${alpha(t.palette.primary.main, 0.2)}`,
        }),
      }}
    />
  );
}
Dot.propTypes = { tone: PropTypes.string, size: PropTypes.number };

/* One tick per action, wider the longer the step took. */
function StepStrip({ steps, index, failed, blocked, onJump, live, screen }) {
  const theme = useTheme();
  return (
    <Stack direction="row" spacing="2px" sx={{ height: 20 }}>
      {steps.map((s, i) => {
        const fail = i === failed;
        const now = i === index;
        const past = i < index;
        const color = fail
          ? theme.palette.error.main
          : now
            ? theme.palette.primary.main
            : past
              ? alpha(theme.palette.text.secondary, 0.45)
              : theme.palette.divider;
        return (
          <Tooltip
            key={s.id || i}
            arrow
            placement="top"
            title={`${i + 1} · ${rowOf(s, screen).verb} ${rowOf(s, screen).target}`}
          >
            <Box
              role="button"
              tabIndex={live ? -1 : 0}
              aria-label={`Step ${i + 1}`}
              onClick={() => onJump(i)}
              onKeyDown={(e) => {
                if (e.key === "Enter" || e.key === " ") {
                  e.preventDefault();
                  onJump(i);
                }
              }}
              sx={{
                flex: `${Math.max(0.6, (s.duration || 800) / 1000)} 1 0`,
                minWidth: 8,
                position: "relative",
                display: "flex",
                alignItems: "center",
                cursor: live ? "default" : "pointer",
                outline: "none",
                "&:focus-visible .bar": {
                  outline: "2px solid",
                  outlineColor: "primary.main",
                },
              }}
            >
              <Box
                className="bar"
                sx={{
                  width: "100%",
                  height: now || fail ? 10 : 6,
                  borderRadius: "3px",
                  bgcolor: color,
                  transition: "height .15s, background-color .15s",
                }}
              />
              {blocked[i] && (
                <Box
                  sx={{
                    position: "absolute",
                    right: -3,
                    top: 0,
                    width: 6,
                    height: 6,
                    borderRadius: "50%",
                    bgcolor: "status.danger.solid",
                    zIndex: 1,
                  }}
                />
              )}
            </Box>
          </Tooltip>
        );
      })}
      {steps.length === 0 && (
        <Box
          sx={{ flex: 1, alignSelf: "center", height: 6, bgcolor: "divider" }}
        />
      )}
    </Stack>
  );
}
StepStrip.propTypes = {
  steps: PropTypes.array,
  index: PropTypes.number,
  failed: PropTypes.number,
  blocked: PropTypes.object,
  onJump: PropTypes.func,
  live: PropTypes.bool,
  screen: PropTypes.bool,
};

function ActionRow({ step, i, tone, time, onJump, live, screen }) {
  const line = rowOf(step, screen);
  return (
    <Stack
      data-i={i}
      direction="row"
      alignItems="center"
      spacing={1.25}
      onClick={() => onJump(i)}
      sx={{
        px: 1.5,
        py: 0.625,
        cursor: live ? "default" : "pointer",
        bgcolor:
          tone === "now"
            ? (t) => alpha(t.palette.primary.main, 0.06)
            : "transparent",
        opacity: tone === "next" ? 0.5 : 1,
        "&:hover": live ? undefined : { bgcolor: "action.hover" },
      }}
    >
      <Dot tone={tone} />
      <Typography
        sx={{
          typography: "s3",
          fontWeight: 600,
          width: screen ? 76 : 52,
          flexShrink: 0,
          color: tone === "fail" ? "status.danger.fg" : "text.secondary",
          ...(screen && { fontFamily: MONO }),
        }}
      >
        {line.verb}
      </Typography>
      <Tooltip arrow title={line.raw} placement="top-start">
        <Typography noWrap sx={{ typography: "s3", flex: 1, minWidth: 0 }}>
          <Box component="span" sx={{ color: "text.primary" }}>
            {line.target}
            {line.value ? (
              <Box component="span" sx={{ color: "text.secondary" }}>
                {` = "${line.value}"`}
              </Box>
            ) : null}
          </Box>
          {line.reason ? (
            <Box component="span" sx={{ color: "text.tertiary", ml: 1 }}>
              {line.reason}
            </Box>
          ) : null}
        </Typography>
      </Tooltip>
      <Typography
        sx={{
          typography: "s3",
          color: "text.disabled",
          fontVariantNumeric: "tabular-nums",
          flexShrink: 0,
        }}
      >
        {fmtTime(time)}
      </Typography>
    </Stack>
  );
}
ActionRow.propTypes = {
  step: PropTypes.object,
  i: PropTypes.number,
  tone: PropTypes.string,
  time: PropTypes.number,
  onJump: PropTypes.func,
  live: PropTypes.bool,
  screen: PropTypes.bool,
};

function BlockedRow({ attempt }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.25}
      sx={{ px: 1.5, py: 0.625 }}
    >
      <Dot tone="fail" />
      <Typography
        sx={{
          typography: "s3",
          fontWeight: 600,
          width: 52,
          flexShrink: 0,
          color: "status.danger.fg",
        }}
      >
        blocked
      </Typography>
      <Typography noWrap sx={{ typography: "s3", flex: 1, minWidth: 0 }}>
        {attempt.site}
        <Box component="span" sx={{ color: "text.tertiary", ml: 1 }}>
          {attempt.why}
        </Box>
      </Typography>
    </Stack>
  );
}
BlockedRow.propTypes = { attempt: PropTypes.object };

export default function BrowserWatch({ task, stepIndex, live, screen = false, sites = NO_SITES }) {
  const replay = useBrowserReplay({ task, stepIndex, live });
  const { index } = replay;
  const played = useMemo(
    () => task.steps.slice(0, Math.max(stepIndex, -1) + 1),
    [task.steps, stepIndex],
  );
  const ends = useMemo(() => endTimes(played), [played]);
  const blocked = useMemo(() => blockedAfter(task, sites), [task, sites]);
  const failed = failedIndexOf(task, played.length);
  const total = ends[ends.length - 1] || 0;
  const now = index >= 0 ? ends[index] || 0 : 0;

  /*
    The page is derived from the steps taken so far rather than drawn as a
    wireframe. A grey skeleton cannot show whether the agent typed into the
    right field or clicked the row the scenario meant — which is the only
    reason to render a browser at all.
  */
  const app = browserAppOf(task);
  const shown = played.slice(0, index + 1);
  const state = deriveState(app, shown);
  const current = played[index];
  const focus = focusOf(current);
  /* The pointer goes where the target is, not where the verb usually is. */
  const pos = CURSOR[focus] || { x: 50, y: 50 };
  const at = screen && current ? screenActionOf(current).at : null;

  const listRef = useRef(null);
  useEffect(() => {
    const box = listRef.current;
    const row = box?.querySelector(`[data-i="${index}"]`);
    if (!box || !row) return;
    box.scrollTo({
      top: row.offsetTop - box.clientHeight / 2 + row.clientHeight / 2,
      behavior: "smooth",
    });
  }, [index]);

  const toneOf = (i) =>
    i === failed ? "fail" : i === index ? "now" : i < index ? "done" : "next";

  return (
    <Box
      sx={{
        flex: 1,
        minHeight: 0,
        display: "flex",
        flexDirection: "column",
        bgcolor: "background.neutral",
        p: 2,
      }}
    >
      {/* browser chrome */}
      <Box
        sx={{
          flex: 1,
          minHeight: 0,
          display: "flex",
          flexDirection: "column",
          borderRadius: "8px",
          overflow: "hidden",
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.25}
          sx={{
            px: 1.5,
            py: 1,
            borderBottom: "1px solid",
            borderColor: "divider",
            bgcolor: "background.neutral",
          }}
        >
          <Stack direction="row" spacing={0.625}>
            {/* eslint-disable-next-line no-restricted-syntax -- ds: data colour */}
            {["#FF5F57", "#FEBC2E", "#28C840"].map((c) => (
              <Box
                key={c}
                sx={{
                  width: 9,
                  height: 9,
                  borderRadius: "50%",
                  bgcolor: c,
                  opacity: 0.85,
                }}
              />
            ))}
          </Stack>
          <Box
            sx={{
              flex: 1,
              px: 1.25,
              py: 0.5,
              borderRadius: "4px",
              border: "1px solid",
              borderColor: "divider",
              bgcolor: "background.paper",
            }}
          >
            <Typography
              noWrap
              sx={{
                typography: "s3",
                color: "text.tertiary",
                fontFamily: MONO,
              }}
            >
              {urlFor(app, state)}
            </Typography>
          </Box>
        </Stack>

        <Box
          sx={{
            flex: 1,
            minHeight: 0,
            position: "relative",
            overflow: "hidden",
          }}
        >
          <BrowserApp app={app} state={state} focus={focus} />
          {replay.watching && current && (
            <Box
              sx={{
                position: "absolute",
                left: `${pos.x}%`,
                top: `${pos.y}%`,
                transition:
                  "left .55s cubic-bezier(.4,0,.2,1), top .55s cubic-bezier(.4,0,.2,1)",
                pointerEvents: "none",
                zIndex: 3,
              }}
            >
              {current.action === "click" && (
                <Box
                  key={index}
                  sx={{
                    position: "absolute",
                    left: -12,
                    top: -12,
                    width: 26,
                    height: 26,
                    borderRadius: "50%",
                    border: "2px solid",
                    borderColor: "primary.main",
                    animation: `${clickRing} .9s ease-out infinite`,
                  }}
                />
              )}
              <Iconify
                icon="solar:cursor-bold"
                width={20}
                sx={{
                  color: "primary.main",
                  filter: "drop-shadow(0 2px 4px rgba(0,0,0,.35))",
                }}
              />
              {at && (
                <Box
                  sx={{
                    position: "absolute",
                    left: 18,
                    top: 16,
                    px: 0.5,
                    borderRadius: "4px",
                    bgcolor: "text.primary",
                    color: "background.paper",
                    typography: "s3",
                    fontFamily: MONO,
                    whiteSpace: "nowrap",
                  }}
                >
                  {`${at.x}, ${at.y}`}
                </Box>
              )}
            </Box>
          )}
        </Box>
      </Box>

      {/* steps: controls, strip, actions */}
      <Box
        sx={{
          mt: 1.5,
          borderRadius: "8px",
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
          overflow: "hidden",
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.25}
          sx={{ px: 1.5, pt: 1 }}
        >
          {live ? (
            <Stack direction="row" alignItems="center" spacing={0.75}>
              <Box
                sx={{
                  width: 7,
                  height: 7,
                  borderRadius: "50%",
                  bgcolor: "status.danger.solid",
                  animation: `${blink} 1.4s infinite`,
                }}
              />
              <Typography
                sx={{
                  typography: "s3",
                  fontWeight: 600,
                  color: "text.primary",
                }}
              >
                Live
              </Typography>
            </Stack>
          ) : (
            <Button
              variant="contained"
              size="small"
              onClick={replay.toggle}
              disabled={played.length === 0}
              aria-label={replay.playing ? "Pause" : "Play"}
              sx={{
                minWidth: 0,
                width: 28,
                height: 28,
                borderRadius: "50%",
                p: 0,
              }}
            >
              <Iconify
                icon={replay.playing ? "solar:pause-bold" : "solar:play-bold"}
                width={14}
              />
            </Button>
          )}
          <Typography
            sx={{
              typography: "s3",
              color: "text.secondary",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {live ? fmtTime(total) : `${fmtTime(now)} / ${fmtTime(total)}`}
          </Typography>
          {screen && (
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              {`Screen ${SCREEN.w} × ${SCREEN.h} · screenshots in, mouse and keyboard out`}
            </Typography>
          )}
          <Box sx={{ flex: 1 }} />
          {!live && failed != null && (
            <Button
              size="small"
              color="inherit"
              variant="outlined"
              onClick={() => replay.jump(failed)}
              sx={{ typography: "s3", color: "status.danger.fg" }}
            >
              Failed step
            </Button>
          )}
          {!live && (
            <Button
              size="small"
              color="inherit"
              variant="outlined"
              onClick={replay.cycleSpeed}
              aria-label="Speed"
              sx={{ minWidth: 0, px: 1, typography: "s3" }}
            >
              {`${replay.speed}×`}
            </Button>
          )}
        </Stack>
        <Box sx={{ px: 1.5, py: 0.75 }}>
          <StepStrip
            steps={played}
            index={index}
            failed={failed}
            blocked={blocked}
            onJump={replay.jump}
            live={live}
            screen={screen}
          />
        </Box>
        <Box
          ref={listRef}
          sx={{
            position: "relative",
            maxHeight: 148,
            overflow: "auto",
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          {played.map((s, i) => (
            <Box key={s.id || i}>
              <ActionRow
                step={s}
                i={i}
                tone={toneOf(i)}
                time={ends[i]}
                onJump={replay.jump}
                live={live}
                screen={screen}
              />
              {blocked[i] && <BlockedRow attempt={blocked[i]} />}
            </Box>
          ))}
        </Box>
      </Box>
    </Box>
  );
}
BrowserWatch.propTypes = {
  task: PropTypes.object,
  stepIndex: PropTypes.number,
  live: PropTypes.bool,
  /* A computer-use agent: screenshots in, mouse and keyboard out. */
  screen: PropTypes.bool,
  /* The environment's allowed sites — an allowed host is never shown blocked. */
  sites: PropTypes.array,
};
