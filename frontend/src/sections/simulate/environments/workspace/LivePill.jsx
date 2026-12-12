import PropTypes from "prop-types";
import { Box } from "@mui/material";
import CustomTooltip from "src/components/tooltip";
import StatusBadge from "src/components/status-badge/StatusBadge";
import {
  BENCHMARK_COPY,
  isBenchmarkAwaitingAgent,
} from "../benchmarks/benchmarkCopy";
import {
  BUILD_STATUS,
  ENV_STATUS,
  STATUS_META,
} from "../myEnvironments.constants";
import { WORKSPACE_COPY } from "./workspace.constants";

// The status chip beside an environment's name, drawn by the shared
// StatusBadge. Keyed on the env's build status: "Ready" once the environment is
// built and runnable, a live "Building" while it is still being derived (you
// cannot correct a world that isn't done being built), and a static "Failed"
// once a build stage is terminal-failed — a failed build must not read as still
// building.
//
// Roles come from STATUS_META, the same source the table's StatusPill uses, so
// the chip inside the workspace matches the one outside it.
export default function LivePill({ env, building }) {
  const isAwaiting =
    Boolean(env?.awaitingApproval) ||
    env?.status === ENV_STATUS.AWAITING_APPROVAL;
  const isNeedsInput =
    env?.buildStatus === BUILD_STATUS.NEEDS_INPUT ||
    env?.status === ENV_STATUS.NEEDS_INPUT;
  const isCancelling = env?.status === ENV_STATUS.CANCELLING;
  // A design's first build that was stopped or failed says so too.
  const design = env?.designBuild?.status;
  const isCancelled =
    env?.status === ENV_STATUS.CANCELLED || design === "cancelled";
  const isFinalizing = env?.status === ENV_STATUS.FINALIZING;
  const isReading = env?.status === ENV_STATUS.READING;
  // A design's first build streams into the workspace without being a job
  // build, so it names itself ("Building v1").
  const isBuilding =
    building ??
    (env?.buildStatus === BUILD_STATUS.BUILDING || !!env?.buildingLabel);
  const isFailed =
    !isBuilding &&
    !isNeedsInput &&
    (env?.buildStatus === BUILD_STATUS.FAILED || design === "failed");
  const isRunning =
    !isBuilding &&
    !isNeedsInput &&
    !isFailed &&
    env?.status === ENV_STATUS.RUNNING;
  const isNeedsAgent =
    !isAwaiting &&
    !isNeedsInput &&
    !isCancelled &&
    !isCancelling &&
    !isFailed &&
    !isFinalizing &&
    !isReading &&
    !isBuilding &&
    !isRunning &&
    isBenchmarkAwaitingAgent(env);
  const key = isAwaiting
    ? ENV_STATUS.AWAITING_APPROVAL
    : isNeedsInput
      ? ENV_STATUS.NEEDS_INPUT
      : isCancelled
        ? ENV_STATUS.CANCELLED
        : isCancelling
          ? ENV_STATUS.CANCELLING
          : isFailed
            ? ENV_STATUS.FAILED
            : isFinalizing
              ? ENV_STATUS.FINALIZING
              : isReading
                ? ENV_STATUS.READING
                : isBuilding
                  ? ENV_STATUS.BUILDING
                  : isRunning
                    ? ENV_STATUS.RUNNING
                    : isNeedsAgent
                      ? "needs_agent"
                      : ENV_STATUS.READY;
  const label = isAwaiting
    ? WORKSPACE_COPY.awaitingApprovalLabel
    : isNeedsInput
      ? WORKSPACE_COPY.needsInputLabel
      : isCancelled
        ? WORKSPACE_COPY.cancelledLabel
        : isCancelling
          ? WORKSPACE_COPY.cancellingLabel
          : isFailed
            ? WORKSPACE_COPY.failedLabel
            : isFinalizing
              ? WORKSPACE_COPY.finalizingLabel
              : isReading
                ? WORKSPACE_COPY.readingLabel
                : isBuilding
                  ? env?.buildingLabel || WORKSPACE_COPY.buildingLabel
                  : isRunning
                    ? STATUS_META.running.label
                    : isNeedsAgent
                      ? BENCHMARK_COPY.needsAgentLabel
                      : WORKSPACE_COPY.live;
  const tooltip = isAwaiting
    ? env?.buildingTooltip || WORKSPACE_COPY.awaitingApprovalTooltip
    : isNeedsInput
      ? WORKSPACE_COPY.needsInputTooltip
      : isCancelled
        ? WORKSPACE_COPY.cancelledTooltip
        : isCancelling
          ? WORKSPACE_COPY.cancellingTooltip
          : isFailed
            ? WORKSPACE_COPY.failedTooltip
            : isFinalizing
              ? WORKSPACE_COPY.finalizingTooltip
              : isReading
                ? WORKSPACE_COPY.readingTooltip
                : isBuilding
                  ? env?.buildingTooltip || WORKSPACE_COPY.buildingTooltip
                  : isRunning
                    ? WORKSPACE_COPY.runningTooltip
                    : isNeedsAgent
                      ? BENCHMARK_COPY.needsAgentTooltip
                      : WORKSPACE_COPY.liveTooltip;
  // The in-flight states pulse; the rest sit still.
  const pulsing =
    !isAwaiting &&
    !isNeedsInput &&
    (isReading || isBuilding || isFinalizing || isCancelling);

  return (
    <CustomTooltip show title={tooltip} size="small" arrow>
      <Box component="span" sx={{ display: "inline-flex", cursor: "default" }}>
        <StatusBadge
          status={pulsing ? "building" : key}
          role={
            isNeedsAgent
              ? undefined
              : isFailed || isCancelled
                ? "neutral"
                : STATUS_META[key].role
          }
          label={label}
          variant="badge"
        />
      </Box>
    </CustomTooltip>
  );
}

LivePill.propTypes = {
  env: PropTypes.shape({
    awaitingApproval: PropTypes.bool,
    buildStatus: PropTypes.string,
    status: PropTypes.string,
    buildingLabel: PropTypes.string,
    buildingTooltip: PropTypes.string,
    designBuild: PropTypes.shape({ status: PropTypes.string }),
    source: PropTypes.shape({ kind: PropTypes.string }),
    benchmarkRelease: PropTypes.shape({ isLocked: PropTypes.bool }),
  }),
  building: PropTypes.bool,
};
