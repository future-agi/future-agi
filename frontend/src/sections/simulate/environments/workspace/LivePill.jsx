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
  const isCancelling = env?.status === ENV_STATUS.CANCELLING;
  // A design's first build that was stopped or failed says so too.
  const design = env?.designBuild?.status;
  const isCancelled =
    env?.status === ENV_STATUS.CANCELLED || design === "cancelled";
  const isExpired = env?.status === ENV_STATUS.EXPIRED;
  const isSourceFailed = env?.status === ENV_STATUS.SOURCE_FAILED;
  const isReadingSources = env?.status === ENV_STATUS.READING_SOURCES;
  const isApplyingSources = env?.status === ENV_STATUS.APPLYING_SOURCES;
  const isAddingSources = env?.status === ENV_STATUS.ADDING_SOURCES;
  const isNeedsReview = env?.status === ENV_STATUS.NEEDS_REVIEW;
  const isParked = env?.status === ENV_STATUS.PARKED;
  const isNeedsChanges = env?.status === ENV_STATUS.NEEDS_CHANGES;
  const isNeedsInput =
    env?.buildStatus === BUILD_STATUS.NEEDS_INPUT ||
    env?.status === ENV_STATUS.NEEDS_INPUT;
  const isReading = env?.status === ENV_STATUS.READING;
  const isFinalizing = env?.status === ENV_STATUS.FINALIZING;
  const isAwaiting =
    !isSourceFailed &&
    !isReadingSources &&
    !isApplyingSources &&
    !isAddingSources &&
    !isNeedsReview &&
    !isParked &&
    !isNeedsChanges &&
    !isNeedsInput &&
    !isReading &&
    !isCancelled &&
    !isExpired &&
    !isCancelling &&
    (Boolean(env?.awaitingApproval) ||
      env?.status === ENV_STATUS.AWAITING_APPROVAL);
  const isWaitingForCapacity =
    !isCancelled &&
    !isCancelling &&
    !isExpired &&
    !isSourceFailed &&
    env?.status === ENV_STATUS.WAITING_FOR_CAPACITY;
  // A design's first build streams into the workspace without being a job
  // build, so it names itself ("Building v1").
  const isBuilding =
    !isWaitingForCapacity &&
    (building ??
      (env?.buildStatus === BUILD_STATUS.BUILDING || !!env?.buildingLabel));
  const isFailed =
    !isBuilding &&
    !isNeedsInput &&
    !isSourceFailed &&
    (env?.buildStatus === BUILD_STATUS.FAILED || design === "failed");
  const isRunning =
    !isBuilding &&
    !isNeedsInput &&
    !isFailed &&
    !isSourceFailed &&
    env?.status === ENV_STATUS.RUNNING;
  const isNeedsAgent =
    !isAwaiting &&
    !isNeedsInput &&
    !isNeedsReview &&
    !isNeedsChanges &&
    !isParked &&
    !isSourceFailed &&
    !isReadingSources &&
    !isApplyingSources &&
    !isAddingSources &&
    !isCancelled &&
    !isExpired &&
    !isCancelling &&
    !isFailed &&
    !isFinalizing &&
    !isReading &&
    !isBuilding &&
    !isRunning &&
    isBenchmarkAwaitingAgent(env);
  const key = isCancelled
    ? ENV_STATUS.CANCELLED
    : isCancelling
      ? ENV_STATUS.CANCELLING
      : isExpired
        ? ENV_STATUS.EXPIRED
        : isFailed
        ? ENV_STATUS.FAILED
        : isSourceFailed
          ? ENV_STATUS.SOURCE_FAILED
          : isReadingSources
            ? ENV_STATUS.READING_SOURCES
            : isApplyingSources
              ? ENV_STATUS.APPLYING_SOURCES
              : isAddingSources
              ? ENV_STATUS.ADDING_SOURCES
              : isNeedsReview
                ? ENV_STATUS.NEEDS_REVIEW
                : isParked
                  ? ENV_STATUS.PARKED
                  : isNeedsChanges
                    ? ENV_STATUS.NEEDS_CHANGES
                    : isAwaiting
                      ? ENV_STATUS.AWAITING_APPROVAL
                      : isNeedsInput
                        ? ENV_STATUS.NEEDS_INPUT
                        : isFinalizing
                          ? ENV_STATUS.FINALIZING
                          : isReading
                            ? ENV_STATUS.READING
                            : isWaitingForCapacity
                              ? ENV_STATUS.WAITING_FOR_CAPACITY
                              : isBuilding
                                ? ENV_STATUS.BUILDING
                              : isRunning
                                ? ENV_STATUS.RUNNING
                                : isNeedsAgent
                                  ? "needs_agent"
                                  : ENV_STATUS.READY;
  const label = isCancelled
    ? env?.statusLabel || WORKSPACE_COPY.cancelledLabel
    : isCancelling
      ? WORKSPACE_COPY.cancellingLabel
      : isExpired
        ? env?.statusLabel || WORKSPACE_COPY.expiredLabel
        : isFailed
        ? WORKSPACE_COPY.failedLabel
        : isSourceFailed
          ? env?.statusLabel || WORKSPACE_COPY.sourceFailedLabel
          : isReadingSources
            ? env?.statusLabel || WORKSPACE_COPY.readingSourcesLabel
            : isApplyingSources
              ? env?.statusLabel || WORKSPACE_COPY.applyingSourcesLabel
              : isAddingSources
              ? env?.statusLabel || WORKSPACE_COPY.addingSourcesLabel
              : isNeedsReview
                ? env?.statusLabel || WORKSPACE_COPY.needsReviewLabel
                : isParked
                  ? env?.statusLabel || WORKSPACE_COPY.parkedLabel
                  : isNeedsChanges
                    ? env?.statusLabel || WORKSPACE_COPY.needsChangesLabel
                    : isAwaiting
                      ? WORKSPACE_COPY.awaitingApprovalLabel
                      : isNeedsInput
                        ? WORKSPACE_COPY.needsInputLabel
                        : isFinalizing
                          ? WORKSPACE_COPY.finalizingLabel
                          : isReading
                            ? env?.statusLabel || WORKSPACE_COPY.readingLabel
                            : isWaitingForCapacity
                              ? env?.statusLabel ||
                                STATUS_META.waiting_for_capacity.label
                              : isBuilding
                                ? env?.buildingLabel ||
                                  WORKSPACE_COPY.buildingLabel
                              : isRunning
                                ? STATUS_META.running.label
                                : isNeedsAgent
                                  ? BENCHMARK_COPY.needsAgentLabel
                                  : WORKSPACE_COPY.live;
  const tooltip = isCancelled
    ? env?.statusTooltip || WORKSPACE_COPY.cancelledTooltip
    : isCancelling
      ? WORKSPACE_COPY.cancellingTooltip
      : isExpired
        ? env?.statusTooltip || WORKSPACE_COPY.expiredTooltip
        : isFailed
        ? WORKSPACE_COPY.failedTooltip
        : isSourceFailed
          ? env?.statusTooltip || WORKSPACE_COPY.sourceFailedTooltip
          : isReadingSources
            ? env?.statusTooltip || WORKSPACE_COPY.readingSourcesTooltip
            : isApplyingSources
              ? env?.statusTooltip || WORKSPACE_COPY.applyingSourcesTooltip
              : isAddingSources
              ? env?.statusTooltip || WORKSPACE_COPY.addingSourcesTooltip
              : isNeedsReview
                ? env?.statusTooltip || WORKSPACE_COPY.needsReviewTooltip
                : isParked
                  ? env?.statusTooltip || WORKSPACE_COPY.parkedTooltip
                  : isNeedsChanges
                    ? env?.statusTooltip || WORKSPACE_COPY.needsChangesTooltip
                    : isAwaiting
                      ? env?.statusTooltip ||
                        env?.buildingTooltip ||
                        WORKSPACE_COPY.awaitingApprovalTooltip
                      : isNeedsInput
                        ? WORKSPACE_COPY.needsInputTooltip
                        : isFinalizing
                          ? WORKSPACE_COPY.finalizingTooltip
                          : isReading
                            ? env?.statusTooltip ||
                              WORKSPACE_COPY.readingTooltip
                            : isWaitingForCapacity
                              ? env?.statusTooltip ||
                                "Waiting for capacity. Starts automatically when a slot frees up."
                              : isBuilding
                                ? env?.buildingTooltip ||
                                  WORKSPACE_COPY.buildingTooltip
                              : isRunning
                                ? WORKSPACE_COPY.runningTooltip
                                : isNeedsAgent
                                  ? BENCHMARK_COPY.needsAgentTooltip
                                  : WORKSPACE_COPY.liveTooltip;
  // The in-flight states pulse; the rest sit still.
  const pulsing =
    !isAwaiting &&
    !isNeedsInput &&
    !isNeedsReview &&
    !isNeedsChanges &&
    !isParked &&
    !isExpired &&
    !isSourceFailed &&
    (isReading ||
      isReadingSources ||
      isApplyingSources ||
      isAddingSources ||
      isBuilding ||
      isFinalizing ||
      isCancelling);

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
                : STATUS_META[key]?.role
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
    statusLabel: PropTypes.string,
    statusTooltip: PropTypes.string,
    buildingLabel: PropTypes.string,
    buildingTooltip: PropTypes.string,
    designBuild: PropTypes.shape({ status: PropTypes.string }),
    source: PropTypes.shape({ kind: PropTypes.string }),
    benchmarkRelease: PropTypes.shape({ isLocked: PropTypes.bool }),
  }),
  building: PropTypes.bool,
};
