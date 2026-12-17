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

const PULSING_KEYS = new Set([
  ENV_STATUS.READING,
  ENV_STATUS.READING_SOURCES,
  ENV_STATUS.APPLYING_SOURCES,
  ENV_STATUS.ADDING_SOURCES,
  ENV_STATUS.BUILDING,
  ENV_STATUS.FINALIZING,
  ENV_STATUS.CANCELLING,
]);

const WAITING_FOR_CAPACITY_TOOLTIP =
  "Waiting for capacity. Starts automatically when a slot frees up.";

function resolvePillState(env, building) {
  const status = env?.status;
  const design = env?.designBuild?.status;
  const isWaitingForCapacity =
    status === ENV_STATUS.WAITING_FOR_CAPACITY &&
    design !== "cancelled" &&
    design !== "failed";
  const isBuilding =
    !isWaitingForCapacity &&
    (building ??
      (env?.buildStatus === BUILD_STATUS.BUILDING || !!env?.buildingLabel));
  const isNeedsInput =
    env?.buildStatus === BUILD_STATUS.NEEDS_INPUT ||
    status === ENV_STATUS.NEEDS_INPUT;
  const isFailed =
    !isBuilding &&
    !isNeedsInput &&
    status !== ENV_STATUS.SOURCE_FAILED &&
    (env?.buildStatus === BUILD_STATUS.FAILED || design === "failed");

  if (status === ENV_STATUS.CANCELLED || design === "cancelled") {
    return {
      key: ENV_STATUS.CANCELLED,
      label: env?.statusLabel || WORKSPACE_COPY.cancelledLabel,
      tooltip: env?.statusTooltip || WORKSPACE_COPY.cancelledTooltip,
      role: "neutral",
    };
  }
  if (status === ENV_STATUS.CANCELLING) {
    return {
      key: ENV_STATUS.CANCELLING,
      label: WORKSPACE_COPY.cancellingLabel,
      tooltip: WORKSPACE_COPY.cancellingTooltip,
    };
  }
  if (status === ENV_STATUS.EXPIRED) {
    return {
      key: ENV_STATUS.EXPIRED,
      label: env?.statusLabel || WORKSPACE_COPY.expiredLabel,
      tooltip: env?.statusTooltip || WORKSPACE_COPY.expiredTooltip,
    };
  }
  if (isFailed) {
    return {
      key: ENV_STATUS.FAILED,
      label: WORKSPACE_COPY.failedLabel,
      tooltip: WORKSPACE_COPY.failedTooltip,
      role: "neutral",
    };
  }
  if (status === ENV_STATUS.SOURCE_FAILED) {
    return {
      key: ENV_STATUS.SOURCE_FAILED,
      label: env?.statusLabel || WORKSPACE_COPY.sourceFailedLabel,
      tooltip: env?.statusTooltip || WORKSPACE_COPY.sourceFailedTooltip,
    };
  }
  if (status === ENV_STATUS.READING_SOURCES) {
    return {
      key: ENV_STATUS.READING_SOURCES,
      label: env?.statusLabel || WORKSPACE_COPY.readingSourcesLabel,
      tooltip: env?.statusTooltip || WORKSPACE_COPY.readingSourcesTooltip,
    };
  }
  if (status === ENV_STATUS.APPLYING_SOURCES) {
    return {
      key: ENV_STATUS.APPLYING_SOURCES,
      label: env?.statusLabel || WORKSPACE_COPY.applyingSourcesLabel,
      tooltip: env?.statusTooltip || WORKSPACE_COPY.applyingSourcesTooltip,
    };
  }
  if (status === ENV_STATUS.ADDING_SOURCES) {
    return {
      key: ENV_STATUS.ADDING_SOURCES,
      label: env?.statusLabel || WORKSPACE_COPY.addingSourcesLabel,
      tooltip: env?.statusTooltip || WORKSPACE_COPY.addingSourcesTooltip,
    };
  }
  if (status === ENV_STATUS.NEEDS_REVIEW) {
    return {
      key: ENV_STATUS.NEEDS_REVIEW,
      label: env?.statusLabel || WORKSPACE_COPY.needsReviewLabel,
      tooltip: env?.statusTooltip || WORKSPACE_COPY.needsReviewTooltip,
    };
  }
  if (status === ENV_STATUS.PARKED) {
    return {
      key: ENV_STATUS.PARKED,
      label: env?.statusLabel || WORKSPACE_COPY.parkedLabel,
      tooltip: env?.statusTooltip || WORKSPACE_COPY.parkedTooltip,
    };
  }
  if (status === ENV_STATUS.NEEDS_CHANGES) {
    return {
      key: ENV_STATUS.NEEDS_CHANGES,
      label: env?.statusLabel || WORKSPACE_COPY.needsChangesLabel,
      tooltip: env?.statusTooltip || WORKSPACE_COPY.needsChangesTooltip,
    };
  }
  if (
    !isNeedsInput &&
    status !== ENV_STATUS.READING &&
    (Boolean(env?.awaitingApproval) || status === ENV_STATUS.AWAITING_APPROVAL)
  ) {
    return {
      key: ENV_STATUS.AWAITING_APPROVAL,
      label: WORKSPACE_COPY.awaitingApprovalLabel,
      tooltip:
        env?.statusTooltip ||
        env?.buildingTooltip ||
        WORKSPACE_COPY.awaitingApprovalTooltip,
    };
  }
  if (isNeedsInput) {
    return {
      key: ENV_STATUS.NEEDS_INPUT,
      label: WORKSPACE_COPY.needsInputLabel,
      tooltip: WORKSPACE_COPY.needsInputTooltip,
    };
  }
  if (status === ENV_STATUS.FINALIZING) {
    return {
      key: ENV_STATUS.FINALIZING,
      label: WORKSPACE_COPY.finalizingLabel,
      tooltip: WORKSPACE_COPY.finalizingTooltip,
    };
  }
  if (status === ENV_STATUS.READING) {
    return {
      key: ENV_STATUS.READING,
      label: env?.statusLabel || WORKSPACE_COPY.readingLabel,
      tooltip: env?.statusTooltip || WORKSPACE_COPY.readingTooltip,
    };
  }
  if (isWaitingForCapacity) {
    return {
      key: ENV_STATUS.WAITING_FOR_CAPACITY,
      label: env?.statusLabel || STATUS_META.waiting_for_capacity.label,
      tooltip: env?.statusTooltip || WAITING_FOR_CAPACITY_TOOLTIP,
    };
  }
  if (isBuilding) {
    return {
      key: ENV_STATUS.BUILDING,
      label: env?.buildingLabel || WORKSPACE_COPY.buildingLabel,
      tooltip: env?.buildingTooltip || WORKSPACE_COPY.buildingTooltip,
    };
  }
  if (status === ENV_STATUS.RUNNING) {
    return {
      key: ENV_STATUS.RUNNING,
      label: STATUS_META.running.label,
      tooltip: WORKSPACE_COPY.runningTooltip,
    };
  }
  if (isBenchmarkAwaitingAgent(env)) {
    return {
      key: "needs_agent",
      label: BENCHMARK_COPY.needsAgentLabel,
      tooltip: BENCHMARK_COPY.needsAgentTooltip,
      noRole: true,
    };
  }
  return {
    key: ENV_STATUS.READY,
    label: WORKSPACE_COPY.live,
    tooltip: WORKSPACE_COPY.liveTooltip,
  };
}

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
  const { key, label, tooltip, role, noRole } = resolvePillState(env, building);
  const pulsing = PULSING_KEYS.has(key);

  return (
    <CustomTooltip show title={tooltip} size="small" arrow>
      <Box component="span" sx={{ display: "inline-flex", cursor: "default" }}>
        <StatusBadge
          status={pulsing ? "building" : key}
          role={noRole ? undefined : (role ?? STATUS_META[key]?.role)}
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
