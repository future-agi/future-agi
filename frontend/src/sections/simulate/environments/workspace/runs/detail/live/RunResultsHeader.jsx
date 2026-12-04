import { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { alpha } from "@mui/material/styles";
import { Box, IconButton, Stack, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge/StatusBadge";
import { isTerminalLiveRunStatus } from "src/api/simulate-environments/liveRun";
import {
  RUN_COST_STATE,
  useRunCost,
} from "src/api/simulate-environments/runCost";
import { fToNow } from "src/utils/format-time";
import { dataColor } from "../../runs.constants";
import { stopTipOf } from "../../runStop";
import RunCostDrawer from "./RunCostDrawer";
import {
  RUN_COST_COPY,
  TERMINAL_RUN_STATUS_META,
  formatCostHeaderLabel,
  formatEvaluatedOfRequested,
} from "./runCost.constants";
import {
  deriveResultsSummary,
  deriveTerminalRunStatus,
} from "./useLiveToResultsHandoff";

const EMPTY_TRIALS = Object.freeze([]);

function formatBreakdownTooltip(summary) {
  const parts = [
    `${summary.passed} ${RUN_COST_COPY.header.passedLabel}`,
    `${summary.failed} ${RUN_COST_COPY.header.failedLabel}`,
  ];
  if (summary.notScored > 0) {
    parts.push(`${summary.notScored} ${RUN_COST_COPY.header.notScoredLabel}`);
  }
  if (summary.interrupted > 0) {
    parts.push(
      `${summary.interrupted} ${RUN_COST_COPY.header.interruptedLabel}`,
    );
  }
  if (summary.notStarted > 0) {
    parts.push(`${summary.notStarted} ${RUN_COST_COPY.header.notStartedLabel}`);
  }
  return parts.join(" · ");
}

function formatUnfinishedSubline(summary) {
  if (summary.unfinished <= 0) return null;
  const parts = [];
  if (summary.interrupted > 0) {
    parts.push(
      `${summary.interrupted} ${RUN_COST_COPY.header.interruptedLabel}`,
    );
  }
  if (summary.notStarted > 0) {
    parts.push(`${summary.notStarted} ${RUN_COST_COPY.header.notStartedLabel}`);
  }
  return parts.join(" · ");
}

/**
 * Finished/settled run results header (F18, D5): derived terminal status chip,
 * pass rate, "X evaluated of Y requested", clickable actuals credits button
 * opening RunCostDrawer, and a share slot ready for LV-F14.
 */
export default function RunResultsHeader({
  executionId = null,
  run,
  trials = EMPTY_TRIALS,
  envName = null,
  runLabel = null,
  cost: costProp,
  costLoading: costLoadingProp,
  costError: costErrorProp,
  onBack = null,
  onOpenCost = null,
  shareSlot = null,
  onShare = null,
  actions = null,
  renderCostDrawer = true,
}) {
  const [costDrawerOpen, setCostDrawerOpen] = useState(false);

  const terminalStatus = deriveTerminalRunStatus(run);
  const isTerminal =
    Boolean(terminalStatus) || isTerminalLiveRunStatus(run?.status);
  const statusMeta = terminalStatus
    ? TERMINAL_RUN_STATUS_META[terminalStatus]
    : null;
  const stopTooltip = stopTipOf(run?.stop);

  const summary = useMemo(
    () => deriveResultsSummary(run, trials),
    [run, trials],
  );

  const resolvedExecutionId = executionId ?? run?.test_execution_id ?? null;
  const shouldFetchCost = Boolean(
    isTerminal && resolvedExecutionId && costProp === undefined,
  );
  const costQuery = useRunCost(resolvedExecutionId, {
    enabled: shouldFetchCost,
    pollWhileProvisional: true,
  });

  const cost = costProp !== undefined ? costProp : costQuery.cost;
  const costLoading =
    costLoadingProp !== undefined
      ? costLoadingProp
      : shouldFetchCost && costQuery.isLoading;
  const costError =
    costErrorProp !== undefined
      ? costErrorProp
      : shouldFetchCost && costQuery.isError && !cost;

  const ordinal = Number.isFinite(run?.ordinal) ? run.ordinal : null;
  const resolvedRunLabel =
    runLabel ??
    (ordinal != null
      ? `${RUN_COST_COPY.header.runLabelPrefix} ${ordinal}`
      : RUN_COST_COPY.header.defaultRunLabel);

  const costButtonLabel = isTerminal ? formatCostHeaderLabel(cost) : null;
  const isCostFinal = cost?.state === RUN_COST_STATE.FINAL;
  const costTooltip =
    cost?.final_reason ||
    (isCostFinal
      ? RUN_COST_COPY.header.creditsTooltipFinal
      : RUN_COST_COPY.header.creditsTooltipProvisional);

  const sublineParts = useMemo(() => {
    const versions = run?.versions;
    const timestamp = run?.ended_at ?? run?.started_at ?? null;
    return [
      versions?.agent_label ? `agent ${versions.agent_label}` : null,
      versions?.environment_label ? `env ${versions.environment_label}` : null,
      versions?.suite_label ? `suite ${versions.suite_label}` : null,
      envName || null,
      formatUnfinishedSubline(summary),
      timestamp ? fToNow(timestamp) : null,
    ].filter(Boolean);
  }, [run, envName, summary]);

  const handleOpenCost = () => {
    onOpenCost?.();
    if (renderCostDrawer) {
      setCostDrawerOpen(true);
    }
  };

  return (
    <>
      <Stack
        direction="row"
        alignItems="center"
        spacing={2}
        sx={{
          px: 3,
          py: 1.5,
          borderBottom: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
        }}
        data-testid="run-results-header"
      >
        {onBack && (
          <IconButton
            size="small"
            onClick={onBack}
            aria-label={RUN_COST_COPY.header.backAriaLabel}
          >
            <Iconify
              icon="solar:alt-arrow-left-linear"
              width={18}
              sx={{ color: "text.subtitle" }}
            />
          </IconButton>
        )}

        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Stack
            direction="row"
            alignItems="center"
            spacing={1.25}
            flexWrap="wrap"
            useFlexGap
          >
            {ordinal != null && (
              <Box
                sx={{
                  width: 24,
                  height: 24,
                  borderRadius: "4px",
                  flexShrink: 0,
                  display: "grid",
                  placeItems: "center",
                  typography: "s3",
                  fontWeight: 600,
                  color: (theme) => dataColor(theme, Math.max(0, ordinal - 1)),
                  bgcolor: (theme) =>
                    alpha(dataColor(theme, Math.max(0, ordinal - 1)), 0.12),
                }}
              >
                {ordinal}
              </Box>
            )}

            <Typography
              noWrap
              sx={{ typography: "m1", fontWeight: 600, color: "text.primary" }}
            >
              {resolvedRunLabel}
            </Typography>

            {statusMeta &&
              (stopTooltip ? (
                <Tooltip arrow title={stopTooltip}>
                  <Box component="span" sx={{ display: "inline-flex" }}>
                    <StatusBadge
                      status={statusMeta.status}
                      role={statusMeta.role}
                      label={statusMeta.label}
                      data-testid="run-results-status-chip"
                    />
                  </Box>
                </Tooltip>
              ) : (
                <StatusBadge
                  status={statusMeta.status}
                  role={statusMeta.role}
                  label={statusMeta.label}
                  data-testid="run-results-status-chip"
                />
              ))}

            {summary.scored > 0 ? (
              <Tooltip arrow title={formatBreakdownTooltip(summary)}>
                <Box
                  component="span"
                  data-testid="run-results-pass-rate"
                  sx={{
                    display: "inline-flex",
                    alignItems: "center",
                    px: 0.875,
                    py: 0.25,
                    borderRadius: "4px",
                    border: "1px solid",
                    borderColor: "border.default",
                    bgcolor: "background.neutral",
                    typography: "s1",
                    fontWeight: 600,
                    color: "text.primary",
                    fontVariantNumeric: "tabular-nums",
                    whiteSpace: "nowrap",
                    cursor: "default",
                  }}
                >
                  {`${summary.passRatePct}% ${RUN_COST_COPY.header.passRateSuffix}`}
                </Box>
              </Tooltip>
            ) : (
              summary.evaluated > 0 && (
                <Tooltip arrow title={formatBreakdownTooltip(summary)}>
                  <Box
                    component="span"
                    data-testid="run-results-pass-rate"
                    sx={{
                      display: "inline-flex",
                      alignItems: "center",
                      px: 0.875,
                      py: 0.25,
                      borderRadius: "4px",
                      border: "1px solid",
                      borderColor: "border.default",
                      bgcolor: "background.neutral",
                      typography: "s1",
                      fontWeight: 500,
                      color: "text.secondary",
                      whiteSpace: "nowrap",
                      cursor: "default",
                    }}
                  >
                    {RUN_COST_COPY.header.noScoredLabel}
                  </Box>
                </Tooltip>
              )
            )}

            {summary.requested > 0 && (
              <Tooltip arrow title={formatBreakdownTooltip(summary)}>
                <Typography
                  component="span"
                  noWrap
                  data-testid="run-results-evaluated-requested"
                  sx={{
                    typography: "s1",
                    color: "text.secondary",
                    fontVariantNumeric: "tabular-nums",
                    cursor: "default",
                  }}
                >
                  {formatEvaluatedOfRequested(
                    summary.evaluated,
                    summary.requested,
                  )}
                </Typography>
              </Tooltip>
            )}

            {costButtonLabel && (
              <Tooltip arrow title={costTooltip}>
                <Box
                  component="button"
                  type="button"
                  onClick={handleOpenCost}
                  data-testid="run-results-cost-button"
                  sx={{
                    border: 0,
                    p: 0,
                    m: 0,
                    bgcolor: "transparent",
                    fontFamily: "inherit",
                    typography: "s1",
                    color: "text.secondary",
                    fontVariantNumeric: "tabular-nums",
                    whiteSpace: "nowrap",
                    cursor: "pointer",
                    borderRadius: 0.5,
                    "&:hover": {
                      color: "text.primary",
                      textDecoration: "underline",
                    },
                    "&:focus-visible": {
                      outline: "2px solid",
                      outlineColor: "border.focus",
                      outlineOffset: 2,
                    },
                  }}
                >
                  {costButtonLabel}
                </Box>
              </Tooltip>
            )}

            {isTerminal && !costButtonLabel && !costLoading && costError && (
              <Tooltip
                arrow
                title={RUN_COST_COPY.header.costUnavailableTooltip}
              >
                <Typography
                  component="span"
                  noWrap
                  data-testid="run-results-cost-unavailable"
                  sx={{ typography: "s2", color: "text.subtitle" }}
                >
                  {RUN_COST_COPY.header.costUnavailable}
                </Typography>
              </Tooltip>
            )}
          </Stack>

          {sublineParts.length > 0 && (
            <Typography
              noWrap
              data-testid="run-results-subline"
              sx={{
                typography: "s3",
                color: "text.subtitle",
                mt: 0.375,
              }}
            >
              {sublineParts.join(" · ")}
            </Typography>
          )}
        </Box>

        {(shareSlot || onShare || actions) && (
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            sx={{ flexShrink: 0 }}
          >
            {shareSlot ? (
              <Box
                data-testid="run-results-header-share-slot"
                sx={{ display: "inline-flex" }}
              >
                {shareSlot}
              </Box>
            ) : (
              onShare && (
                <Tooltip arrow title={RUN_COST_COPY.header.shareAriaLabel}>
                  <IconButton
                    size="small"
                    onClick={onShare}
                    aria-label={RUN_COST_COPY.header.shareAriaLabel}
                    data-testid="run-results-header-share-button"
                  >
                    <Iconify icon="solar:share-linear" width={16} />
                  </IconButton>
                </Tooltip>
              )
            )}
            {actions}
          </Stack>
        )}
      </Stack>

      {renderCostDrawer && isTerminal && (
        <RunCostDrawer
          open={costDrawerOpen}
          onClose={() => setCostDrawerOpen(false)}
          executionId={resolvedExecutionId}
          runLabel={resolvedRunLabel}
          cost={cost}
          isLoading={costLoading}
          isError={costError}
          onRetry={shouldFetchCost ? () => costQuery.refetch() : undefined}
        />
      )}
    </>
  );
}

RunResultsHeader.propTypes = {
  executionId: PropTypes.string,
  run: PropTypes.shape({
    test_execution_id: PropTypes.string,
    ordinal: PropTypes.number,
    status: PropTypes.string,
    started_at: PropTypes.string,
    ended_at: PropTypes.string,
    versions: PropTypes.shape({
      agent_label: PropTypes.string,
      environment_label: PropTypes.string,
      suite_label: PropTypes.string,
    }),
    counts: PropTypes.shape({
      total: PropTypes.number,
      done: PropTypes.number,
      passed: PropTypes.number,
      failed: PropTypes.number,
      not_scored: PropTypes.number,
      interrupted: PropTypes.number,
      not_started: PropTypes.number,
    }),
    stop: PropTypes.object,
  }),
  trials: PropTypes.arrayOf(PropTypes.object),
  envName: PropTypes.string,
  runLabel: PropTypes.string,
  cost: PropTypes.object,
  costLoading: PropTypes.bool,
  costError: PropTypes.bool,
  onBack: PropTypes.func,
  onOpenCost: PropTypes.func,
  shareSlot: PropTypes.node,
  onShare: PropTypes.func,
  actions: PropTypes.node,
  renderCostDrawer: PropTypes.bool,
};
