import PropTypes from "prop-types";
import { enqueueSnackbar } from "notistack";
import { keyframes } from "@mui/material/styles";
import { Box, IconButton, Stack, Tooltip, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import { LIVE_RUN_STATUS } from "src/api/simulate-environments/liveRun.constants";
import StatusChip from "../../StatusChip";
import StopRunControl from "../../StopRunControl";
import LiveEpochBar from "./LiveEpochBar";
import {
  formatRunStatusTooltip,
  resolveLiveStopChipStatus,
} from "./liveStop.constants";
import {
  LIVE_RUN_COPY,
  STOPPABLE_LIVE_RUN_STATUSES,
  formatAgentSummary,
} from "./liveRunView.constants";
import { normalizeLiveCounts } from "./liveRunTiming";

const pulseDot = keyframes`
  0%, 100% { opacity: 1; }
  50% { opacity: 0.35; }
`;

function resolveSlot(slot, context) {
  return typeof slot === "function" ? slot(context) : slot;
}

function OutcomeBar({ counts }) {
  const safeTotal = Math.max(1, counts.total);
  const segments = [
    {
      key: "passed",
      count: counts.passed,
      color: "status.success.solid",
    },
    {
      key: "failed",
      count: counts.failed,
      color: "status.danger.solid",
    },
    {
      key: "not_scored",
      count: counts.not_scored,
      color: "text.disabled",
    },
  ];

  return (
    <Box
      role="img"
      aria-label={LIVE_RUN_COPY.header.outcomeBarAriaLabel(counts)}
      data-testid="live-outcome-bar"
      sx={{
        display: "flex",
        height: 3,
        width: "100%",
        bgcolor: "background.neutral",
        overflow: "hidden",
      }}
    >
      {segments
        .filter((segment) => segment.count > 0)
        .map((segment) => (
          <Box
            key={segment.key}
            data-testid={`live-outcome-segment-${segment.key}`}
            sx={{
              width: `${(segment.count / safeTotal) * 100}%`,
              bgcolor: segment.color,
              transition: "width 0.3s ease",
              "@media (prefers-reduced-motion: reduce)": {
                transition: "none",
              },
            }}
          />
        ))}
    </Box>
  );
}

OutcomeBar.propTypes = {
  counts: PropTypes.shape({
    total: PropTypes.number.isRequired,
    done: PropTypes.number.isRequired,
    passed: PropTypes.number.isRequired,
    failed: PropTypes.number.isRequired,
    not_scored: PropTypes.number.isRequired,
    remaining: PropTypes.number.isRequired,
  }).isRequired,
};

function LiveRunNotesRow({ critical, epochBar }) {
  const hasCritical = Boolean(critical && critical.total > 0);
  if (!hasCritical && !epochBar) return null;

  const passedCount = Math.max(0, Number(critical?.passed ?? 0));
  const totalCount = Math.max(0, Number(critical?.total ?? 0));
  const failedCount = Math.max(0, Number(critical?.failed ?? 0));
  const hasFailures = hasCritical && failedCount > 0;

  return (
    <Stack
      direction="row"
      alignItems="center"
      flexWrap="wrap"
      spacing={2.5}
      rowGap={0.75}
      data-testid="live-notes-row"
      sx={{
        px: 3,
        py: 0.875,
        borderBottom: "1px solid",
        borderColor: "divider",
        bgcolor: hasFailures ? "status.danger.bg" : "background.paper",
        flexShrink: 0,
      }}
    >
      {epochBar}
      {hasCritical && (
        <Box
          data-testid="live-critical-bar"
          data-has-failures={hasFailures ? "true" : "false"}
        >
          <Tooltip title={LIVE_RUN_COPY.critical.tooltip} arrow>
            <Stack direction="row" alignItems="center" spacing={0.75}>
              <Iconify
                icon="solar:danger-triangle-bold"
                width={14}
                sx={{ color: "status.danger.fg", flexShrink: 0 }}
              />
              <Typography
                sx={{
                  typography: "s3",
                  color: hasFailures ? "text.primary" : "text.secondary",
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {`${LIVE_RUN_COPY.critical.heading} · `}
                <Box
                  component="span"
                  sx={{ fontWeight: 600, color: "text.primary" }}
                >
                  {LIVE_RUN_COPY.critical.passedOfTotal(
                    passedCount,
                    totalCount,
                  )}
                </Box>
                {` ${LIVE_RUN_COPY.critical.passedSuffix}`}
                {hasFailures && (
                  <Box
                    component="span"
                    data-testid="live-critical-failed"
                    sx={{ fontWeight: 600, color: "status.danger.fg" }}
                  >
                    {` · ${LIVE_RUN_COPY.critical.failedSummary(failedCount)}`}
                  </Box>
                )}
              </Typography>
            </Stack>
          </Tooltip>
        </Box>
      )}
    </Stack>
  );
}

LiveRunNotesRow.propTypes = {
  critical: PropTypes.shape({
    total: PropTypes.number,
    passed: PropTypes.number,
    failed: PropTypes.number,
  }),
  epochBar: PropTypes.node,
};

export default function LiveRunHeader({
  run,
  envName = "",
  executionId,
  elapsed = null,
  isStalled = false,
  isPaused = false,
  onBack,
  stopControlSlot,
  headerActionsSlot = null,
  epochBarSlot,
}) {
  const counts = normalizeLiveCounts(run?.counts);
  const versions = run?.versions ?? null;
  const agentSummary = formatAgentSummary(run?.agent);
  const metadataParts = [
    envName || null,
    versions?.environment_label
      ? LIVE_RUN_COPY.header.environmentVersion(versions.environment_label)
      : null,
    versions?.suite_label
      ? LIVE_RUN_COPY.header.suiteVersion(versions.suite_label)
      : null,
    versions?.agent_label
      ? LIVE_RUN_COPY.header.agentVersion(versions.agent_label)
      : null,
    agentSummary,
  ].filter(Boolean);

  const runIdentifier = run?.test_execution_id || executionId || "";
  const isRunning = run?.status === LIVE_RUN_STATUS.RUNNING;
  const hasActiveStopStatus =
    Boolean(run?.stop?.status) ||
    run?.status === LIVE_RUN_STATUS.STOP_REQUESTED ||
    run?.status === LIVE_RUN_STATUS.STOP_UNCONFIRMED ||
    run?.status === LIVE_RUN_STATUS.CLEANUP_FAILED;
  const allTrialsTerminal =
    counts.total > 0 &&
    counts.queued === 0 &&
    counts.running === 0 &&
    counts.grading === 0;
  const isFinishing = isRunning && allTrialsTerminal && !hasActiveStopStatus;
  const isHeaderPaused = isPaused && !hasActiveStopStatus && !isFinishing;
  const isStoppable =
    STOPPABLE_LIVE_RUN_STATUSES.has(run?.status) && !allTrialsTerminal;

  const handleCopyRunId = async () => {
    if (!runIdentifier) return;
    try {
      await navigator.clipboard?.writeText(runIdentifier);
      enqueueSnackbar(LIVE_RUN_COPY.header.copyRunIdSuccess, {
        variant: "success",
      });
    } catch {
      enqueueSnackbar(LIVE_RUN_COPY.header.copyRunIdError, {
        variant: "error",
      });
    }
  };

  const stopControl =
    stopControlSlot !== undefined ? (
      resolveSlot(stopControlSlot, {
        run,
        executionId,
        stoppable: isStoppable,
      })
    ) : (
      <StopRunControl
        executionId={executionId}
        stoppable={isStoppable}
        runStatus={run?.status}
        liveViewEnabled
        label={LIVE_RUN_COPY.header.stopRunLabel}
      />
    );

  const hasEpoch = Boolean(run?.epoch && typeof run.epoch === "object");
  const resolvedEpochBar =
    epochBarSlot !== undefined ? (
      resolveSlot(epochBarSlot, { epoch: run?.epoch ?? null, run })
    ) : hasEpoch ? (
      <Box
        sx={{
          display: "inline-flex",
          minWidth: 0,
          "& > [data-testid='live-epoch-bar']": {
            px: 0,
            py: 0,
            borderBottom: 0,
            bgcolor: "inherit",
          },
        }}
      >
        <LiveEpochBar epoch={run.epoch} />
      </Box>
    ) : null;

  const livenessDotColor =
    isStalled || isHeaderPaused
      ? "status.warning.solid"
      : isRunning
        ? "status.success.solid"
        : "text.disabled";

  const statusTooltip = formatRunStatusTooltip(run);
  const resolvedChipStatus = run?.status
    ? isHeaderPaused
      ? "paused"
      : resolveLiveStopChipStatus(run.status, run.stop)
    : null;
  const resolvedChipLabel = isHeaderPaused
    ? LIVE_RUN_COPY.header.pausedChipLabel
    : isFinishing
      ? LIVE_RUN_COPY.header.finishingChipLabel
      : run?.status === LIVE_RUN_STATUS.INTERRUPTED
        ? LIVE_RUN_COPY.header.interruptedChipLabel
        : undefined;
  const statusChipBase = resolvedChipStatus ? (
    <Box
      component="span"
      data-testid="live-run-status-chip"
      sx={{ display: "inline-flex", flexShrink: 0 }}
    >
      <StatusChip status={resolvedChipStatus} label={resolvedChipLabel} />
    </Box>
  ) : null;
  const statusChipNode =
    statusChipBase && statusTooltip ? (
      <Tooltip
        arrow
        title={statusTooltip}
        slotProps={{ tooltip: { sx: { whiteSpace: "pre-line" } } }}
      >
        {statusChipBase}
      </Tooltip>
    ) : (
      statusChipBase
    );

  const countsSummary = [
    LIVE_RUN_COPY.header.doneSummary(counts.done, counts.total),
    `${counts.passed} ${LIVE_RUN_COPY.header.passedLabel}`,
    `${counts.failed} ${LIVE_RUN_COPY.header.failedLabel}`,
    LIVE_RUN_COPY.header.notScoredSummary(counts.not_scored),
  ].join(" · ");
  const metadataSummary = metadataParts.map((part) => ` · ${part}`).join("");
  const elapsedSummary = elapsed != null && (
    <>
      {" · "}
      {elapsed}
    </>
  );
  const tooltipSummary = (
    <>
      {countsSummary}
      {elapsedSummary}
      {metadataSummary}
    </>
  );

  return (
    <>
      <Box
        component="header"
        data-testid="live-run-header"
        sx={{
          bgcolor: "background.paper",
          borderBottom: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.5}
          sx={{ px: 3, py: 1.375 }}
        >
          {onBack && (
            <IconButton
              size="small"
              onClick={onBack}
              aria-label={LIVE_RUN_COPY.header.backAriaLabel}
            >
              <Iconify
                icon="solar:alt-arrow-left-linear"
                width={18}
                sx={{ color: "text.subtitle" }}
              />
            </IconButton>
          )}

          <Box flex={1} minWidth={0}>
            <Stack direction="row" alignItems="center" spacing={1}>
              <Typography noWrap sx={{ typography: "m1", fontWeight: 600 }}>
                {LIVE_RUN_COPY.header.runTitle(run?.ordinal)}
              </Typography>
              {statusChipNode}
              {runIdentifier && (
                <Tooltip title={LIVE_RUN_COPY.header.copyRunIdTooltip} arrow>
                  <IconButton
                    size="small"
                    onClick={handleCopyRunId}
                    aria-label={LIVE_RUN_COPY.header.copyRunIdAriaLabel}
                  >
                    <Iconify
                      icon="solar:copy-linear"
                      width={15}
                      sx={{ color: "text.tertiary" }}
                    />
                  </IconButton>
                </Tooltip>
              )}
            </Stack>

            <Tooltip arrow placement="bottom-start" title={tooltipSummary}>
              <Stack
                direction="row"
                alignItems="center"
                spacing={0.75}
                sx={{ mt: 0.375, minWidth: 0 }}
              >
                <Box
                  aria-hidden="true"
                  data-testid="live-liveness-dot"
                  data-liveness-tone={
                    isStalled || isHeaderPaused
                      ? "warning"
                      : isRunning
                        ? "success"
                        : "neutral"
                  }
                  sx={{
                    width: 6,
                    height: 6,
                    borderRadius: "50%",
                    flexShrink: 0,
                    bgcolor: livenessDotColor,
                    animation:
                      isRunning && !isStalled && !isPaused
                        ? `${pulseDot} 1.6s ease-in-out infinite`
                        : "none",
                    "@media (prefers-reduced-motion: reduce)": {
                      animation: "none",
                    },
                  }}
                />
                <Typography
                  noWrap
                  data-testid="live-header-summary"
                  sx={{
                    typography: "s3",
                    color: "text.tertiary",
                    minWidth: 0,
                    fontVariantNumeric: "tabular-nums",
                  }}
                >
                  {`${LIVE_RUN_COPY.header.doneSummary(counts.done, counts.total)} · `}
                  <Box
                    component="span"
                    sx={{
                      fontWeight: 600,
                      color:
                        counts.passed > 0 ? "status.success.fg" : "inherit",
                    }}
                  >
                    {counts.passed}
                  </Box>
                  {` ${LIVE_RUN_COPY.header.passedLabel} · `}
                  <Box
                    component="span"
                    sx={{
                      fontWeight: 600,
                      color: counts.failed > 0 ? "status.danger.fg" : "inherit",
                    }}
                  >
                    {counts.failed}
                  </Box>
                  {` ${LIVE_RUN_COPY.header.failedLabel} · ${LIVE_RUN_COPY.header.notScoredSummary(counts.not_scored)}`}
                  {elapsedSummary}
                  {metadataSummary}
                </Typography>
              </Stack>
            </Tooltip>
          </Box>

          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            sx={{ flexShrink: 0 }}
          >
            {headerActionsSlot}
            {stopControl}
          </Stack>
        </Stack>

        <OutcomeBar counts={counts} />
      </Box>

      <LiveRunNotesRow critical={run?.critical} epochBar={resolvedEpochBar} />
    </>
  );
}

LiveRunHeader.propTypes = {
  run: PropTypes.shape({
    test_execution_id: PropTypes.string,
    ordinal: PropTypes.number,
    status: PropTypes.string,
    agent: PropTypes.shape({
      type_stage: PropTypes.string,
      connector: PropTypes.string,
      provider: PropTypes.string,
      multi_agent: PropTypes.bool,
    }),
    versions: PropTypes.shape({
      agent_label: PropTypes.string,
      environment_label: PropTypes.string,
      suite_label: PropTypes.string,
    }),
    counts: PropTypes.object,
    critical: PropTypes.shape({
      total: PropTypes.number,
      passed: PropTypes.number,
      failed: PropTypes.number,
    }),
    stop: PropTypes.object,
    stops: PropTypes.arrayOf(PropTypes.object),
    resume: PropTypes.shape({
      retried_count: PropTypes.number,
    }),
    epoch: PropTypes.object,
  }),
  envName: PropTypes.string,
  executionId: PropTypes.string,
  elapsed: PropTypes.node,
  isStalled: PropTypes.bool,
  isPaused: PropTypes.bool,
  onBack: PropTypes.func,
  stopControlSlot: PropTypes.oneOfType([PropTypes.node, PropTypes.func]),
  headerActionsSlot: PropTypes.node,
  epochBarSlot: PropTypes.oneOfType([PropTypes.node, PropTypes.func]),
};
