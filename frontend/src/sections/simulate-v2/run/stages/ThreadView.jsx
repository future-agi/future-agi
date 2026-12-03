/*
  Watching a chat or an email run: the conversation, with the agent's tool
  calls on one line each between turns, and the turn the scenario failed on
  marked. Same header shape as the call player (turn count, flag chip, Next
  flag) so voice, chat and email read as one family.
*/
import PropTypes from "prop-types";
import { useEffect, useMemo, useRef, useState } from "react";
import { alpha } from "@mui/material/styles";
import {
  Box,
  Button,
  ButtonBase,
  Stack,
  Typography,
  keyframes,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { PersonaBadge } from "../../components/primitives";
import {
  callToneOf,
  callsAfterSteps,
  callsBeforeTurns,
  flagIndexOf,
  resultOf,
  shortArgs,
} from "./threadCalls";

const MONO = "ui-monospace, Menlo, monospace";
const pulse = keyframes`
  0%, 100% { opacity: 1; }
  50%      { opacity: 0.35; }
`;

const TONE = {
  ok: "status.success.solid",
  slow: "status.warning.solid",
  error: "status.danger.solid",
};

/* ── tool call ───────────────────────────────────────────────────────────── */

function ToolLine({ call }) {
  const [open, setOpen] = useState(false);
  const tone = callToneOf(call);
  const args = shortArgs(call.args);
  const detail = Object.entries(call.args || {});
  return (
    <Box sx={{ maxWidth: "78%", minWidth: 0 }}>
      <ButtonBase
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 0.75,
          maxWidth: "100%",
          px: 1,
          py: 0.25,
          borderRadius: "6px",
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
          typography: "s3",
          color: "text.secondary",
          "&:hover": { bgcolor: "action.hover" },
        }}
      >
        <Box
          sx={{
            width: 6,
            height: 6,
            borderRadius: "50%",
            bgcolor: TONE[tone],
            flexShrink: 0,
          }}
        />
        <Box
          component="span"
          sx={{ fontFamily: MONO, fontWeight: 600, color: "text.primary" }}
        >
          {call.name}
        </Box>
        {args && (
          <Box
            component="span"
            sx={{
              color: "text.tertiary",
              overflow: "hidden",
              textOverflow: "ellipsis",
              whiteSpace: "nowrap",
              minWidth: 0,
            }}
          >
            {args}
          </Box>
        )}
        {call.ms != null && (
          <Box
            component="span"
            sx={{
              color: "text.tertiary",
              fontVariantNumeric: "tabular-nums",
              flexShrink: 0,
            }}
          >
            {`${call.ms} ms`}
          </Box>
        )}
        <Iconify
          icon={
            open
              ? "solar:alt-arrow-down-linear"
              : "solar:alt-arrow-right-linear"
          }
          width={12}
          sx={{ color: "text.tertiary", flexShrink: 0 }}
        />
      </ButtonBase>
      {open && (
        <Box
          sx={{
            mt: 0.5,
            px: 1,
            py: 0.5,
            borderRadius: "6px",
            border: "1px solid",
            borderColor: "divider",
            bgcolor: "background.paper",
            fontFamily: MONO,
            typography: "s3",
          }}
        >
          {detail.map(([k, v]) => (
            <Stack key={k} direction="row" spacing={1}>
              <Box component="span" sx={{ color: "text.tertiary", width: 56 }}>
                {k}
              </Box>
              <Box component="span" sx={{ wordBreak: "break-all" }}>
                {typeof v === "string" ? v : JSON.stringify(v)}
              </Box>
            </Stack>
          ))}
          <Stack direction="row" spacing={1}>
            <Box component="span" sx={{ color: "text.tertiary", width: 56 }}>
              result
            </Box>
            <Box
              component="span"
              sx={{
                color: tone === "error" ? "status.danger.fg" : "text.primary",
              }}
            >
              {call.fault?.kind || resultOf(call) || "ok"}
            </Box>
          </Stack>
        </Box>
      )}
    </Box>
  );
}
ToolLine.propTypes = { call: PropTypes.object.isRequired };

/* ── header ──────────────────────────────────────────────────────────────── */

function ThreadHeader({ lead, count, flagged, onNext, live, empty }) {
  const state = live ? "Live" : empty ? "" : "Closed";
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.25}
      sx={{
        px: 2,
        py: 1,
        borderBottom: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
      }}
    >
      <Box sx={{ minWidth: 0 }}>{lead}</Box>
      <Typography
        sx={{
          typography: "s3",
          color: "text.tertiary",
          fontVariantNumeric: "tabular-nums",
          flexShrink: 0,
        }}
      >
        {count}
      </Typography>
      {flagged && (
        <Typography
          sx={{
            typography: "s3",
            fontWeight: 600,
            color: "error.main",
            px: 1,
            borderRadius: 10,
            bgcolor: (t) => alpha(t.palette.error.main, 0.1),
            flexShrink: 0,
          }}
        >
          1 flag
        </Typography>
      )}
      <Box sx={{ flex: 1 }} />
      {flagged && (
        <Button
          size="small"
          color="inherit"
          variant="outlined"
          onClick={onNext}
          sx={{ typography: "s3", flexShrink: 0 }}
        >
          Next flag
        </Button>
      )}
      {state && (
        <Stack direction="row" alignItems="center" spacing={0.625}>
          <Box
            sx={{
              width: 6,
              height: 6,
              borderRadius: "50%",
              bgcolor: live ? "status.success.solid" : "text.tertiary",
            }}
          />
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            {state}
          </Typography>
        </Stack>
      )}
    </Stack>
  );
}
ThreadHeader.propTypes = {
  lead: PropTypes.node,
  count: PropTypes.string,
  flagged: PropTypes.bool,
  onNext: PropTypes.func,
  live: PropTypes.bool,
  empty: PropTypes.bool,
};

const toCount = (n, one, many, tools) =>
  `${n} ${n === 1 ? one : many}${tools ? ` · ${tools} ${tools === 1 ? "tool" : "tools"}` : ""}`;

/* Scroll to the end while the run is live; once settled, to the flag if any. */
function useThreadScroll(dep, settledFlag) {
  const ref = useRef(null);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const flag = settledFlag ? el.querySelector("[data-flag]") : null;
    if (flag) flag.scrollIntoView({ block: "center", behavior: "smooth" });
    else el.scrollTo({ top: 999999, behavior: "smooth" });
  }, [dep, settledFlag]);
  return ref;
}

const jumpToFlag = (ref) =>
  ref.current
    ?.querySelector("[data-flag]")
    ?.scrollIntoView({ block: "center", behavior: "smooth" });

/* ── chat ────────────────────────────────────────────────────────────────── */

function Bubble({ turn, flagged }) {
  const isAgent = turn.role === "agent";
  const isActor = turn.role === "actor";
  return (
    <Stack
      direction="row"
      data-flag={flagged ? "" : undefined}
      sx={{ justifyContent: isAgent ? "flex-end" : "flex-start" }}
    >
      <Box
        sx={{
          maxWidth: "78%",
          px: 1.25,
          py: 0.75,
          borderRadius: "8px",
          border: isActor ? "1px dashed" : "1px solid",
          borderColor: (t) =>
            flagged
              ? "status.danger.border"
              : isAgent
                ? alpha(t.palette.primary.main, 0.3)
                : isActor
                  ? t.palette.text.disabled
                  : t.palette.divider,
          bgcolor: flagged
            ? "status.danger.bg"
            : isAgent
              ? "status.discovery.bg"
              : "background.paper",
        }}
      >
        <Stack direction="row" alignItems="center" spacing={0.75}>
          <Typography
            sx={{
              typography: "s3",
              fontWeight: 600,
              color: isAgent ? "primary.main" : "text.tertiary",
            }}
          >
            {isAgent
              ? "Agent"
              : isActor
                ? `${turn.actorName || "Actor"} · actor`
                : "Caller"}
          </Typography>
          {flagged && (
            <Stack
              direction="row"
              alignItems="center"
              spacing={0.375}
              sx={{ color: "status.danger.fg" }}
            >
              <Iconify icon="solar:flag-linear" width={12} />
              <Typography
                sx={{ typography: "s3", fontWeight: 600, color: "inherit" }}
              >
                Failed here
              </Typography>
            </Stack>
          )}
        </Stack>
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
Bubble.propTypes = { turn: PropTypes.object, flagged: PropTypes.bool };

export function ChatThread({ task, stepIndex, live, typing, footer }) {
  const visible = useMemo(
    () => task.steps.slice(0, stepIndex + 1),
    [task.steps, stepIndex],
  );
  const calls = useMemo(
    () => callsBeforeTurns(visible, task.callLog?.calls),
    [visible, task.callLog?.calls],
  );
  const flagAt = flagIndexOf(task, visible.length);
  const toolCount = Object.values(calls).reduce((n, l) => n + l.length, 0);
  const ref = useThreadScroll(
    `${stepIndex}:${task.status}`,
    !live && flagAt >= 0,
  );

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
      <ThreadHeader
        lead={<PersonaBadge persona={task.persona} compact />}
        count={toCount(visible.length, "turn", "turns", toolCount)}
        flagged={flagAt >= 0}
        onNext={() => jumpToFlag(ref)}
        live={live}
        empty={visible.length === 0}
      />
      <Box ref={ref} sx={{ flex: 1, overflow: "auto", px: 2, py: 1.5 }}>
        <Stack spacing={0.75}>
          {visible.map((s, i) => (
            <Stack key={s.id} spacing={0.5} alignItems="flex-end">
              {(calls[i] || []).map((c) => (
                <ToolLine key={c.id} call={c} />
              ))}
              <Box sx={{ width: "100%" }}>
                <Bubble turn={s} flagged={i === flagAt} />
              </Box>
            </Stack>
          ))}
          {live && typing}
          {footer}
        </Stack>
      </Box>
    </Box>
  );
}
ChatThread.propTypes = {
  task: PropTypes.object.isRequired,
  stepIndex: PropTypes.number,
  live: PropTypes.bool,
  typing: PropTypes.node,
  footer: PropTypes.node,
};

/* ── email ───────────────────────────────────────────────────────────────── */

const EMAIL_KINDS = {
  read: { icon: "solar:letter-opened-linear", role: "info", label: "Read" },
  parse: { icon: "solar:file-text-linear", role: "warning", label: "Parse" },
  check: {
    icon: "solar:shield-check-linear",
    role: "discovery",
    label: "Check",
  },
  compose: {
    icon: "solar:pen-new-square-linear",
    role: "neutral",
    label: "Compose",
  },
  send: { icon: "solar:plain-linear", role: "success", label: "Send" },
};

export function EmailThread({ task, stepIndex, live }) {
  const visible = useMemo(
    () => task.steps.slice(0, stepIndex + 1),
    [task.steps, stepIndex],
  );
  const calls = useMemo(
    () => callsAfterSteps(visible, task.callLog?.calls),
    [visible, task.callLog?.calls],
  );
  const flagAt = flagIndexOf(task, visible.length);
  const toolCount = Object.values(calls).reduce((n, l) => n + l.length, 0);
  const ref = useThreadScroll(
    `${stepIndex}:${task.status}`,
    !live && flagAt >= 0,
  );
  const subject = task.steps[0]?.subject || "Thread";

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
      <ThreadHeader
        lead={
          <Stack direction="row" alignItems="center" spacing={0.75}>
            <Iconify
              icon="solar:letter-linear"
              width={16}
              sx={{ color: "text.tertiary", flexShrink: 0 }}
            />
            <Typography noWrap sx={{ typography: "s2", fontWeight: 600 }}>
              {subject}
            </Typography>
          </Stack>
        }
        count={toCount(visible.length, "step", "steps", toolCount)}
        flagged={flagAt >= 0}
        onNext={() => jumpToFlag(ref)}
        live={live}
        empty={visible.length === 0}
      />
      <Box ref={ref} sx={{ flex: 1, overflow: "auto", px: 2, py: 1.5 }}>
        {visible.map((s, i) => {
          const meta = EMAIL_KINDS[s.kind] || EMAIL_KINDS.read;
          const pending = live && i === visible.length - 1;
          const last = i === visible.length - 1;
          const flagged = i === flagAt;
          const role = flagged ? "danger" : meta.role;
          return (
            <Stack
              key={s.id || i}
              direction="row"
              spacing={1.25}
              data-flag={flagged ? "" : undefined}
            >
              <Stack alignItems="center" sx={{ flexShrink: 0 }}>
                <Box
                  sx={{
                    width: 24,
                    height: 24,
                    borderRadius: "50%",
                    display: "grid",
                    placeItems: "center",
                    bgcolor: `status.${role}.bg`,
                    color: `status.${role}.fg`,
                    border: "1px solid",
                    borderColor: `status.${role}.border`,
                    animation: pending
                      ? `${pulse} 1.2s ease-in-out infinite`
                      : "none",
                  }}
                >
                  <Iconify
                    icon={flagged ? "solar:flag-linear" : meta.icon}
                    width={13}
                  />
                </Box>
                {!last && (
                  <Box
                    sx={{
                      flex: 1,
                      width: "1px",
                      bgcolor: "divider",
                      my: 0.375,
                      minHeight: 10,
                    }}
                  />
                )}
              </Stack>
              <Box sx={{ pb: 1.25, flex: 1, minWidth: 0 }}>
                <Stack direction="row" alignItems="baseline" spacing={0.75}>
                  <Typography
                    sx={{
                      typography: "s3",
                      fontWeight: 600,
                      color: `status.${role}.fg`,
                    }}
                  >
                    {flagged ? "Failed here" : meta.label}
                  </Typography>
                  <Typography
                    noWrap
                    sx={{ typography: "s2", fontWeight: 600, minWidth: 0 }}
                  >
                    {s.subject}
                  </Typography>
                </Stack>
                {s.note && (
                  <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                    {s.note}
                  </Typography>
                )}
                {(calls[i] || []).length > 0 && (
                  <Stack spacing={0.5} alignItems="flex-start" sx={{ mt: 0.5 }}>
                    {calls[i].map((c) => (
                      <ToolLine key={c.id} call={c} />
                    ))}
                  </Stack>
                )}
              </Box>
            </Stack>
          );
        })}
      </Box>
    </Box>
  );
}
EmailThread.propTypes = {
  task: PropTypes.object.isRequired,
  stepIndex: PropTypes.number,
  live: PropTypes.bool,
};
