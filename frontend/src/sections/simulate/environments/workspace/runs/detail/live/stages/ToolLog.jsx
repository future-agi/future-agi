import {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { Alert, Box, Button, Stack, Typography, keyframes } from "@mui/material";

import Iconify from "src/components/iconify";
import { FINAL_LIVE_TRIAL_STATES } from "src/api/simulate-environments/liveRun.constants";
import { registerStage } from "../stageFor";
import { LIVE_STAGE_TYPE } from "../stageRegistry.constants";
import {
  LIVE_TOOL_CALL_STATUS,
  TOOL_LOG_COPY,
  TOOL_LOG_GRID_COLUMNS,
  TOOL_LOG_MONO_FONT,
  TOOL_LOG_STATUS_DOT_TOKEN,
} from "./toolLog.constants";
import {
  extractToolCallRows,
  formatLatencyMs,
  sumCompletedLatencyMs,
} from "./toolLog.utils";

const livePulseAnimation = keyframes`
  0%, 100% { opacity: 1; }
  50% { opacity: 0.3; }
`;

const LIVE_PULSE = `${livePulseAnimation} 1.4s ease-in-out infinite`;
const NEAR_BOTTOM_THRESHOLD_PX = 48;

const VISUALLY_HIDDEN_SX = {
  position: "absolute",
  width: 1,
  height: 1,
  padding: 0,
  margin: -1,
  overflow: "hidden",
  clip: "rect(0, 0, 0, 0)",
  whiteSpace: "nowrap",
  border: 0,
};

function CodePreviewBlock({
  label,
  content,
  isError = false,
  isPlaceholder = false,
}) {
  return (
    <Box sx={{ minWidth: 0 }}>
      <Typography
        sx={{
          typography: "s3",
          fontWeight: 600,
          color: "text.tertiary",
          mb: 0.5,
        }}
      >
        {label}
      </Typography>
      <Box
        component="pre"
        sx={{
          m: 0,
          p: 1.25,
          borderRadius: "6px",
          border: "1px solid",
          borderColor: isError ? "status.danger.border" : "divider",
          bgcolor: isError ? "background.paper" : "background.neutral",
          typography: "s3",
          fontFamily: TOOL_LOG_MONO_FONT,
          color: isError
            ? "status.danger.fg"
            : isPlaceholder
              ? "text.tertiary"
              : "text.primary",
          whiteSpace: "pre-wrap",
          wordBreak: "break-word",
          maxHeight: 220,
          overflow: "auto",
        }}
      >
        {content}
      </Box>
    </Box>
  );
}

CodePreviewBlock.propTypes = {
  label: PropTypes.string.isRequired,
  content: PropTypes.string.isRequired,
  isError: PropTypes.bool,
  isPlaceholder: PropTypes.bool,
};

/**
 * Live MCP tool-call log stage registered for `LIVE_STAGE_TYPE.TOOL_LOG`.
 * Extracts ordered tool calls from `evidence.turns[].tool_calls`, highlights
 * failing rows with DS danger tokens, supports Errors only filtering, and
 * expands full arguments and result previews on row click.
 *
 * @param {import("../stageFor").LiveStageProps} props
 */
export default function ToolLog({
  trial = null,
  evidence = null,
  isLive = false,
  isLoading = false,
  isFetching = false,
  isEvidenceError = false,
  onRetryEvidence = null,
}) {
  const idPrefix = useId();
  const scrollContainerRef = useRef(null);
  const previousRowCountRef = useRef(0);
  const isNearBottomRef = useRef(true);
  const [openRowIds, setOpenRowIds] = useState(() => new Set());
  const [errorsOnly, setErrorsOnly] = useState(false);

  const rows = useMemo(
    () => extractToolCallRows(evidence?.turns),
    [evidence?.turns],
  );

  const trialIsFinal =
    Boolean(evidence?.final) ||
    Boolean(trial?.state && FINAL_LIVE_TRIAL_STATES.has(trial.state));
  const trialIsLive = Boolean(isLive) && !trialIsFinal;

  const trialIdentity =
    trial?.call_execution_id ||
    trial?.scenario_key ||
    evidence?.turns?.[0]?.scenario_key ||
    "";

  useEffect(() => {
    setOpenRowIds(new Set());
    setErrorsOnly(false);
    previousRowCountRef.current = 0;
    isNearBottomRef.current = true;
  }, [trialIdentity]);

  const handleScroll = useCallback((event) => {
    const container = event.currentTarget;
    const distanceFromBottom =
      container.scrollHeight - container.scrollTop - container.clientHeight;
    isNearBottomRef.current = distanceFromBottom <= NEAR_BOTTOM_THRESHOLD_PX;
  }, []);

  useEffect(() => {
    const previousCount = previousRowCountRef.current;
    previousRowCountRef.current = rows.length;
    if (
      !trialIsLive ||
      rows.length <= previousCount ||
      !isNearBottomRef.current
    ) {
      return;
    }
    const container = scrollContainerRef.current;
    if (typeof container?.scrollTo !== "function") {
      return;
    }
    const prefersReducedMotion =
      typeof window !== "undefined" &&
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    container.scrollTo({
      top: container.scrollHeight,
      behavior: prefersReducedMotion ? "auto" : "smooth",
    });
  }, [rows.length, trialIsLive]);

  const completedRows = useMemo(
    () => rows.filter((row) => row.status !== LIVE_TOOL_CALL_STATUS.PENDING),
    [rows],
  );
  const errorCount = useMemo(
    () =>
      rows.filter((row) => row.status === LIVE_TOOL_CALL_STATUS.ERROR).length,
    [rows],
  );
  const totalLatencyMs = useMemo(
    () => sumCompletedLatencyMs(completedRows),
    [completedRows],
  );
  const visibleRows = useMemo(
    () =>
      errorsOnly
        ? rows.filter((row) => row.status === LIVE_TOOL_CALL_STATUS.ERROR)
        : rows,
    [errorsOnly, rows],
  );

  const toggleRow = (rowId) => {
    setOpenRowIds((previous) => {
      const next = new Set(previous);
      if (next.has(rowId)) {
        next.delete(rowId);
      } else {
        next.add(rowId);
      }
      return next;
    });
  };

  const formattedTotalDuration =
    formatLatencyMs(totalLatencyMs) || TOOL_LOG_COPY.zeroDuration;

  const isEvidencePending = Boolean(
    !evidence &&
      rows.length === 0 &&
      (isLoading || (trial && !isEvidenceError)),
  );
  const showEvidenceError = Boolean(
    isEvidenceError && !isEvidencePending && rows.length === 0,
  );
  const emptyMessage = isEvidencePending
    ? TOOL_LOG_COPY.emptyState.loading
    : rows.length === 0
      ? trialIsLive
        ? TOOL_LOG_COPY.emptyState.live
        : TOOL_LOG_COPY.emptyState.idle
      : TOOL_LOG_COPY.emptyState.noErrors;

  return (
    <Box
      data-testid="live-stage-tool-log"
      sx={{
        flex: 1,
        minHeight: 0,
        display: "flex",
        flexDirection: "column",
        bgcolor: "background.neutral",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.25}
        sx={{
          px: 2.5,
          py: 1.25,
          flexShrink: 0,
          borderBottom: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
        }}
      >
        <Typography
          data-testid="tool-log-summary"
          sx={{
            typography: "s3",
            color: "text.secondary",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {TOOL_LOG_COPY.headerSummary(
            completedRows.length,
            formattedTotalDuration,
          )}
        </Typography>

        {errorCount > 0 && (
          <Typography
            data-testid="tool-log-error-count"
            sx={{
              typography: "s3",
              fontWeight: 600,
              color: "status.danger.fg",
              px: 1,
              py: 0.125,
              borderRadius: 10,
              bgcolor: "status.danger.bg",
              border: "1px solid",
              borderColor: "status.danger.border",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {TOOL_LOG_COPY.errorCount(errorCount)}
          </Typography>
        )}

        {trialIsLive && (
          <Stack
            direction="row"
            alignItems="center"
            spacing={0.5}
            data-testid="tool-log-live-indicator"
          >
            <Box
              sx={{
                width: 8,
                height: 8,
                borderRadius: "50%",
                bgcolor: "status.success.solid",
                animation: LIVE_PULSE,
                "@media (prefers-reduced-motion: reduce)": {
                  animation: "none",
                },
              }}
            />
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              {TOOL_LOG_COPY.liveBadge}
            </Typography>
          </Stack>
        )}

        <Box sx={{ flex: 1 }} />

        {(errorCount > 0 || errorsOnly) && (
          <Button
            size="small"
            color="inherit"
            variant={errorsOnly ? "contained" : "outlined"}
            onClick={() => setErrorsOnly((previous) => !previous)}
            aria-pressed={errorsOnly}
            sx={
              errorsOnly
                ? {
                    bgcolor: "action.selected",
                    color: "text.primary",
                    border: "1px solid",
                    borderColor: "border.strong",
                    boxShadow: "none",
                    "&:hover": {
                      bgcolor: "action.selected",
                      boxShadow: "none",
                    },
                  }
                : undefined
            }
          >
            {TOOL_LOG_COPY.errorsOnlyButton}
          </Button>
        )}
      </Stack>

      <Box
        ref={scrollContainerRef}
        onScroll={handleScroll}
        data-testid="tool-log-scroll-container"
        sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2.5 }}
      >
        <Box
          sx={{
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "8px",
            bgcolor: "background.paper",
            overflow: "hidden",
          }}
        >
          <Box
            sx={{
              display: "grid",
              gridTemplateColumns: TOOL_LOG_GRID_COLUMNS,
              columnGap: 1.5,
              px: 1.75,
              py: 0.75,
              borderBottom: "1px solid",
              borderColor: "divider",
              typography: "s3",
              fontWeight: 600,
              color: "text.tertiary",
            }}
          >
            <Box component="span">{TOOL_LOG_COPY.columns.index}</Box>
            <Box component="span">{TOOL_LOG_COPY.columns.tool}</Box>
            <Box component="span">{TOOL_LOG_COPY.columns.arguments}</Box>
            <Box component="span" sx={{ position: "relative" }}>
              <Box component="span" sx={VISUALLY_HIDDEN_SX}>
                {TOOL_LOG_COPY.columns.status}
              </Box>
            </Box>
            <Box component="span" sx={{ textAlign: "right" }}>
              {TOOL_LOG_COPY.columns.time}
            </Box>
            <Box component="span" />
          </Box>

          {showEvidenceError ? (
            <Box data-testid="tool-log-evidence-error" sx={{ p: 1.75 }}>
              <Alert severity="error">
                <Stack spacing={1} alignItems="flex-start">
                  <Box>
                    <Typography sx={{ typography: "s2", fontWeight: 600 }}>
                      {TOOL_LOG_COPY.evidenceErrorTitle}
                    </Typography>
                    <Typography sx={{ typography: "s3", mt: 0.25 }}>
                      {TOOL_LOG_COPY.evidenceErrorBody}
                    </Typography>
                  </Box>
                  {onRetryEvidence && (
                    <Button
                      size="small"
                      variant="outlined"
                      color="inherit"
                      disabled={isFetching}
                      onClick={onRetryEvidence}
                      data-testid="tool-log-evidence-retry"
                    >
                      {isFetching
                        ? TOOL_LOG_COPY.retryingLabel
                        : TOOL_LOG_COPY.retryLabel}
                    </Button>
                  )}
                </Stack>
              </Alert>
            </Box>
          ) : (
            visibleRows.length === 0 && (
              <Typography
                data-testid="tool-log-empty-state"
                sx={{ typography: "s3", color: "text.tertiary", p: 1.75 }}
              >
                {emptyMessage}
              </Typography>
            )
          )}

          {visibleRows.map((row) => {
            const isPending = row.status === LIVE_TOOL_CALL_STATUS.PENDING;
            const isError = row.status === LIVE_TOOL_CALL_STATUS.ERROR;
            const isOpen = openRowIds.has(row.id);
            const panelId = `${idPrefix}-detail-${row.id}`;
            const statusLabel = TOOL_LOG_COPY.statusLabel[row.status];
            const latencyText = isPending
              ? TOOL_LOG_COPY.pendingTime
              : formatLatencyMs(row.latencyMs) || TOOL_LOG_COPY.emptyTime;

            return (
              <Box
                key={row.id}
                data-testid={`tool-log-row-${row.id}`}
                data-status={row.status}
                sx={{
                  borderBottom: "1px solid",
                  borderColor: "divider",
                  "&:last-child": { borderBottom: 0 },
                  bgcolor: isError ? "status.danger.bg" : undefined,
                }}
              >
                <Box
                  role="button"
                  tabIndex={0}
                  aria-expanded={isOpen}
                  aria-controls={panelId}
                  onClick={() => toggleRow(row.id)}
                  onKeyDown={(event) => {
                    if (event.key === "Enter" || event.key === " ") {
                      event.preventDefault();
                      toggleRow(row.id);
                    }
                  }}
                  sx={{
                    display: "grid",
                    gridTemplateColumns: TOOL_LOG_GRID_COLUMNS,
                    columnGap: 1.5,
                    alignItems: "center",
                    px: 1.75,
                    py: 0.875,
                    cursor: "pointer",
                    "&:hover": {
                      bgcolor: "action.hover",
                    },
                    "&:focus-visible": {
                      outline: (theme) =>
                        `2px solid ${theme.palette.border.focus}`,
                      outlineOffset: -2,
                    },
                  }}
                >
                  <Typography
                    sx={{
                      typography: "s3",
                      color: "text.tertiary",
                      fontVariantNumeric: "tabular-nums",
                    }}
                  >
                    {row.rowNumber}
                  </Typography>

                  <Typography
                    noWrap
                    title={row.name}
                    sx={{
                      typography: "s2",
                      fontWeight: 600,
                      fontFamily: TOOL_LOG_MONO_FONT,
                      color: isError ? "status.danger.fg" : "text.primary",
                    }}
                  >
                    {row.name}
                  </Typography>

                  <Typography
                    noWrap
                    title={row.shortArgs}
                    sx={{
                      typography: "s3",
                      fontFamily: TOOL_LOG_MONO_FONT,
                      color: "text.secondary",
                    }}
                  >
                    {row.shortArgs}
                  </Typography>

                  <Box
                    role="img"
                    aria-label={statusLabel}
                    title={statusLabel}
                    data-testid={`tool-log-status-${row.id}`}
                    data-status={row.status}
                    sx={{
                      width: 8,
                      height: 8,
                      borderRadius: "50%",
                      justifySelf: "center",
                      bgcolor: TOOL_LOG_STATUS_DOT_TOKEN[row.status],
                      animation: isPending ? LIVE_PULSE : undefined,
                      "@media (prefers-reduced-motion: reduce)": {
                        animation: "none",
                      },
                    }}
                  />

                  <Typography
                    sx={{
                      typography: "s3",
                      color: "text.secondary",
                      fontVariantNumeric: "tabular-nums",
                      textAlign: "right",
                    }}
                  >
                    {latencyText}
                  </Typography>

                  <Iconify
                    icon={
                      isOpen
                        ? "solar:alt-arrow-up-linear"
                        : "solar:alt-arrow-down-linear"
                    }
                    width={14}
                    sx={{ color: "text.tertiary", justifySelf: "center" }}
                  />
                </Box>

                {isOpen && (
                  <Stack
                    id={panelId}
                    role="region"
                    aria-label={TOOL_LOG_COPY.inspector.regionLabel(row.name)}
                    data-testid={`tool-log-detail-${row.id}`}
                    spacing={1.25}
                    sx={{ px: 1.75, pb: 1.5, pl: 6.5 }}
                  >
                    <CodePreviewBlock
                      label={TOOL_LOG_COPY.inspector.argumentsLabel}
                      content={
                        row.formattedArgs ||
                        TOOL_LOG_COPY.inspector.emptyArguments
                      }
                      isPlaceholder={!row.formattedArgs}
                    />
                    <CodePreviewBlock
                      label={TOOL_LOG_COPY.inspector.resultLabel}
                      content={
                        row.formattedResult ||
                        (isPending
                          ? TOOL_LOG_COPY.inspector.pendingResult
                          : TOOL_LOG_COPY.inspector.emptyResult)
                      }
                      isError={isError && Boolean(row.formattedResult)}
                      isPlaceholder={!row.formattedResult}
                    />
                    {row.truncated && (
                      <Typography
                        sx={{ typography: "s3", color: "text.tertiary" }}
                      >
                        {TOOL_LOG_COPY.inspector.truncatedNote}
                      </Typography>
                    )}
                  </Stack>
                )}
              </Box>
            );
          })}
        </Box>
      </Box>
    </Box>
  );
}

ToolLog.propTypes = {
  run: PropTypes.object,
  trial: PropTypes.shape({
    call_execution_id: PropTypes.string,
    scenario_key: PropTypes.string,
    state: PropTypes.string,
  }),
  evidence: PropTypes.shape({
    turns: PropTypes.arrayOf(PropTypes.object),
    final: PropTypes.bool,
  }),
  isLive: PropTypes.bool,
  isLoading: PropTypes.bool,
  isFetching: PropTypes.bool,
  isEvidenceError: PropTypes.bool,
  onRetryEvidence: PropTypes.func,
  isFallback: PropTypes.bool,
  fallbackNote: PropTypes.string,
};

registerStage(LIVE_STAGE_TYPE.TOOL_LOG, ToolLog);
