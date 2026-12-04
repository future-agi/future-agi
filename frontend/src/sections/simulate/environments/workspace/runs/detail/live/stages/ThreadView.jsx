import PropTypes from "prop-types";
import { useEffect, useId, useMemo, useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  ButtonBase,
  Collapse,
  Stack,
  Tooltip,
  Typography,
  keyframes,
} from "@mui/material";

import {
  LIVE_TRIAL_STATE,
  LIVE_TRIAL_VERDICT,
} from "src/api/simulate-environments/liveRun.constants";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge/StatusBadge";
import {
  ToolCallCard,
  ToolResultCard,
} from "src/components/tool-call/ToolCallCard";
import usePrefersReducedMotion from "src/sections/simulate/environments/components/usePrefersReducedMotion";
import { registerStage } from "../stageFor";
import { LIVE_STAGE_TYPE } from "../stageRegistry.constants";
import {
  LIVE_TOOL_CALL_STATUS,
  LIVE_TURN_ROLE,
  THREAD_MONO_FONT,
  THREAD_VIEW_COPY,
  TOOL_CALL_STATUS_DOT_COLOR,
} from "./threadView.constants";
import {
  countToolCalls,
  formatToolArgsSummary,
  getFlaggedTurnIndices,
  getPersonaInitials,
  normalizeOrderedTurns,
  parsePreviewValue,
  resolveEndedFooter,
  resolveThreadLeadLabel,
} from "./threadView.utils";

const pulseDot = keyframes`
  0%, 100% { opacity: 1; }
  50% { opacity: 0.35; }
`;

const typingBounce = keyframes`
  0%, 100% { transform: scaleY(0.4); opacity: 0.45; }
  50% { transform: scaleY(1); opacity: 1; }
`;

function PersonaLead({ label }) {
  const initials = getPersonaInitials(label);
  return (
    <Stack direction="row" alignItems="center" spacing={1} minWidth={0}>
      {initials && (
        <Box
          aria-hidden="true"
          sx={{
            width: 22,
            height: 22,
            borderRadius: "50%",
            display: "grid",
            placeItems: "center",
            flexShrink: 0,
            bgcolor: "status.discovery.bg",
            color: "primary.main",
            typography: "s3",
            fontWeight: 600,
          }}
        >
          {initials}
        </Box>
      )}
      <Typography noWrap sx={{ typography: "s2", fontWeight: 600 }}>
        {label}
      </Typography>
    </Stack>
  );
}

PersonaLead.propTypes = {
  label: PropTypes.string.isRequired,
};

function ThreadHeader({
  leadLabel,
  turnCount,
  toolCount,
  flagCount,
  onNextFlag,
  statusBadgeMeta,
}) {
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
        flexShrink: 0,
      }}
    >
      <Box sx={{ minWidth: 0 }}>
        <PersonaLead label={leadLabel} />
      </Box>
      <Typography
        sx={{
          typography: "s3",
          color: "text.tertiary",
          fontVariantNumeric: "tabular-nums",
          flexShrink: 0,
        }}
      >
        {THREAD_VIEW_COPY.turnCount(turnCount, toolCount)}
      </Typography>
      {flagCount > 0 && (
        <Box
          component="span"
          data-testid="thread-flag-count"
          sx={{
            typography: "s3",
            fontWeight: 600,
            color: "status.danger.fg",
            bgcolor: "status.danger.bg",
            px: 1,
            py: 0.125,
            borderRadius: "9999px",
            flexShrink: 0,
          }}
        >
          {THREAD_VIEW_COPY.flagCount(flagCount)}
        </Box>
      )}
      <Box sx={{ flex: 1 }} />
      {flagCount > 0 && (
        <Button
          size="small"
          color="inherit"
          variant="outlined"
          onClick={onNextFlag}
          sx={{ flexShrink: 0 }}
        >
          {THREAD_VIEW_COPY.nextFlagButton}
        </Button>
      )}
      {statusBadgeMeta && (
        <StatusBadge
          status={statusBadgeMeta.status}
          role={statusBadgeMeta.role}
          label={statusBadgeMeta.label}
          variant="dot"
          data-testid="thread-live-status"
        />
      )}
    </Stack>
  );
}

ThreadHeader.propTypes = {
  leadLabel: PropTypes.string.isRequired,
  turnCount: PropTypes.number.isRequired,
  toolCount: PropTypes.number.isRequired,
  flagCount: PropTypes.number.isRequired,
  onNextFlag: PropTypes.func.isRequired,
  statusBadgeMeta: PropTypes.shape({
    status: PropTypes.string.isRequired,
    role: PropTypes.string.isRequired,
    label: PropTypes.string.isRequired,
  }),
};

function InlineToolCallRow({ toolCall, prefersReducedMotion }) {
  const [expanded, setExpanded] = useState(false);
  const detailsId = useId();

  const status = toolCall.status || LIVE_TOOL_CALL_STATUS.OK;
  const isError = status === LIVE_TOOL_CALL_STATUS.ERROR;
  const isPending = status === LIVE_TOOL_CALL_STATUS.PENDING;
  const dotColor =
    TOOL_CALL_STATUS_DOT_COLOR[status] ||
    TOOL_CALL_STATUS_DOT_COLOR[LIVE_TOOL_CALL_STATUS.OK];
  const statusLabel = THREAD_VIEW_COPY.toolStatusLabel[status] || status;

  const argsSummary = useMemo(
    () => formatToolArgsSummary(toolCall.args_preview),
    [toolCall.args_preview],
  );
  const parsedArgs = useMemo(
    () => parsePreviewValue(toolCall.args_preview),
    [toolCall.args_preview],
  );
  const parsedResult = useMemo(
    () => parsePreviewValue(toolCall.result_preview),
    [toolCall.result_preview],
  );

  const hasLatency =
    typeof toolCall.latency_ms === "number" &&
    Number.isFinite(toolCall.latency_ms);
  const hasResult =
    typeof toolCall.result_preview === "string"
      ? toolCall.result_preview.trim().length > 0
      : Boolean(toolCall.result_preview);

  return (
    <Box
      data-testid={`thread-tool-call-${toolCall.id}`}
      data-tool-status={status}
      sx={{ maxWidth: "78%", minWidth: 0 }}
    >
      <ButtonBase
        onClick={() => setExpanded((previous) => !previous)}
        aria-expanded={expanded}
        aria-controls={detailsId}
        aria-label={THREAD_VIEW_COPY.toolCallAriaLabel(
          toolCall.name,
          statusLabel,
        )}
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 0.75,
          maxWidth: "100%",
          px: 1,
          py: 0.375,
          borderRadius: "6px",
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
              width: 6,
              height: 6,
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
            fontFamily: THREAD_MONO_FONT,
            fontWeight: 600,
            color: "text.primary",
            flexShrink: 0,
          }}
        >
          {toolCall.name}
        </Box>
        {argsSummary && (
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
            {THREAD_VIEW_COPY.latencyMs(toolCall.latency_ms)}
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
        <Box id={detailsId} sx={{ mt: 0.5, minWidth: 260 }}>
          <ToolCallCard
            toolCall={{
              name: toolCall.name,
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
                borderRadius: "4px",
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

InlineToolCallRow.propTypes = {
  toolCall: PropTypes.shape({
    id: PropTypes.string.isRequired,
    name: PropTypes.string.isRequired,
    status: PropTypes.string.isRequired,
    latency_ms: PropTypes.number,
    args_preview: PropTypes.string,
    result_preview: PropTypes.string,
  }).isRequired,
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
          {THREAD_VIEW_COPY.handoffLabel(handoff.from, handoff.to)}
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
  }),
};

function speakerDisplayFor(turn, isMultiAgent) {
  switch (turn.role) {
    case LIVE_TURN_ROLE.AGENT:
      return isMultiAgent && turn.participant?.trim()
        ? turn.participant.trim()
        : THREAD_VIEW_COPY.roleLabel[LIVE_TURN_ROLE.AGENT];
    case LIVE_TURN_ROLE.WORKER:
      return turn.participant?.trim()
        ? `${turn.participant.trim()} · ${THREAD_VIEW_COPY.roleLabel[LIVE_TURN_ROLE.WORKER]}`
        : THREAD_VIEW_COPY.roleLabel[LIVE_TURN_ROLE.WORKER];
    case LIVE_TURN_ROLE.SYSTEM:
      return (
        turn.participant?.trim() ||
        THREAD_VIEW_COPY.roleLabel[LIVE_TURN_ROLE.SYSTEM]
      );
    case LIVE_TURN_ROLE.CALLER:
    default:
      return THREAD_VIEW_COPY.roleLabel[LIVE_TURN_ROLE.CALLER];
  }
}

function TurnBubble({ turn, isMultiAgent, flagged, focusedFlag }) {
  const isAgent = turn.role === LIVE_TURN_ROLE.AGENT;
  const isWorker = turn.role === LIVE_TURN_ROLE.WORKER;
  const isSystem = turn.role === LIVE_TURN_ROLE.SYSTEM;
  const alignRight = isAgent || isWorker;

  const speakerLabel = speakerDisplayFor(turn, isMultiAgent);
  const speakerColor = isAgent
    ? "primary.main"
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

  return (
    <Stack
      direction="row"
      sx={{ justifyContent: alignRight ? "flex-end" : "flex-start" }}
    >
      <Box
        data-testid={`thread-turn-${turn.turn}`}
        data-turn-role={turn.role}
        data-flag-focused={focusedFlag ? "true" : undefined}
        sx={{
          maxWidth: isSystem ? "88%" : "78%",
          px: 1.5,
          py: 1,
          borderRadius: "8px",
          border: isSystem ? "1px dashed" : "1px solid",
          borderColor,
          bgcolor: backgroundColor,
          ...(focusedFlag && {
            outline: "2px solid",
            outlineColor: "status.danger.solid",
            outlineOffset: "1px",
          }),
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={0.75}
          flexWrap="wrap"
        >
          {isWorker && (
            <Iconify
              icon="solar:users-group-rounded-linear"
              width={12}
              sx={{ color: speakerColor, flexShrink: 0 }}
            />
          )}
          <Typography
            sx={{
              typography: "s3",
              fontWeight: 600,
              color: speakerColor,
            }}
          >
            {speakerLabel}
          </Typography>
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
          {flagged && (
            <Stack
              direction="row"
              alignItems="center"
              spacing={0.375}
              data-testid="turn-failed-here"
              sx={{ color: "status.danger.fg" }}
            >
              <Iconify icon="solar:flag-linear" width={12} />
              <Typography
                sx={{ typography: "s3", fontWeight: 600, color: "inherit" }}
              >
                {THREAD_VIEW_COPY.failedHereLabel}
              </Typography>
            </Stack>
          )}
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
        {turn.truncated && (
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
        )}
      </Box>
    </Stack>
  );
}

TurnBubble.propTypes = {
  turn: PropTypes.shape({
    turn: PropTypes.number.isRequired,
    role: PropTypes.string.isRequired,
    participant: PropTypes.string,
    text: PropTypes.string,
    truncated: PropTypes.bool,
    interrupted: PropTypes.bool,
  }).isRequired,
  isMultiAgent: PropTypes.bool,
  flagged: PropTypes.bool,
  focusedFlag: PropTypes.bool,
};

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
          borderRadius: "8px",
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
        }}
      >
        {[0, 1, 2].map((dotIndex) => (
          <Box
            key={dotIndex}
            sx={{
              width: 5,
              height: 5,
              borderRadius: "50%",
              bgcolor: "primary.main",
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

StreamingIndicator.propTypes = {
  prefersReducedMotion: PropTypes.bool,
};

function ConversationFooter({ footer }) {
  if (!footer) return null;

  const toneColor =
    footer.tone === "warning"
      ? "status.warning.fg"
      : footer.tone === "danger"
        ? "status.danger.fg"
        : "text.tertiary";

  const labelContent = (
    <Stack
      direction="row"
      alignItems="center"
      spacing={0.5}
      sx={{ color: toneColor, flexShrink: 0 }}
    >
      <Iconify icon="solar:chat-round-check-linear" width={14} />
      <Typography
        sx={{
          typography: "s3",
          fontWeight: 600,
          color: footer.tone === "warning" ? "text.secondary" : "inherit",
        }}
      >
        {footer.label}
      </Typography>
    </Stack>
  );

  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.25}
      data-testid="thread-ended-footer"
      sx={{ pt: 0.75 }}
    >
      <Box sx={{ flex: 1, borderTop: "1px solid", borderColor: "divider" }} />
      {footer.code ? (
        <Tooltip arrow title={THREAD_VIEW_COPY.endedReasonTooltip(footer.code)}>
          {labelContent}
        </Tooltip>
      ) : (
        labelContent
      )}
      <Box sx={{ flex: 1, borderTop: "1px solid", borderColor: "divider" }} />
    </Stack>
  );
}

ConversationFooter.propTypes = {
  footer: PropTypes.shape({
    label: PropTypes.string.isRequired,
    code: PropTypes.string,
    tone: PropTypes.string,
  }),
};

export function ThreadView({
  run = null,
  trial = null,
  evidence = null,
  isLive = undefined,
  isFallback = false,
  fallbackNote = null,
}) {
  const prefersReducedMotion = usePrefersReducedMotion();
  const scrollContainerRef = useRef(null);
  const turnRowRefs = useRef({});
  const [activeFlagCursor, setActiveFlagCursor] = useState(null);

  const effectiveIsLive =
    typeof isLive === "boolean"
      ? isLive
      : trial?.state === LIVE_TRIAL_STATE.RUNNING && !evidence?.final;

  const orderedTurns = useMemo(
    () => normalizeOrderedTurns(evidence?.turns),
    [evidence?.turns],
  );
  const totalToolCalls = useMemo(
    () => countToolCalls(orderedTurns),
    [orderedTurns],
  );
  const flaggedTurnIndices = useMemo(
    () => getFlaggedTurnIndices(orderedTurns, trial),
    [orderedTurns, trial],
  );
  const flaggedTurnSet = useMemo(
    () => new Set(flaggedTurnIndices),
    [flaggedTurnIndices],
  );

  const leadLabel = useMemo(
    () => resolveThreadLeadLabel(trial, orderedTurns),
    [trial, orderedTurns],
  );
  const endedFooter = useMemo(
    () => resolveEndedFooter(trial, evidence, effectiveIsLive),
    [trial, evidence, effectiveIsLive],
  );

  const statusBadgeMeta = useMemo(() => {
    if (effectiveIsLive) {
      return {
        status: "running",
        role: "success",
        label: THREAD_VIEW_COPY.liveStateLabel,
      };
    }
    if (trial?.state === LIVE_TRIAL_STATE.GRADING) {
      return {
        status: "grading",
        role: "info",
        label: THREAD_VIEW_COPY.gradingStateLabel,
      };
    }
    if (
      orderedTurns.length > 0 ||
      evidence?.final ||
      trial?.state === LIVE_TRIAL_STATE.DONE ||
      trial?.state === LIVE_TRIAL_STATE.INTERRUPTED
    ) {
      return {
        status: "completed",
        role: "neutral",
        label: THREAD_VIEW_COPY.closedStateLabel,
      };
    }
    return null;
  }, [effectiveIsLive, evidence?.final, orderedTurns.length, trial?.state]);

  const trialIdentifier = trial?.call_execution_id || trial?.scenario_key || "";
  useEffect(() => {
    setActiveFlagCursor(null);
  }, [trialIdentifier]);

  const focusedFlagTurnIndex =
    activeFlagCursor !== null && activeFlagCursor < flaggedTurnIndices.length
      ? flaggedTurnIndices[activeFlagCursor]
      : null;

  const scrollBehavior = prefersReducedMotion ? "auto" : "smooth";
  const firstFlaggedTurnIndex =
    flaggedTurnIndices.length > 0 ? flaggedTurnIndices[0] : -1;

  // Keep auto-scroll scoped to trial/turn-count/first-flag transitions so
  // unrelated parent re-renders do not hijack manual inspection.
  useEffect(() => {
    const containerElement = scrollContainerRef.current;
    if (!containerElement) return;

    if (!effectiveIsLive && firstFlaggedTurnIndex >= 0) {
      turnRowRefs.current[firstFlaggedTurnIndex]?.scrollIntoView?.({
        block: "center",
        behavior: scrollBehavior,
      });
      return;
    }

    if (effectiveIsLive && orderedTurns.length > 0) {
      containerElement.scrollTo?.({
        top: containerElement.scrollHeight,
        behavior: scrollBehavior,
      });
    }
  }, [
    effectiveIsLive,
    firstFlaggedTurnIndex,
    orderedTurns.length,
    scrollBehavior,
    trialIdentifier,
  ]);

  const handleNextFlag = () => {
    if (flaggedTurnIndices.length === 0) return;
    const nextCursor =
      activeFlagCursor === null
        ? 0
        : (activeFlagCursor + 1) % flaggedTurnIndices.length;
    const targetTurnIndex = flaggedTurnIndices[nextCursor];
    setActiveFlagCursor(nextCursor);
    turnRowRefs.current[targetTurnIndex]?.scrollIntoView?.({
      block: "center",
      behavior: scrollBehavior,
    });
  };

  const isMultiAgent = Boolean(run?.agent?.multi_agent);
  const showFallbackNote =
    typeof fallbackNote === "string" && fallbackNote.trim().length > 0;

  return (
    <Box
      data-testid="live-stage-chat"
      data-fallback={isFallback ? "true" : undefined}
      sx={{
        flex: 1,
        minHeight: 0,
        display: "flex",
        flexDirection: "column",
        bgcolor: "background.neutral",
      }}
    >
      <ThreadHeader
        leadLabel={leadLabel}
        turnCount={orderedTurns.length}
        toolCount={totalToolCalls}
        flagCount={flaggedTurnIndices.length}
        onNextFlag={handleNextFlag}
        statusBadgeMeta={statusBadgeMeta}
      />

      {showFallbackNote && (
        <Alert
          severity="info"
          data-testid="thread-fallback-note"
          icon={<Iconify icon="solar:info-circle-linear" width={16} />}
          sx={{ mx: 2, mt: 1.25, flexShrink: 0 }}
        >
          {fallbackNote}
        </Alert>
      )}

      <Box
        ref={scrollContainerRef}
        sx={{ flex: 1, minHeight: 0, overflow: "auto", px: 2, py: 1.5 }}
      >
        {orderedTurns.length === 0 ? (
          <Stack
            alignItems="center"
            justifyContent="center"
            spacing={0.5}
            data-testid="thread-empty-state"
            sx={{ py: 6, textAlign: "center" }}
          >
            <Typography
              sx={{
                typography: "s1",
                fontWeight: 600,
                color: "text.secondary",
              }}
            >
              {effectiveIsLive
                ? THREAD_VIEW_COPY.emptyLiveTitle
                : THREAD_VIEW_COPY.emptySettledTitle}
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              {effectiveIsLive
                ? THREAD_VIEW_COPY.emptyLiveBody
                : THREAD_VIEW_COPY.emptySettledBody}
            </Typography>
            {endedFooter && (
              <Box sx={{ width: "100%", pt: 2 }}>
                <ConversationFooter footer={endedFooter} />
              </Box>
            )}
          </Stack>
        ) : (
          <Stack spacing={1}>
            {orderedTurns.map((turn, turnIndex) => {
              const flagged = flaggedTurnSet.has(turnIndex);
              const focusedFlag = focusedFlagTurnIndex === turnIndex;
              const toolCalls = Array.isArray(turn.tool_calls)
                ? turn.tool_calls
                : [];
              const hasText =
                typeof turn.text === "string" && turn.text.trim().length > 0;
              const alignToolsRight =
                turn.role === LIVE_TURN_ROLE.AGENT ||
                turn.role === LIVE_TURN_ROLE.WORKER;

              return (
                <Stack
                  key={`${turn.scenario_key || "turn"}-${turn.turn}-${turnIndex}`}
                  ref={(element) => {
                    turnRowRefs.current[turnIndex] = element;
                  }}
                  data-flag={flagged ? "true" : undefined}
                  data-flag-focused={
                    !hasText && focusedFlag ? "true" : undefined
                  }
                  spacing={0.5}
                  alignItems={alignToolsRight ? "flex-end" : "flex-start"}
                  sx={{
                    ...(!hasText &&
                      focusedFlag && {
                        p: 0.5,
                        borderRadius: "8px",
                        outline: "2px solid",
                        outlineColor: "status.danger.solid",
                      }),
                  }}
                >
                  {turn.handoff && <HandoffDivider handoff={turn.handoff} />}
                  {!hasText && flagged && (
                    <Stack
                      direction="row"
                      alignItems="center"
                      spacing={0.375}
                      data-testid="turn-failed-here"
                      sx={{ color: "status.danger.fg" }}
                    >
                      <Iconify icon="solar:flag-linear" width={12} />
                      <Typography
                        sx={{
                          typography: "s3",
                          fontWeight: 600,
                          color: "inherit",
                        }}
                      >
                        {THREAD_VIEW_COPY.failedHereLabel}
                      </Typography>
                    </Stack>
                  )}
                  {toolCalls.map((toolCall, toolCallIndex) => (
                    <InlineToolCallRow
                      key={`${toolCall.id || toolCall.name}-${toolCallIndex}`}
                      toolCall={toolCall}
                      prefersReducedMotion={prefersReducedMotion}
                    />
                  ))}
                  {hasText && (
                    <Box sx={{ width: "100%" }}>
                      <TurnBubble
                        turn={turn}
                        isMultiAgent={isMultiAgent}
                        flagged={flagged}
                        focusedFlag={focusedFlag}
                      />
                    </Box>
                  )}
                </Stack>
              );
            })}
            {effectiveIsLive && (
              <StreamingIndicator prefersReducedMotion={prefersReducedMotion} />
            )}
            <ConversationFooter footer={endedFooter} />
          </Stack>
        )}
      </Box>
    </Box>
  );
}

ThreadView.propTypes = {
  run: PropTypes.shape({
    agent: PropTypes.shape({
      multi_agent: PropTypes.bool,
    }),
  }),
  trial: PropTypes.shape({
    call_execution_id: PropTypes.string,
    scenario_key: PropTypes.string,
    scenario_name: PropTypes.string,
    persona_label: PropTypes.string,
    state: PropTypes.oneOf(Object.values(LIVE_TRIAL_STATE)),
    verdict: PropTypes.oneOf([...Object.values(LIVE_TRIAL_VERDICT), null]),
    ended_reason: PropTypes.shape({
      code: PropTypes.string,
      domain: PropTypes.string,
      text: PropTypes.string,
    }),
  }),
  evidence: PropTypes.shape({
    turns: PropTypes.arrayOf(
      PropTypes.shape({
        scenario_key: PropTypes.string,
        turn: PropTypes.number,
        role: PropTypes.oneOf(Object.values(LIVE_TURN_ROLE)),
        participant: PropTypes.string,
        start_ms: PropTypes.number,
        end_ms: PropTypes.number,
        text: PropTypes.string,
        truncated: PropTypes.bool,
        interrupted: PropTypes.bool,
        tool_calls: PropTypes.arrayOf(
          PropTypes.shape({
            id: PropTypes.string,
            name: PropTypes.string,
            status: PropTypes.oneOf(Object.values(LIVE_TOOL_CALL_STATUS)),
            latency_ms: PropTypes.number,
            args_preview: PropTypes.string,
            result_preview: PropTypes.string,
          }),
        ),
        handoff: PropTypes.shape({
          from: PropTypes.string,
          to: PropTypes.string,
        }),
      }),
    ),
    final: PropTypes.bool,
  }),
  isLive: PropTypes.bool,
  isFallback: PropTypes.bool,
  fallbackNote: PropTypes.string,
};

registerStage(LIVE_STAGE_TYPE.CHAT, ThreadView);

export default ThreadView;
