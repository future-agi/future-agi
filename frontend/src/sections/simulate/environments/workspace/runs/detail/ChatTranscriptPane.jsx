import PropTypes from "prop-types";
import React, { useEffect, useId, useMemo, useRef, useState } from "react";
import {
  Box,
  ButtonBase,
  Collapse,
  InputAdornment,
  Stack,
  Tab,
  TextField,
  Tooltip,
  Typography,
  keyframes,
} from "@mui/material";

import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge/StatusBadge";
import { SegmentedTabs } from "src/components/tabs/tabs";
import {
  ToolCallCard,
  ToolResultCard,
} from "src/components/tool-call/ToolCallCard";
import CallParticipants from "src/components/VoiceDetailDrawerV2/CallParticipants";
import OtherPartyName from "src/components/VoiceDetailDrawerV2/OtherPartyName";
import WorldActorAction from "src/components/VoiceDetailDrawerV2/WorldActorAction";
import { DEFAULT_ROLE_LABELS } from "src/components/VoiceDetailDrawerV2/constants";
import { isOtherRole } from "src/components/VoiceDetailDrawerV2/transcriptUtils";
import usePrefersReducedMotion from "src/sections/simulate/environments/components/usePrefersReducedMotion";
import { seriesColor } from "src/theme/data-colors";
import { OutcomeReason } from "./chatDrawerCells";
import {
  CHAT_TRANSCRIPT_VARIANT,
  LIVE_TOOL_CALL_STATUS,
  LIVE_TURN_ROLE,
  THREAD_VIEW_COPY,
  TOOL_CALL_STATUS_DOT_COLOR,
} from "./live/stages/threadView.constants";
import { formatChannelLabel } from "./live/participants/participants.utils";
import {
  formatToolArgsSummary,
  parsePreviewValue,
} from "./live/stages/threadView.utils";

// `task`: a scenario's start message no person or actor sent.
const ROLE_LABEL = {
  agent: "Assistant",
  customer: "Customer",
  caller: "Caller",
  worker: "Worker",
  system: "System",
  task: "Task",
  tool: "Tool call",
};
const TOOL_SERIES = 1;

const pulseDot = keyframes`
  0%, 100% { opacity: 1; }
  50% { opacity: 0.35; }
`;

const typingBounce = keyframes`
  0%, 100% { transform: scaleY(0.4); opacity: 0.45; }
  50% { transform: scaleY(1); opacity: 1; }
`;

// Voice turns carry a real `at` (seconds into the recording); chat turns don't,
// so a made-up mm:ss there would misrepresent the transcript. Fall back to the
// turn ordinal instead of inventing a timestamp.
function turnStamp(turn, index) {
  if (turn.at == null) return `#${index + 1}`;
  const minutes = Math.floor(turn.at / 60);
  const seconds = Math.floor(turn.at % 60);
  return `${minutes}:${String(seconds).padStart(2, "0")}`;
}

function resolveSpeakerLabel(turn, roleLabels, isMultiAgent) {
  const labelFor = (role) => roleLabels?.[role] || ROLE_LABEL[role] || role;
  if (turn.role === LIVE_TURN_ROLE.AGENT) {
    return isMultiAgent && turn.speakerName?.trim()
      ? turn.speakerName.trim()
      : labelFor(LIVE_TURN_ROLE.AGENT);
  }
  if (turn.role === LIVE_TURN_ROLE.WORKER) {
    return turn.speakerName?.trim()
      ? `${turn.speakerName.trim()} · ${labelFor(LIVE_TURN_ROLE.WORKER)}`
      : labelFor(LIVE_TURN_ROLE.WORKER);
  }
  if (turn.role === LIVE_TURN_ROLE.SYSTEM) {
    return turn.speakerName?.trim() || labelFor(LIVE_TURN_ROLE.SYSTEM);
  }
  return labelFor(turn.role);
}

// A single tool call rendered inline under the turn that made it. Chat messages
// carry `tool_calls`; a voice/transcript row folds tool rows into the same
// field. Absence is the common case, so this renders nothing unless present.
function CompactToolCall({ call }) {
  const fn = call?.function || call?.name || call;
  const name = typeof fn === "object" ? fn?.name : fn;
  const args = typeof fn === "object" ? fn?.arguments : call?.arguments;
  return (
    <Stack
      direction="row"
      spacing={1}
      alignItems="flex-start"
      sx={{
        mt: 0.5,
        px: 1,
        py: 0.5,
        borderRadius: 0.75,
        bgcolor: "background.neutral",
      }}
    >
      <Iconify
        icon="solar:code-linear"
        width={13}
        sx={{ color: "text.subtitle", mt: 0.25, flexShrink: 0 }}
      />
      <Typography
        sx={{
          typography: "code_sm",
          color: "text.secondary",
          wordBreak: "break-word",
        }}
      >
        {name || "tool"}
        {args
          ? `(${typeof args === "string" ? args : JSON.stringify(args)})`
          : "()"}
      </Typography>
    </Stack>
  );
}
CompactToolCall.propTypes = { call: PropTypes.any };

function ExpandableToolCall({ call, prefersReducedMotion }) {
  const [expanded, setExpanded] = useState(false);
  const detailsId = useId();

  const toolName =
    call?.name || call?.function?.name || THREAD_VIEW_COPY.toolResultLabel;
  const status = call?.status || LIVE_TOOL_CALL_STATUS.OK;
  const isError = status === LIVE_TOOL_CALL_STATUS.ERROR;
  const isPending = status === LIVE_TOOL_CALL_STATUS.PENDING;
  const dotColor =
    TOOL_CALL_STATUS_DOT_COLOR[status] ||
    TOOL_CALL_STATUS_DOT_COLOR[LIVE_TOOL_CALL_STATUS.OK];
  const statusLabel = THREAD_VIEW_COPY.toolStatusLabel[status] || status;

  const rawArgs =
    call?.args_preview ?? call?.arguments ?? call?.function?.arguments ?? "";
  const rawResult = call?.result_preview ?? "";
  const argsText =
    typeof rawArgs === "string" ? rawArgs : JSON.stringify(rawArgs);

  const argsSummary = useMemo(
    () => formatToolArgsSummary(argsText),
    [argsText],
  );
  const parsedArgs = useMemo(() => parsePreviewValue(rawArgs), [rawArgs]);
  const parsedResult = useMemo(() => parsePreviewValue(rawResult), [rawResult]);

  const hasLatency =
    typeof call?.latency_ms === "number" && Number.isFinite(call.latency_ms);
  const hasResult =
    typeof rawResult === "string"
      ? rawResult.trim().length > 0
      : Boolean(rawResult);

  return (
    <Box
      data-testid={call?.id ? `thread-tool-call-${call.id}` : undefined}
      data-tool-status={status}
      sx={{ maxWidth: "78%", minWidth: 0 }}
    >
      <ButtonBase
        onClick={() => setExpanded((previous) => !previous)}
        aria-expanded={expanded}
        aria-controls={detailsId}
        aria-label={THREAD_VIEW_COPY.toolCallAriaLabel(toolName, statusLabel)}
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 0.75,
          maxWidth: "100%",
          px: 1,
          py: 0.375,
          borderRadius: 1,
          border: "1px solid",
          borderColor: isError ? "status.danger.border" : "divider",
          bgcolor: isError ? "status.danger.bg" : "background.paper",
          typography: "s3",
          color: "text.secondary",
          textAlign: "left",
          "&:hover": {
            bgcolor: isError ? "status.danger.bg" : "action.hover",
          },
          "&:focus-visible": {
            outline: (theme) => `2px solid ${theme.palette.border.focus}`,
            outlineOffset: -2,
          },
        }}
      >
        <Tooltip arrow title={statusLabel}>
          <Box
            component="span"
            aria-hidden="true"
            sx={{
              width: (theme) => theme.spacing(0.75),
              height: (theme) => theme.spacing(0.75),
              borderRadius: "50%",
              bgcolor: dotColor,
              flexShrink: 0,
              animation:
                isPending && !prefersReducedMotion
                  ? `${pulseDot} 1.4s ease-in-out infinite`
                  : "none",
            }}
          />
        </Tooltip>
        <Box
          component="span"
          sx={{
            typography: "code_sm",
            fontWeight: 600,
            color: "text.primary",
            flexShrink: 0,
          }}
        >
          {toolName}
        </Box>
        {argsSummary && (
          <Box
            component="span"
            sx={{
              typography: "code_sm",
              color: "text.tertiary",
              overflow: "hidden",
              textOverflow: "ellipsis",
              whiteSpace: "nowrap",
              minWidth: 0,
            }}
          >
            {argsSummary}
          </Box>
        )}
        {hasLatency && (
          <Box
            component="span"
            sx={{
              color: "text.tertiary",
              fontVariantNumeric: "tabular-nums",
              flexShrink: 0,
            }}
          >
            {THREAD_VIEW_COPY.latencyMs(call.latency_ms)}
          </Box>
        )}
        {(isPending || isError) && (
          <Box
            component="span"
            sx={{
              fontWeight: 600,
              color: isError ? "status.danger.fg" : "status.info.fg",
              flexShrink: 0,
            }}
          >
            {statusLabel}
          </Box>
        )}
        <Iconify
          icon={
            expanded
              ? "solar:alt-arrow-down-linear"
              : "solar:alt-arrow-right-linear"
          }
          width={12}
          sx={{ color: "text.tertiary", flexShrink: 0 }}
        />
      </ButtonBase>

      <Collapse in={expanded} timeout={prefersReducedMotion ? 0 : "auto"}>
        <Box
          id={detailsId}
          sx={{ mt: 0.5, minWidth: (theme) => theme.spacing(32) }}
        >
          <ToolCallCard
            toolCall={{
              name: toolName,
              arguments: parsedArgs || THREAD_VIEW_COPY.toolNoArgsPlaceholder,
            }}
            label={THREAD_VIEW_COPY.toolArgsLabel}
            monoLabel={false}
            defaultOpen
          />
          {hasResult ? (
            <ToolResultCard
              content={parsedResult}
              label={THREAD_VIEW_COPY.toolResultLabel}
              defaultOpen
            />
          ) : (
            <Typography
              sx={{
                mt: 0.5,
                px: 1,
                py: 0.5,
                typography: "s3",
                color: isError ? "status.danger.fg" : "text.tertiary",
                bgcolor: "background.paper",
                border: "1px solid",
                borderColor: "divider",
                borderRadius: 0.75,
              }}
            >
              {isPending
                ? THREAD_VIEW_COPY.toolPendingResultPlaceholder
                : THREAD_VIEW_COPY.toolEmptyResultPlaceholder}
            </Typography>
          )}
        </Box>
      </Collapse>
    </Box>
  );
}
ExpandableToolCall.propTypes = {
  call: PropTypes.object.isRequired,
  prefersReducedMotion: PropTypes.bool,
};

function HandoffDivider({ handoff }) {
  if (!handoff?.from || !handoff?.to) return null;
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1}
      data-testid="turn-handoff-divider"
      sx={{ py: 0.5, width: "100%" }}
    >
      <Box sx={{ flex: 1, borderTop: "1px dashed", borderColor: "divider" }} />
      <Stack
        direction="row"
        alignItems="center"
        spacing={0.5}
        sx={{ color: "text.tertiary", flexShrink: 0 }}
      >
        <Iconify icon="solar:transfer-horizontal-linear" width={13} />
        <Typography sx={{ typography: "s3", color: "inherit" }}>
          {THREAD_VIEW_COPY.handoffLabel(
            handoff.from,
            handoff.to,
            handoff.reason,
          )}
        </Typography>
      </Stack>
      <Box sx={{ flex: 1, borderTop: "1px dashed", borderColor: "divider" }} />
    </Stack>
  );
}
HandoffDivider.propTypes = {
  handoff: PropTypes.shape({
    from: PropTypes.string,
    to: PropTypes.string,
    reason: PropTypes.string,
  }),
};

function FailedHereMarker() {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={0.375}
      data-testid="turn-failed-here"
      sx={{ color: "status.danger.fg" }}
    >
      <Iconify icon="solar:flag-linear" width={12} />
      <Typography sx={{ typography: "s3", fontWeight: 600, color: "inherit" }}>
        {THREAD_VIEW_COPY.failedHereLabel}
      </Typography>
    </Stack>
  );
}

function TruncatedNotice() {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={0.5}
      data-testid="turn-truncated-indicator"
      sx={{
        mt: 0.75,
        pt: 0.5,
        borderTop: "1px dashed",
        borderColor: "divider",
        color: "status.warning.fg",
      }}
    >
      <Iconify
        icon="solar:info-circle-linear"
        width={12}
        sx={{ flexShrink: 0 }}
      />
      <Typography sx={{ typography: "s3", color: "inherit" }}>
        {THREAD_VIEW_COPY.truncatedNotice}
      </Typography>
    </Stack>
  );
}

function StreamingIndicator({ prefersReducedMotion }) {
  return (
    <Stack direction="row" sx={{ justifyContent: "flex-end" }}>
      <Stack
        direction="row"
        spacing={0.5}
        alignItems="center"
        data-testid="thread-streaming-indicator"
        sx={{
          px: 1.5,
          py: 1,
          borderRadius: 1,
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
        }}
      >
        {[0, 1, 2].map((dotIndex) => (
          <Box
            key={dotIndex}
            sx={{
              width: (theme) => theme.spacing(0.625),
              height: (theme) => theme.spacing(0.625),
              borderRadius: "50%",
              bgcolor: "status.discovery.solid",
              animation: prefersReducedMotion
                ? "none"
                : `${typingBounce} 1s ease-in-out infinite`,
              animationDelay: `${dotIndex * 0.16}s`,
            }}
          />
        ))}
      </Stack>
    </Stack>
  );
}
StreamingIndicator.propTypes = { prefersReducedMotion: PropTypes.bool };

function ThreadTurnRow({
  turn,
  rowRef,
  flagged,
  focusedFlag,
  isMultiAgent,
  roleLabels,
  prefersReducedMotion,
}) {
  const isAgent = turn.role === LIVE_TURN_ROLE.AGENT;
  const isWorker = turn.role === LIVE_TURN_ROLE.WORKER;
  const isSystem = turn.role === LIVE_TURN_ROLE.SYSTEM;
  const alignRight = isAgent || isWorker;
  const toolCalls = Array.isArray(turn.toolCalls) ? turn.toolCalls : [];
  const hasText = typeof turn.text === "string" && turn.text.trim().length > 0;

  const speakerLabel = resolveSpeakerLabel(turn, roleLabels, isMultiAgent);
  const speakerColor = isAgent
    ? "status.discovery.fg"
    : isWorker
      ? "status.info.fg"
      : "text.tertiary";

  const borderColor = flagged
    ? "status.danger.border"
    : isAgent
      ? "status.discovery.border"
      : isWorker
        ? "status.info.border"
        : "divider";

  const backgroundColor = flagged
    ? "status.danger.bg"
    : isAgent
      ? "status.discovery.bg"
      : isWorker
        ? "status.info.bg"
        : "background.paper";

  const speakerKey = (turn.speakerName || "").trim().toLowerCase();
  const handoffFromKey = (turn.handoff?.from || "").trim().toLowerCase();
  const isOutgoingHandoff = Boolean(
    turn.handoff && speakerKey && handoffFromKey === speakerKey,
  );

  return (
    <Stack
      ref={rowRef}
      data-focused={String(focusedFlag)}
      data-flag={flagged ? "true" : undefined}
      data-flag-focused={!hasText && focusedFlag ? "true" : undefined}
      spacing={0.5}
      alignItems={alignRight ? "flex-end" : "flex-start"}
      sx={{
        ...(!hasText &&
          focusedFlag && {
            p: 0.5,
            borderRadius: 1,
            outline: "2px solid",
            outlineColor: "status.danger.solid",
          }),
      }}
    >
      {turn.handoff && !isOutgoingHandoff && (
        <HandoffDivider handoff={turn.handoff} />
      )}
      {!hasText && flagged && <FailedHereMarker />}
      {toolCalls.map((toolCall, toolCallIndex) => (
        <ExpandableToolCall
          key={`${toolCall.id || toolCall.name || "tool"}-${toolCallIndex}`}
          call={toolCall}
          prefersReducedMotion={prefersReducedMotion}
        />
      ))}
      {hasText && (
        <Stack
          direction="row"
          sx={{
            width: "100%",
            justifyContent: alignRight ? "flex-end" : "flex-start",
          }}
        >
          <Box
            data-testid={
              turn.turnNumber != null
                ? `thread-turn-${turn.turnNumber}`
                : undefined
            }
            data-turn-role={turn.originalRole || turn.role}
            data-flag-focused={focusedFlag ? "true" : undefined}
            sx={{
              maxWidth: isSystem ? "88%" : "78%",
              px: 1.5,
              py: 1,
              borderRadius: 1,
              border: isSystem ? "1px dashed" : "1px solid",
              borderColor,
              bgcolor: backgroundColor,
              ...(focusedFlag && {
                outline: "2px solid",
                outlineColor: "status.danger.solid",
                outlineOffset: (theme) => theme.spacing(0.25),
              }),
            }}
          >
            <Stack
              direction="row"
              alignItems="center"
              spacing={0.75}
              flexWrap="wrap"
              useFlexGap
            >
              {isWorker ? (
                <StatusBadge
                  role="info"
                  size="sm"
                  dot={false}
                  icon={
                    <Iconify
                      icon="solar:users-group-rounded-linear"
                      width={12}
                    />
                  }
                  label={speakerLabel}
                  data-testid="turn-worker-badge"
                />
              ) : (
                <>
                  <Typography
                    sx={{
                      typography: "s3",
                      fontWeight: 600,
                      color: speakerColor,
                    }}
                  >
                    {speakerLabel}
                  </Typography>
                  {isMultiAgent && isAgent && (
                    <StatusBadge
                      role="discovery"
                      size="sm"
                      dot={false}
                      label={THREAD_VIEW_COPY.coordinatorBadge}
                      data-testid="turn-coordinator-badge"
                    />
                  )}
                </>
              )}
              {turn.channel && (
                <StatusBadge
                  role="neutral"
                  variant="badge"
                  size="sm"
                  dot={false}
                  label={formatChannelLabel(turn.channel)}
                  data-testid="turn-channel-badge"
                />
              )}
              {turn.interrupted && (
                <Typography
                  sx={{
                    typography: "s3",
                    fontWeight: 500,
                    color: "status.warning.fg",
                  }}
                >
                  {THREAD_VIEW_COPY.interruptedLabel}
                </Typography>
              )}
              {flagged && <FailedHereMarker />}
            </Stack>
            <Typography
              sx={{
                typography: "s1",
                mt: 0.25,
                color: isSystem ? "text.secondary" : "text.primary",
                fontStyle: isSystem ? "italic" : "normal",
                whiteSpace: "pre-wrap",
                wordBreak: "break-word",
              }}
            >
              {turn.text}
            </Typography>
            {turn.truncated && <TruncatedNotice />}
          </Box>
        </Stack>
      )}
      {turn.handoff && isOutgoingHandoff && (
        <HandoffDivider handoff={turn.handoff} />
      )}
    </Stack>
  );
}
ThreadTurnRow.propTypes = {
  turn: PropTypes.object.isRequired,
  rowRef: PropTypes.func.isRequired,
  flagged: PropTypes.bool,
  focusedFlag: PropTypes.bool,
  isMultiAgent: PropTypes.bool,
  roleLabels: PropTypes.object,
  prefersReducedMotion: PropTypes.bool,
};

// The left pane: the conversation, in order, filterable by speaker and text.
// Tool calls hang under the turn that issued them so a "said, not done" gap is
// visible in the transcript itself rather than buried in a side tab.
export default function ChatTranscriptPane({
  turns,
  customerName,
  participants = [],
  hasCustomer = true,
  focusTurn = null,
  focusRow = null,
  notice = null,
  variant = CHAT_TRANSCRIPT_VARIANT.LIST,
  showFilterBar = true,
  expandableToolCalls = false,
  flaggedIndices = null,
  roleLabels = null,
  isMultiAgent = false,
  streaming = false,
  footer = null,
  emptyTitle = null,
  emptyBody = null,
  errorTurns = null,
  onOpenLogLine = null,
}) {
  const prefersReducedMotion = usePrefersReducedMotion();
  const [roleFilter, setRoleFilter] = useState("all");
  const [query, setQuery] = useState("");
  const rowRefs = useRef({});

  // Turn n starts at the caller's nth message; turn 0, before the caller spoke, is the top.
  const turnFocusIndex = !focusTurn
    ? -1
    : focusTurn.turn < 1
      ? turns.length
        ? 0
        : -1
      : turns.reduce(
          (found, turn, turnIndex) =>
            found.index >= 0 || turn.role !== "customer"
              ? found
              : found.seen + 1 === focusTurn.turn
                ? { seen: found.seen + 1, index: turnIndex }
                : { seen: found.seen + 1, index: -1 },
          { seen: 0, index: -1 },
        ).index;

  const hasRowFocus =
    focusRow && typeof focusRow.index === "number" && focusRow.index >= 0;
  const focusIndex = hasRowFocus ? focusRow.index : turnFocusIndex;
  const shouldHighlightFocus = hasRowFocus
    ? Boolean(focusRow.highlight)
    : focusIndex >= 0;
  const scrollBehavior = prefersReducedMotion ? "auto" : "smooth";

  useEffect(() => {
    if (focusIndex < 0) return;
    if (showFilterBar) {
      setRoleFilter("all");
      setQuery("");
    }
    rowRefs.current[focusIndex]?.scrollIntoView?.({
      block: "center",
      behavior: scrollBehavior,
    });
  }, [focusIndex, focusTurn, focusRow, showFilterBar, scrollBehavior]);

  // The pane stays mounted across calls; the next call may have no others.
  const activeFilter =
    roleFilter === "others" && !participants.length ? "all" : roleFilter;

  let agentTurnCount = 0;
  const shown = turns
    .map((turn, index) => {
      const isAgent = turn.role === "agent" || turn.role === "assistant";
      const agentTurnIdx = isAgent ? agentTurnCount++ : -1;
      return { ...turn, index, agentTurnIdx };
    })
    .filter((turn) => {
      if (!showFilterBar) return true;
      if (
        activeFilter === "others"
          ? !isOtherRole(turn.role)
          : activeFilter !== "all" && turn.role !== activeFilter
      )
        return false;
      if (query && !turn.text?.toLowerCase().includes(query.toLowerCase()))
        return false;
      return true;
    });

  const isThreadVariant = variant === CHAT_TRANSCRIPT_VARIANT.THREAD;

  return (
    <>
      {notice && (
        <Box sx={{ pt: 1.5 }}>
          <OutcomeReason reason={notice} />
        </Box>
      )}
      {participants.length > 0 && (
        <Box sx={{ px: 2, pt: 1.25 }}>
          <CallParticipants
            participants={participants}
            customerName={customerName}
            withCustomer={hasCustomer}
          />
        </Box>
      )}
      {showFilterBar && (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{ px: 2, py: 1.25 }}
        >
          <TextField
            size="small"
            fullWidth
            placeholder="Search transcript"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            InputProps={{
              startAdornment: (
                <InputAdornment position="start">
                  <Iconify
                    icon="solar:magnifer-linear"
                    width={14}
                    sx={{ color: "text.subtitle" }}
                  />
                </InputAdornment>
              ),
            }}
          />
          <SegmentedTabs
            value={activeFilter}
            onChange={(_, nextFilter) => setRoleFilter(nextFilter)}
            sx={{ flexShrink: 0 }}
          >
            <Tab value="all" label="All" />
            <Tab value="agent" label="Assistant" />
            {(hasCustomer || !turns.some((turn) => turn.role === "task")) && (
              <Tab value="customer" label="Customer" />
            )}
            {participants.length > 0 && (
              <Tab value="others" label={DEFAULT_ROLE_LABELS.others} />
            )}
          </SegmentedTabs>
        </Stack>
      )}

      {shown.length === 0 ? (
        isThreadVariant ? (
          <Stack
            alignItems="center"
            justifyContent="center"
            spacing={0.5}
            data-testid="thread-empty-state"
            sx={{ py: 6, px: 2, textAlign: "center" }}
          >
            <Typography
              sx={{
                typography: "s1",
                fontWeight: 600,
                color: "text.secondary",
              }}
            >
              {emptyTitle || THREAD_VIEW_COPY.emptySettledTitle}
            </Typography>
            {emptyBody && (
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                {emptyBody}
              </Typography>
            )}
            {footer && <Box sx={{ width: "100%", pt: 2 }}>{footer}</Box>}
          </Stack>
        ) : (
          <Stack sx={{ px: 2, pb: 2 }}>
            <Typography
              sx={{
                px: 1.75,
                py: 2,
                typography: "s2",
                color: "text.subtitle",
              }}
            >
              {turns.length === 0
                ? emptyTitle || "No messages captured for this conversation."
                : "No turns match that filter."}
            </Typography>
          </Stack>
        )
      ) : isThreadVariant ? (
        <Stack spacing={1} sx={{ px: 2, py: 1.5 }}>
          {shown.map((turn) => {
            const flagged = Boolean(flaggedIndices?.has(turn.index));
            const focusedFlag =
              shouldHighlightFocus && turn.index === focusIndex;
            return (
              <ThreadTurnRow
                key={`${turn.scenarioKey || "turn"}-${turn.turnNumber ?? turn.index}-${turn.index}`}
                turn={turn}
                rowRef={(element) => {
                  rowRefs.current[turn.index] = element;
                }}
                flagged={flagged}
                focusedFlag={focusedFlag}
                isMultiAgent={isMultiAgent}
                roleLabels={roleLabels}
                prefersReducedMotion={prefersReducedMotion}
              />
            );
          })}
          {streaming && (
            <StreamingIndicator prefersReducedMotion={prefersReducedMotion} />
          )}
          {footer}
        </Stack>
      ) : (
        <Stack sx={{ px: 2, pb: 2 }}>
          {shown.map((turn, shownIndex) => {
            const flagged = Boolean(flaggedIndices?.has(turn.index));
            const isFocused = shouldHighlightFocus && turn.index === focusIndex;
            return (
              <Box
                key={turn.index}
                ref={(element) => {
                  rowRefs.current[turn.index] = element;
                }}
                data-focused={String(isFocused)}
                data-flag={flagged ? "true" : undefined}
                sx={{
                  ...(isFocused && {
                    outline: "2px solid",
                    outlineColor: flagged
                      ? "status.danger.solid"
                      : "primary.main",
                    outlineOffset: -2,
                  }),
                  borderLeft: "2px solid",
                  // Each speaker keeps its own mark, so a tool call never reads as the customer.
                  borderColor: (theme) =>
                    flagged
                      ? theme.palette.status.danger.solid
                      : turn.role === "agent"
                        ? theme.palette.text.secondary
                        : turn.role === "tool"
                          ? seriesColor(theme, TOOL_SERIES)
                          : theme.palette.text.disabled,
                  bgcolor: flagged
                    ? "status.danger.bg"
                    : turn.role === "agent"
                      ? "action.hover"
                      : turn.role === "tool"
                        ? "transparent"
                        : "background.neutral",
                  px: 1.75,
                  py: 1.25,
                }}
              >
                {turn.handoff && <HandoffDivider handoff={turn.handoff} />}
                <Typography
                  sx={{
                    typography: "s3",
                    color: "text.subtitle",
                    fontVariantNumeric: "tabular-nums",
                    display: "flex",
                    alignItems: "center",
                    gap: 0.5,
                    whiteSpace: "nowrap",
                  }}
                >
                  {turnStamp(turn, shownIndex)} ·{" "}
                  {/* A row of tool calls is named by the server, by what its calls recorded. */}
                  {turn.role === "tool" && turn.toolLabel ? (
                    turn.toolLabel
                  ) : isOtherRole(turn.role) ? (
                    <OtherPartyName party={turn} color="text.subtitle" />
                  ) : (
                    resolveSpeakerLabel(turn, roleLabels, isMultiAgent)
                  )}
                  {flagged && <FailedHereMarker />}
                </Typography>
                {turn.role === "world_actor" && turn.text ? (
                  <Box sx={{ mt: 0.25 }}>
                    <WorldActorAction text={turn.text} query={query} />
                  </Box>
                ) : (
                  turn.text && (
                    <Typography sx={{ typography: "s1", mt: 0.25 }}>
                      {turn.text}
                    </Typography>
                  )
                )}
                {turn.truncated && <TruncatedNotice />}
                {Array.isArray(turn.toolCalls) &&
                  turn.toolCalls.map((call, callIndex) =>
                    expandableToolCalls || call?.status ? (
                      <Box key={call?.id || callIndex} sx={{ mt: 0.5 }}>
                        <ExpandableToolCall
                          call={call}
                          prefersReducedMotion={prefersReducedMotion}
                        />
                      </Box>
                    ) : (
                      <CompactToolCall key={callIndex} call={call} />
                    ),
                  )}
                {turn.agentTurnIdx >= 0 &&
                  errorTurns?.[turn.agentTurnIdx] &&
                  onOpenLogLine && (
                    <ButtonBase
                      onClick={() => onOpenLogLine(errorTurns[turn.agentTurnIdx])}
                      sx={{
                        mt: 0.5,
                        gap: 0.5,
                        color: "status.danger.fg",
                        typography: "s3",
                        "&:hover": { textDecoration: "underline" },
                      }}
                    >
                      <Iconify icon="solar:danger-triangle-linear" width={12} />
                      Error in log
                    </ButtonBase>
                  )}
              </Box>
            );
          })}
          {streaming && (
            <Box sx={{ pt: 1 }}>
              <StreamingIndicator prefersReducedMotion={prefersReducedMotion} />
            </Box>
          )}
          {footer}
        </Stack>
      )}
    </>
  );
}
ChatTranscriptPane.propTypes = {
  // The server's reason the conversation itself was not kept, said above what the pane can still show.
  notice: PropTypes.string,
  customerName: PropTypes.string,
  // A turn to bring into view and mark: `{ turn }`, a new object each time it is asked for.
  focusTurn: PropTypes.shape({ turn: PropTypes.number }),
  // A direct row index to bring into view (e.g. Next flag in live ThreadView).
  focusRow: PropTypes.shape({
    index: PropTypes.number.isRequired,
    highlight: PropTypes.bool,
    nonce: PropTypes.number,
  }),
  // Map of 0-based agent turn index -> log line id for "Error in log" jump links.
  errorTurns: PropTypes.object,
  onOpenLogLine: PropTypes.func,
  // Who took part, as the server says: one with no channel only acted in the world.
  participants: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string,
      name: PropTypes.string,
      role: PropTypes.string,
      channel: PropTypes.string,
    }),
  ),
  // False for a run started by someone's message.
  hasCustomer: PropTypes.bool,
  variant: PropTypes.oneOf(Object.values(CHAT_TRANSCRIPT_VARIANT)),
  showFilterBar: PropTypes.bool,
  expandableToolCalls: PropTypes.bool,
  flaggedIndices: PropTypes.instanceOf(Set),
  roleLabels: PropTypes.object,
  isMultiAgent: PropTypes.bool,
  streaming: PropTypes.bool,
  footer: PropTypes.node,
  emptyTitle: PropTypes.string,
  emptyBody: PropTypes.string,
  turns: PropTypes.arrayOf(
    PropTypes.shape({
      role: PropTypes.string,
      originalRole: PropTypes.string,
      turnNumber: PropTypes.number,
      scenarioKey: PropTypes.string,
      speakerName: PropTypes.string,
      actorId: PropTypes.string,
      actorRole: PropTypes.string,
      channel: PropTypes.string,
      text: PropTypes.string,
      truncated: PropTypes.bool,
      interrupted: PropTypes.bool,
      handoff: PropTypes.shape({
        from: PropTypes.string,
        to: PropTypes.string,
        reason: PropTypes.string,
      }),
      toolCalls: PropTypes.any,
      toolLabel: PropTypes.string,
    }),
  ).isRequired,
};
