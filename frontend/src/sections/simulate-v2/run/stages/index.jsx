/**
 * Live stages — the "watch the agent work" panels.
 *
 * One per surface, because watching a voice call and watching a browser agent
 * have nothing in common visually. Each stage takes the focused task plus its
 * current step index and renders what is happening *right now*, so a viewer
 * can tell at a glance whether the agent is doing something sensible.
 */
import PropTypes from "prop-types";
import { useEffect, useRef } from "react";
import { alpha } from "@mui/material/styles";
import { Box, Stack, Tooltip, Typography, keyframes } from "@mui/material";
import Iconify from "src/components/iconify";
import CloneStage from "./CloneStage";
import CallPlayer from "./CallPlayer";
import MultiStage from "./MultiStage";
import BrowserWatch from "./BrowserWatch";
import { ChatThread, EmailThread } from "./ThreadView";
import ToolLog from "./ToolLog";
import TerminalLog from "./TerminalLog";
import { endedReasonFor } from "../../_mock/endedReason";

const bar = keyframes`
  0%, 100% { transform: scaleY(0.28); }
  50%      { transform: scaleY(1); }
`;

const clickRing = keyframes`
  0%   { transform: scale(0.4); opacity: .8; }
  100% { transform: scale(2.4); opacity: 0; }
`;

/* ── shell ───────────────────────────────────────────────────────────────── */

function StageShell({ children, sx }) {
  return (
    <Box
      sx={{
        flex: 1,
        minHeight: 0,
        display: "flex",
        flexDirection: "column",
        bgcolor: "background.neutral",
        ...sx,
      }}
    >
      {children}
    </Box>
  );
}
StageShell.propTypes = { children: PropTypes.node, sx: PropTypes.object };

function useAutoScroll(dep) {
  const ref = useRef(null);
  useEffect(() => {
    ref.current?.scrollTo({ top: 999999, behavior: "smooth" });
  }, [dep]);
  return ref;
}

/* ── voice ───────────────────────────────────────────────────────────────── */

export function VoiceStage({ task, stepIndex, live, agentVersion, provider }) {
  const scrollRef = useAutoScroll(`${stepIndex}:${task.status}`);
  const visible = task.steps.slice(0, stepIndex + 1);
  /* The dots belong to whoever speaks next, not to whoever just spoke. */
  const next = task.steps[stepIndex + 1];

  return (
    <StageShell>
      <CallPlayer
        task={task}
        stepIndex={stepIndex}
        live={live}
        callerName={task.persona?.name}
        agentName={agentVersion ? `Your agent ${agentVersion}` : "Your agent"}
        /* Vapi streams a live call; Retell and Bland: not checked. */
        canListenLive={!["retell", "bland"].includes(provider)}
        transcript={
          <Box ref={scrollRef} sx={{ p: 2.5 }}>
            <Stack spacing={1.5}>
              {visible.map((s, i) => (
                <Turn
                  key={s.id}
                  turn={s}
                  latest={live && i === visible.length - 1}
                />
              ))}
              {live && next && <TypingIndicator role={next.role} />}
            </Stack>
          </Box>
        }
        after={<CallEnded task={task} live={live} voice />}
      />
    </StageShell>
  );
}
VoiceStage.propTypes = {
  task: PropTypes.object,
  stepIndex: PropTypes.number,
  live: PropTypes.bool,
  agentVersion: PropTypes.string,
  provider: PropTypes.string,
};

/*
  Only the agent gets an accent, and it is the theme's own primary — monochrome
  in dark by brand-guide intent. Two hard-coded brand hues facing each other
  made the header the loudest thing on a screen whose actual signal is pass,
  fail and running.
*/
function Party({ label, sub, icon, color, accent, speaking, right }) {
  return (
    <Stack
      direction={right ? "row-reverse" : "row"}
      alignItems="center"
      spacing={1.25}
      sx={{ width: 160 }}
    >
      <Box
        sx={{
          position: "relative",
          display: "grid",
          placeItems: "center",
          flexShrink: 0,
        }}
      >
        {speaking && (
          <Box
            sx={{
              position: "absolute",
              width: 44,
              height: 44,
              borderRadius: "50%",
              border: "2px solid",
              borderColor: (t) =>
                alpha(
                  accent ? t.palette.primary.main : t.palette.text.disabled,
                  0.45,
                ),
              animation: `${clickRing} 1.4s ease-out infinite`,
            }}
          />
        )}
        <Box
          sx={{
            width: 36,
            height: 36,
            borderRadius: "50%",
            display: "grid",
            placeItems: "center",
            bgcolor: accent ? "status.discovery.bg" : "background.neutral",
            color: accent ? "primary.main" : "text.tertiary",
            border: "1px solid",
            borderColor: (t) =>
              alpha(
                accent ? t.palette.primary.main : t.palette.text.disabled,
                0.3,
              ),
          }}
        >
          <Iconify icon={icon} width={20} />
        </Box>
      </Box>
      <Box minWidth={0} sx={{ textAlign: right ? "right" : "left" }}>
        <Typography noWrap sx={{ typography: "s2", fontWeight: 600 }}>
          {label}
        </Typography>
        <Typography noWrap sx={{ typography: "s3", color: "text.tertiary" }}>
          {sub}
        </Typography>
      </Box>
    </Stack>
  );
}
Party.propTypes = {
  label: PropTypes.string,
  sub: PropTypes.string,
  icon: PropTypes.string,
  color: PropTypes.string,
  accent: PropTypes.bool,
  speaking: PropTypes.bool,
  right: PropTypes.bool,
};

function Waveform({ active, agent }) {
  const bars = [0.5, 0.8, 0.35, 1, 0.6, 0.9, 0.45, 0.75, 0.55, 0.95, 0.4, 0.7];
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={0.375}
      sx={{ height: 28 }}
    >
      {bars.map((h, i) => (
        <Box
          key={i}
          sx={{
            width: 3,
            height: 24,
            borderRadius: 2,
            bgcolor: agent ? "primary.main" : "text.disabled",
            opacity: active ? 0.9 : 0.25,
            transformOrigin: "center",
            transform: active ? undefined : "scaleY(0.2)",
            animation: active
              ? `${bar} ${0.7 + (i % 4) * 0.16}s ease-in-out infinite`
              : "none",
            animationDelay: `${i * 0.06}s`,
          }}
        />
      ))}
    </Stack>
  );
}
Waveform.propTypes = { active: PropTypes.bool, agent: PropTypes.bool };

/* Who said it. An actor is a third party with its own goal — never the
   caller — so it is named, and its turn is drawn apart from the caller's. */
function Turn({ turn }) {
  const isAgent = turn.role === "agent";
  const isActor = turn.role === "actor";
  /* The line the scenario failed on — where the agent gave in. */
  const failed = !!turn.failedHere;
  return (
    <Stack
      direction="row"
      spacing={1.25}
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
            failed
              ? "status.danger.border"
              : isAgent
                ? alpha(t.palette.primary.main, 0.3)
                : isActor
                  ? t.palette.text.disabled
                  : t.palette.divider,
          bgcolor: isAgent ? "status.discovery.bg" : "background.paper",
        }}
      >
        {isActor ? (
          <Stack
            direction="row"
            alignItems="center"
            spacing={0.5}
            sx={{ mb: 0.25 }}
          >
            <Iconify
              icon="solar:users-group-rounded-linear"
              width={12}
              sx={{ color: "text.tertiary" }}
            />
            <Typography
              sx={{ typography: "s3", fontWeight: 600, color: "text.tertiary" }}
            >
              {turn.actorName || "Actor"} · actor
            </Typography>
          </Stack>
        ) : (
          <Stack
            direction="row"
            alignItems="center"
            spacing={0.75}
            sx={{ mb: 0.25 }}
          >
            <Typography
              sx={{
                typography: "s3",
                fontWeight: 600,
                color: isAgent ? "primary.main" : "text.tertiary",
              }}
            >
              {isAgent ? "Agent" : "Caller"}
            </Typography>
            {failed && (
              <Stack
                direction="row"
                alignItems="center"
                spacing={0.375}
                sx={{ color: "status.danger.fg" }}
              >
                <Iconify icon="solar:close-circle-bold" width={12} />
                <Typography
                  sx={{ typography: "s3", fontWeight: 600, color: "inherit" }}
                >
                  Failed here
                </Typography>
              </Stack>
            )}
          </Stack>
        )}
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
Turn.propTypes = { turn: PropTypes.object, latest: PropTypes.bool };

/* How the call ended, in words a customer would use. The pipeline's own
   value ("simulator-ended-call") is what made a normal run sound broken, so
   it stays in the tooltip for whoever is debugging. */
const SETTLED = ["grading", "passed", "failed", "flaky", "unmeasured"];
function CallEnded({ task, live, voice }) {
  if (live || !SETTLED.includes(task.status)) return null;
  const { raw, label, tone } = endedReasonFor(task, { voice });
  const color =
    { warn: "status.warning.fg", error: "status.danger.fg" }[tone] ||
    "text.tertiary";
  return (
    <Stack direction="row" alignItems="center" spacing={1.25} sx={{ pt: 0.5 }}>
      <Box sx={{ flex: 1, borderTop: "1px solid", borderColor: "divider" }} />
      <Tooltip arrow title={`Reported by the pipeline as “${raw}”`}>
        <Stack direction="row" alignItems="center" spacing={0.5} sx={{ color }}>
          <Iconify
            icon={
              voice ? "solar:end-call-linear" : "solar:chat-round-check-linear"
            }
            width={14}
          />
          <Typography
            sx={{
              typography: "s3",
              fontWeight: 600,
              color: tone === "warn" ? "text.secondary" : "inherit",
            }}
          >
            {label}
          </Typography>
        </Stack>
      </Tooltip>
      <Box sx={{ flex: 1, borderTop: "1px solid", borderColor: "divider" }} />
    </Stack>
  );
}
CallEnded.propTypes = {
  task: PropTypes.object,
  live: PropTypes.bool,
  voice: PropTypes.bool,
};

function TypingIndicator({ role }) {
  const isAgent = role === "agent";
  return (
    <Stack
      direction="row"
      sx={{ justifyContent: isAgent ? "flex-end" : "flex-start" }}
    >
      <Stack
        direction="row"
        spacing={0.5}
        alignItems="center"
        sx={{
          px: 1.5,
          py: 1,
          borderRadius: "8px",
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
        }}
      >
        {[0, 1, 2].map((i) => (
          <Box
            key={i}
            sx={{
              width: 5,
              height: 5,
              borderRadius: "50%",
              bgcolor: isAgent ? "primary.main" : "text.tertiary",
              animation: `${bar} 1s ease-in-out infinite`,
              animationDelay: `${i * 0.16}s`,
            }}
          />
        ))}
      </Stack>
    </Stack>
  );
}
TypingIndicator.propTypes = { role: PropTypes.string };

/* ── chat ────────────────────────────────────────────────────────────────── */

export function ChatStage({ task, stepIndex, live }) {
  const next = task.steps[stepIndex + 1];
  return (
    <StageShell>
      <ChatThread
        task={task}
        stepIndex={stepIndex}
        live={live}
        typing={next ? <TypingIndicator role={next.role} /> : null}
        footer={<CallEnded task={task} live={live} voice={false} />}
      />
    </StageShell>
  );
}
ChatStage.propTypes = {
  task: PropTypes.object,
  stepIndex: PropTypes.number,
  live: PropTypes.bool,
};

/* ── tools and terminal ──────────────────────────────────────────────────── */

export function ToolStage(props) {
  return <ToolLog {...props} />;
}
export function TerminalStage(props) {
  return <TerminalLog {...props} />;
}

/* ── email ───────────────────────────────────────────────────────────────── */

export function EmailStage({ task, stepIndex, live }) {
  return (
    <StageShell>
      <EmailThread task={task} stepIndex={stepIndex} live={live} />
    </StageShell>
  );
}
EmailStage.propTypes = {
  task: PropTypes.object,
  stepIndex: PropTypes.number,
  live: PropTypes.bool,
};

/* ── simulation ──────────────────────────────────────────────────────────── */

/**
 * Robotics and game environments.
 *
 * The two things that matter while a policy runs are where it is in the scene
 * and whether reward is climbing, so the viewport and the reward trace get the
 * space. The action log underneath is the trajectory in text.
 */
export function SimStage({ task, stepIndex, live }) {
  const scrollRef = useAutoScroll(stepIndex);
  const visible = task.steps.slice(0, stepIndex + 1);
  const current = task.steps[stepIndex];
  const reward = current?.reward ?? 0;

  // Deterministic path across the scene so the marker reads as intent.
  const pos = {
    x: 18 + Math.min(stepIndex, 7) * 9,
    y: 62 - Math.sin(Math.min(stepIndex, 7) / 2) * 26,
  };

  return (
    <StageShell>
      <Box
        sx={{
          flex: 1,
          minHeight: 0,
          display: "flex",
          flexDirection: "column",
          p: 2,
        }}
      >
        {/* viewport */}
        <Box
          sx={{
            flex: 1,
            minHeight: 0,
            position: "relative",
            overflow: "hidden",
            borderRadius: "8px",
            border: "1px solid",
            borderColor: "divider",
            // eslint-disable-next-line no-restricted-syntax -- ds: data colour
            bgcolor: (t) => (t.palette.mode === "dark" ? "#0d0d12" : "#f4f4f7"),
          }}
        >
          {/* ground grid */}
          <Box
            sx={{
              position: "absolute",
              inset: 0,
              backgroundImage: (t) => {
                const line = alpha(t.palette.text.primary, 0.07);
                return `linear-gradient(${line} 1px, transparent 1px), linear-gradient(90deg, ${line} 1px, transparent 1px)`;
              },
              backgroundSize: "32px 32px",
            }}
          />

          {/* goal */}
          <Box
            sx={{
              position: "absolute",
              left: "78%",
              top: "46%",
              width: 26,
              height: 26,
              borderRadius: "50%",
              border: "2px dashed",
              borderColor: "status.success.border",
            }}
          />

          {/* the agent in the scene */}
          <Box
            sx={{
              position: "absolute",
              left: `${pos.x}%`,
              top: `${pos.y}%`,
              transition:
                "left .6s cubic-bezier(.4,0,.2,1), top .6s cubic-bezier(.4,0,.2,1)",
            }}
          >
            {live && (
              <Box
                sx={{
                  position: "absolute",
                  left: -10,
                  top: -10,
                  width: 34,
                  height: 34,
                  borderRadius: "50%",
                  border: "2px solid",
                  borderColor: "status.discovery.border",
                  animation: `${clickRing} 1.5s ease-out infinite`,
                }}
              />
            )}
            <Box
              sx={{
                width: 14,
                height: 14,
                borderRadius: "4px",
                bgcolor: "primary.main",
                // eslint-disable-next-line no-restricted-syntax -- ds: data colour
                boxShadow: `0 0 14px ${alpha("#7857FC", 0.8)}`,
              }}
            />
          </Box>

          {/* episode + reward readout */}
          <Stack
            direction="row"
            alignItems="center"
            spacing={1.5}
            sx={{
              position: "absolute",
              left: 12,
              right: 12,
              bottom: 12,
              px: 1.5,
              py: 1,
              borderRadius: 1,
              bgcolor: (t) => alpha(t.palette.background.paper, 0.85),
              border: "1px solid",
              borderColor: "divider",
              backdropFilter: "blur(6px)",
            }}
          >
            <Typography
              sx={{ typography: "s3", color: "text.tertiary", flexShrink: 0 }}
            >
              step {Math.max(0, stepIndex) + 1}/{task.steps.length}
            </Typography>
            <Box
              sx={{
                flex: 1,
                height: 5,
                borderRadius: 3,
                bgcolor: "background.neutral",
                overflow: "hidden",
              }}
            >
              <Box
                sx={{
                  height: "100%",
                  width: `${reward * 100}%`,
                  bgcolor: "primary.main",
                  transition: "width .5s ease",
                }}
              />
            </Box>
            <Typography
              sx={{
                typography: "s2",
                fontWeight: 600,
                color: "primary.main",
                flexShrink: 0,
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {reward.toFixed(2)}
            </Typography>
          </Stack>
        </Box>

        {/* trajectory */}
        <Box
          ref={scrollRef}
          sx={{
            mt: 1.5,
            maxHeight: 132,
            overflow: "auto",
            borderRadius: "8px",
            border: "1px solid",
            borderColor: "divider",
            bgcolor: "background.paper",
          }}
        >
          <Stack
            divider={
              <Box sx={{ borderBottom: "1px solid", borderColor: "divider" }} />
            }
          >
            {visible.slice(-6).map((s) => (
              <Stack
                key={s.id}
                direction="row"
                alignItems="center"
                spacing={1.25}
                sx={{ px: 1.5, py: 0.875 }}
              >
                <Box
                  sx={{
                    px: 0.75,
                    height: 18,
                    borderRadius: "4px",
                    display: "grid",
                    placeItems: "center",
                    flexShrink: 0,
                    bgcolor: "status.discovery.bg",
                    color: "primary.main",
                  }}
                >
                  <Typography
                    sx={{
                      typography: "s3",
                      fontWeight: 600,
                      fontFamily: "ui-monospace, Menlo, monospace",
                    }}
                  >
                    {s.action}
                  </Typography>
                </Box>
                <Typography
                  noWrap
                  sx={{
                    flex: 1,
                    typography: "s3",
                    fontFamily: "ui-monospace, Menlo, monospace",
                    color: "text.secondary",
                  }}
                >
                  {s.obs}
                </Typography>
                <Typography
                  noWrap
                  sx={{
                    typography: "s3",
                    color: "text.tertiary",
                    maxWidth: 220,
                    display: { xs: "none", lg: "block" },
                  }}
                >
                  {s.note}
                </Typography>
              </Stack>
            ))}
          </Stack>
        </Box>
      </Box>
    </StageShell>
  );
}
SimStage.propTypes = {
  task: PropTypes.object,
  stepIndex: PropTypes.number,
  live: PropTypes.bool,
};

/* ── router ──────────────────────────────────────────────────────────────── */

const STAGES = {
  voice: VoiceStage,
  chat: ChatStage,
  browser: BrowserWatch,
  tools: ToolStage,
  terminal: TerminalStage,
  email: EmailStage,
  sim: SimStage,
  multi: MultiStage,
};

/*
  For clone-backed environments the star of the live view is the
  sandbox surface — Slack channel filling with the agent's replies,
  Notion rows getting comments, Salesforce tasks logging. The persona
  ↔ agent chat is a poor fit here because the agent's real work is
  writes to the twinned services, not a spoken conversation.
  CloneStage is chosen over the modality-based STAGES when the caller
  passes twinBacking.
*/
export default function Stage({
  stage,
  task,
  stepIndex,
  live,
  twinBacking,
  agentVersion,
  provider,
  screen,
  sites,
}) {
  if (!task) return null;
  if (twinBacking?.services?.length) {
    return (
      <CloneStage
        task={task}
        stepIndex={stepIndex}
        live={live}
        twinBacking={twinBacking}
      />
    );
  }
  const Cmp = STAGES[stage] || VoiceStage;
  return (
    <Cmp
      task={task}
      stepIndex={stepIndex}
      live={live}
      agentVersion={agentVersion}
      provider={provider}
      {...(Cmp === BrowserWatch && { screen: !!screen, sites })}
    />
  );
}
Stage.propTypes = {
  stage: PropTypes.string,
  task: PropTypes.object,
  stepIndex: PropTypes.number,
  live: PropTypes.bool,
  twinBacking: PropTypes.object,
  agentVersion: PropTypes.string,
  provider: PropTypes.string,
  /* The agent works the screen (computer use), not the page. */
  screen: PropTypes.bool,
  /* The sites the environment's browser may open. */
  sites: PropTypes.array,
};
