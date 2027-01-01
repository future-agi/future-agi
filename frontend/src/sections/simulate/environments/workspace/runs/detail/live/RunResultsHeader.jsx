import { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { alpha } from "@mui/material/styles";
import {
  Box,
  Chip,
  IconButton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import Label from "src/components/label";
import StatusBadge from "src/components/status-badge/StatusBadge";
import { isTerminalLiveRunStatus } from "src/api/simulate-environments/liveRun";
import {
  RUN_COST_STATE,
  useRunCost,
} from "src/api/simulate-environments/runCost";
import { fToNow } from "src/utils/format-time";
import { dataColor } from "../../runs.constants";
import { formatRunStatusTooltip } from "./liveStop.constants";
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

function formatScenarioBreakdownTooltip(scenarioCounts, trialsPerScenario) {
  const passed = Number(scenarioCounts.passed) || 0;
  const scored = Number(scenarioCounts.scored) || 0;
  const failed = Number(scenarioCounts.failed) || 0;
  const flaky = Number(scenarioCounts.flaky) || 0;
  const notScored = Number(scenarioCounts.not_scored) || 0;
  const lead =
    trialsPerScenario > 1
      ? `${passed} of ${scored} scenarios passed all ${trialsPerScenario} trials`
      : `${passed} of ${scored} scenarios passed`;
  const parts = [lead];
  if (failed > 0) {
    parts.push(`${failed} ${failed === 1 ? "scenario" : "scenarios"} failed`);
  }
  if (flaky > 0) {
    parts.push(`${flaky} flaky`);
  }
  if (notScored > 0) {
    parts.push(
      `${notScored} ${notScored === 1 ? "scenario" : "scenarios"} ${RUN_COST_COPY.header.notScoredLabel}`,
    );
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
 * @typedef {object} RunResultsHeaderProps
 * @property {string | null} [executionId]
 * @property {import("src/generated/api-contracts/api.schemas").LiveRunSummaryApi | null} [run]
 * @property {readonly import("src/generated/api-contracts/api.schemas").LiveTrialRowApi[]} [trials]
 * @property {string | null} [envName]
 * @property {string | null} [runLabel]
 * @property {import("src/generated/api-contracts/api.schemas").RunCostSummaryApi | null} [cost]
 * @property {boolean} [costLoading]
 * @property {boolean} [costError]
 * @property {(() => void) | null} [onBack]
 * @property {(() => void) | null} [onOpenCost]
 * @property {import("react").ReactNode} [shareSlot]
 * @property {(() => void) | null} [onShare]
 * @property {object | null} [reliability]
 * @property {boolean} [reliabilityPending]
 * @property {import("react").ReactNode} [reliabilitySlot]
 * @property {import("react").ReactNode} [actions]
 * @property {boolean} [renderCostDrawer]
 */

/** @param {RunResultsHeaderProps} props */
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
  reliability = null,
  reliabilityPending = false,
  reliabilitySlot = null,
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
  const statusTooltip = formatRunStatusTooltip(run);

  const summary = useMemo(
    () =>
      deriveResultsSummary(run, trials, reliability, { reliabilityPending }),
    [run, trials, reliability, reliabilityPending],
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

  const sublineSegments = useMemo(() => {
    const versions = run?.versions;
    const timestamp = run?.ended_at ?? run?.started_at ?? null;
    const versionParts = [
      versions?.agent_label ? `agent ${versions.agent_label}` : null,
      versions?.environment_label ? `env ${versions.environment_label}` : null,
      versions?.suite_label ? `suite ${versions.suite_label}` : null,
    ].filter(Boolean);
    const trailingParts = [
      formatUnfinishedSubline(summary),
      timestamp ? fToNow(timestamp) : null,
    ].filter(Boolean);
    const envLabel = envName || null;
    const fullText = [...versionParts, envLabel, ...trailingParts]
      .filter(Boolean)
      .join(" · ");
    return {
      prefixText: versionParts.join(" · "),
      envLabel,
      suffixText: trailingParts.join(" · "),
      fullText,
    };
  }, [run, envName, summary]);

  const handleOpenCost = () => {
    onOpenCost?.();
    if (renderCostDrawer) {
      setCostDrawerOpen(true);
    }
  };

  const refetchCost = shouldFetchCost ? () => costQuery.refetch() : undefined;
  const sublineText = sublineSegments.fullText;
  const breakdownTooltip = formatBreakdownTooltip(summary);
  const trialsPerScenario = reliability?.k ?? reliability?.trials ?? 1;
  const passRateTooltip =
    summary.passRateSource === "scenario" && summary.scenarioCounts
      ? formatScenarioBreakdownTooltip(
          summary.scenarioCounts,
          trialsPerScenario,
        )
      : breakdownTooltip;
  const evaluatedLabel = formatEvaluatedOfRequested(
    summary.evaluated,
    summary.requested,
  );

  return (
    <>
      <Stack
        direction="row"
        alignItems="center"
        flexWrap="wrap"
        useFlexGap
        columnGap={2}
        rowGap={1}
        sx={{
          px: 2,
          py: 1.5,
          borderBottom: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
        }}
        data-testid="run-results-header"
      >
        {/* As wide as its first line, so the buttons drop to a row of their own
            before they would cover or cut the run's details. */}
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          data-testid="run-results-header-identity"
          sx={{ flex: "1 1 auto", minWidth: 0, maxWidth: "100%" }}
        >
          {onBack && (
            <IconButton
              size="small"
              onClick={onBack}
              aria-label={RUN_COST_COPY.header.backAriaLabel}
              sx={{ flexShrink: 0 }}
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
              flexWrap="wrap"
              useFlexGap
              columnGap={0.75}
              rowGap={0.5}
              data-testid="run-results-primary-line"
              sx={{ minWidth: 0 }}
            >
              {ordinal != null && (
                <Label
                  sx={{
                    flexShrink: 0,
                    color: (theme) =>
                      dataColor(theme, Math.max(0, ordinal - 1)),
                    bgcolor: (theme) =>
                      alpha(dataColor(theme, Math.max(0, ordinal - 1)), 0.12),
                  }}
                >
                  {ordinal}
                </Label>
              )}

              <Typography
                noWrap
                title={resolvedRunLabel}
                data-testid="run-results-run-label"
                sx={{
                  typography: "m1",
                  fontWeight: 600,
                  color: "text.primary",
                  minWidth: 0,
                }}
              >
                {resolvedRunLabel}
              </Typography>

              {statusMeta &&
                (statusTooltip ? (
                  <Tooltip
                    arrow
                    title={statusTooltip}
                    slotProps={{ tooltip: { sx: { whiteSpace: "pre-line" } } }}
                  >
                    <Box
                      component="span"
                      sx={{ display: "inline-flex", flexShrink: 0 }}
                    >
                      <StatusBadge
                        status={statusMeta.status}
                        role={statusMeta.role}
                        label={statusMeta.label}
                        data-testid="run-results-status-chip"
                      />
                    </Box>
                  </Tooltip>
                ) : (
                  <Box
                    component="span"
                    sx={{ display: "inline-flex", flexShrink: 0 }}
                  >
                    <StatusBadge
                      status={statusMeta.status}
                      role={statusMeta.role}
                      label={statusMeta.label}
                      data-testid="run-results-status-chip"
                    />
                  </Box>
                ))}

              {(summary.passRatePct != null ||
                (!summary.passRatePending &&
                  (summary.scored > 0 || summary.evaluated > 0)) ||
                reliabilitySlot) && (
                <Stack
                  direction="row"
                  alignItems="center"
                  spacing={0.5}
                  sx={{ flexShrink: 0 }}
                >
                  {summary.passRatePct != null ? (
                    <Tooltip arrow title={passRateTooltip}>
                      <Chip
                        size="small"
                        variant="outlined"
                        label={`${summary.passRatePct}% ${RUN_COST_COPY.header.passRateSuffix}`}
                        data-testid="run-results-pass-rate"
                        sx={{
                          fontVariantNumeric: "tabular-nums",
                          flexShrink: 0,
                        }}
                      />
                    </Tooltip>
                  ) : (
                    !summary.passRatePending &&
                    summary.evaluated > 0 && (
                      <Tooltip arrow title={breakdownTooltip}>
                        <Chip
                          size="small"
                          variant="outlined"
                          label={RUN_COST_COPY.header.noScoredLabel}
                          data-testid="run-results-pass-rate"
                          sx={{ flexShrink: 0 }}
                        />
                      </Tooltip>
                    )
                  )}
                  {reliabilitySlot}
                </Stack>
              )}

              {summary.requested > 0 && (
                <Tooltip
                  arrow
                  title={`${evaluatedLabel} · ${breakdownTooltip}`}
                >
                  <Typography
                    component="span"
                    noWrap
                    data-testid="run-results-evaluated-requested"
                    sx={{
                      typography: "s1",
                      color: "text.secondary",
                      fontVariantNumeric: "tabular-nums",
                      whiteSpace: "nowrap",
                      flexShrink: 0,
                      cursor: "default",
                    }}
                  >
                    {evaluatedLabel}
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
                      flexShrink: 0,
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
                    sx={{
                      typography: "s2",
                      color: "text.subtitle",
                      flexShrink: 0,
                    }}
                  >
                    {RUN_COST_COPY.header.costUnavailable}
                  </Typography>
                </Tooltip>
              )}
            </Stack>

            {sublineText && (
              <Tooltip arrow placement="bottom-start" title={sublineText}>
                <Stack
                  direction="row"
                  alignItems="center"
                  data-testid="run-results-subline"
                  sx={{
                    // Takes the first line's width and adds none of its own: a
                    // long environment name is cut, not what moves the buttons.
                    width: 0,
                    minWidth: "100%",
                    mt: 0.375,
                    overflow: "hidden",
                  }}
                >
                  {sublineSegments.prefixText && (
                    <Typography
                      component="span"
                      noWrap
                      sx={{
                        typography: "s3",
                        color: "text.subtitle",
                        flexShrink: 0,
                      }}
                    >
                      {sublineSegments.prefixText}
                    </Typography>
                  )}
                  {sublineSegments.prefixText && sublineSegments.envLabel && (
                    <Typography
                      component="span"
                      sx={{
                        typography: "s3",
                        color: "text.subtitle",
                        flexShrink: 0,
                        whiteSpace: "pre",
                      }}
                    >
                      {" · "}
                    </Typography>
                  )}
                  {sublineSegments.envLabel && (
                    <Typography
                      component="span"
                      noWrap
                      data-testid="run-results-subline-env"
                      sx={{
                        typography: "s3",
                        color: "text.subtitle",
                        minWidth: 0,
                      }}
                    >
                      {sublineSegments.envLabel}
                    </Typography>
                  )}
                  {(sublineSegments.prefixText || sublineSegments.envLabel) &&
                    sublineSegments.suffixText && (
                      <Typography
                        component="span"
                        sx={{
                          typography: "s3",
                          color: "text.subtitle",
                          flexShrink: 0,
                          whiteSpace: "pre",
                        }}
                      >
                        {" · "}
                      </Typography>
                    )}
                  {sublineSegments.suffixText && (
                    <Typography
                      component="span"
                      noWrap
                      data-testid="run-results-subline-trailing"
                      sx={{
                        typography: "s3",
                        color: "text.subtitle",
                        flexShrink: 0,
                      }}
                    >
                      {sublineSegments.suffixText}
                    </Typography>
                  )}
                </Stack>
              </Tooltip>
            )}
          </Box>
        </Stack>

        {(shareSlot || onShare || actions) && (
          <Stack
            direction="row"
            alignItems="center"
            flexWrap="wrap"
            useFlexGap
            gap={0.5}
            data-testid="run-results-header-actions"
            sx={{
              minWidth: 0,
              "& .MuiButton-root": { whiteSpace: "nowrap" },
            }}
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
          onRetry={refetchCost}
          onRefresh={refetchCost}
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
    stops: PropTypes.arrayOf(PropTypes.object),
    resume: PropTypes.shape({
      retried_count: PropTypes.number,
    }),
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
  reliability: PropTypes.object,
  reliabilityPending: PropTypes.bool,
  reliabilitySlot: PropTypes.node,
  actions: PropTypes.node,
  renderCostDrawer: PropTypes.bool,
};
