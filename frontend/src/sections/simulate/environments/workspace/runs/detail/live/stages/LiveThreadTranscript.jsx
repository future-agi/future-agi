import PropTypes from "prop-types";
import React, { useEffect, useId, useMemo, useRef, useState } from "react";
import {
  Box,
  ButtonBase,
  Collapse,
  Stack,
  Tooltip,
  Typography,
  keyframes,
} from "@mui/material";

import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge/StatusBadge";
import {
  ToolCallCard,
  ToolResultCard,
} from "src/components/tool-call/ToolCallCard";
import usePrefersReducedMotion from "src/sections/simulate/environments/components/usePrefersReducedMotion";
import {
  LIVE_TOOL_CALL_STATUS,
  LIVE_TURN_ROLE,
  THREAD_VIEW_COPY,
  TOOL_CALL_STATUS_DOT_COLOR,
} from "./threadView.constants";
import { formatChannelLabel } from "../participants/participants.utils";
import { formatToolArgsSummary, parsePreviewValue } from "./threadView.utils";

const ROLE_LABEL = {
  agent: "Assistant",
  customer: "Customer",
  caller: "Caller",
  worker: "Worker",
  system: "System",
  task: "Task",
  tool: "Tool call",
};

const pulseDot = keyframes`
  0%, 100% { opacity: 1; }
  50% { opacity: 0.35; }
`;

const typingBounce = keyframes`
  0%, 100% { transform: scaleY(0.4); opacity: 0.45; }
  50% { transform: scaleY(1); opacity: 1; }
`;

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

export default function LiveThreadTranscript({
  turns,
  focusRow = null,
  flaggedIndices = null,
  roleLabels = null,
  isMultiAgent = false,
  streaming = false,
  footer = null,
  emptyTitle = null,
  emptyBody = null,
}) {
  const prefersReducedMotion = usePrefersReducedMotion();
  const rowRefs = useRef({});

  const hasRowFocus =
    focusRow && typeof focusRow.index === "number" && focusRow.index >= 0;
  const focusIndex = hasRowFocus ? focusRow.index : -1;
  const shouldHighlightFocus = hasRowFocus && Boolean(focusRow.highlight);
  const scrollBehavior = prefersReducedMotion ? "auto" : "smooth";

  useEffect(() => {
    if (focusIndex < 0) return;
    rowRefs.current[focusIndex]?.scrollIntoView?.({
      block: "center",
      behavior: scrollBehavior,
    });
  }, [focusIndex, focusRow, scrollBehavior]);

  if (turns.length === 0) {
    return (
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
    );
  }

  return (
    <Stack spacing={1} sx={{ px: 2, py: 1.5 }}>
      {turns.map((turn, index) => {
        const flagged = Boolean(flaggedIndices?.has(index));
        const focusedFlag = shouldHighlightFocus && index === focusIndex;
        return (
          <ThreadTurnRow
            key={`${turn.scenarioKey || "turn"}-${turn.turnNumber ?? index}-${index}`}
            turn={turn}
            rowRef={(element) => {
              rowRefs.current[index] = element;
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
  );
}

LiveThreadTranscript.propTypes = {
  focusRow: PropTypes.shape({
    index: PropTypes.number.isRequired,
    highlight: PropTypes.bool,
    nonce: PropTypes.number,
  }),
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
