import { Box, IconButton, keyframes } from "@mui/material";
import React, { useContext, useMemo } from "react";
import PropTypes from "prop-types";
import { format } from "date-fns";
import SvgColor from "src/components/svg-color";
import StatusBadge from "src/components/status-badge/StatusBadge";
import { EXECUTION_STATUS_ROLE } from "src/sections/common/simulation/constants/statusStyles";
import CustomTooltip from "src/components/tooltip";
import { ShowComponent } from "src/components/show/ShowComponent";
import { useReRunExperiment, useStopExperiment } from "../Experiment/api";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { absentTemplateOf } from "src/launch/absentPathGuard";
import { isLaunchBuild, SHOW_UNRELEASED_PARTS } from "src/launch/launchSwitch";
import { endpoints } from "src/utils/axios";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";

// The Experiments list's table: its columns, status badge and row actions.
// The dataset's Experiments tab uses them for its list, and the group of
// experiments created before runs were recorded uses the same ones.

// ── Status badge (matches ConsistentCellRender) ──────────────────────

const spin = keyframes`
  from { transform: rotate(0deg); }
  to { transform: rotate(360deg); }
`;

const STATUS_META = {
  NotStarted: {
    icon: "/assets/icons/ic_call_pending.svg",
    label: "Not Started",
  },
  Queued: { icon: "/assets/icons/ic_queued_header.svg" },
  Running: { icon: "/assets/icons/ic_queued_header.svg" },
  Completed: { icon: "/assets/icons/ic_completed.svg" },
  Cancelled: { icon: "/assets/icons/ic_close.svg" },
  Failed: { icon: "/assets/icons/ic_failed.svg" },
  Error: { icon: "/assets/icons/ic_failed.svg", role: "danger" },
  // The words the run chips use (common/Runs/runStatus): never Completed.
  PartialCompleted: {
    icon: "/assets/icons/ic_warning.svg",
    label: "Finished with errors",
    role: "warning",
  },
  PartialRun: {
    icon: "/assets/icons/ic_warning.svg",
    label: "Finished with errors",
    role: "warning",
  },
  ExperimentEvaluation: {
    icon: "/assets/icons/ic_queued_header.svg",
    label: "Scoring",
    role: "info",
  },
  Editing: { icon: "/assets/icons/ic_edit_pencil.svg" },
};
// Any other status: its own text in neutral grey, never a green Completed.
const UNKNOWN_STATUS_META = { icon: null, role: "neutral" };

export const StatusChip = ({ status }) => {
  const s = Object.hasOwn(STATUS_META, status ?? "")
    ? STATUS_META[status]
    : UNKNOWN_STATUS_META;
  return (
    <StatusBadge
      status={status}
      label={s.label || status || "Unknown"}
      role={s.role ?? EXECUTION_STATUS_ROLE[status]}
      icon={
        s.icon ? (
          <SvgColor
            src={s.icon}
            sx={{
              height: 13,
              width: 13,
              ...(status === "Running" && {
                animation: `${spin} 1s linear infinite`,
              }),
            }}
          />
        ) : undefined
      }
    />
  );
};

StatusChip.propTypes = { status: PropTypes.string };

// ── Actions cell (rerun / stop) ─────────────────────────────────────

const COMPLETED_STATUSES = ["completed", "failed", "cancelled"];
const RUNNING_STATUSES = ["running", "queued", "notstarted"];
const NON_RERUNNABLE_TYPES = new Set(["external", "uploaded", "sdk_upload"]);
const ClassicExperimentRowContext = React.createContext(null);

export const CLASSIC_RERUN_MESSAGES = Object.freeze({
  enabled: "Rerun Experiment",
  viewer:
    "Viewers can't rerun experiments. Ask a workspace admin for Member access.",
  capabilityUnavailable:
    "Rerun isn't available because the server capability is disabled.",
  externalRun:
    "Uploaded or external experiments can't be rerun from the server.",
  noRunnableConfig:
    "This experiment has no runnable prompts, agents, or evaluations to rerun.",
  ineligible: "This experiment isn't eligible for rerun.",
});

/**
 * Determine whether a classic experiment row can be rerun given its terminal
 * status, server capability (`exp.rerun` or row-level capability flag), row
 * eligibility metadata, and user role.
 */
export function getClassicRerunEligibility(
  experiment,
  {
    canRunExp = true,
    capabilityAvailable = !(isLaunchBuild() && !SHOW_UNRELEASED_PARTS && Boolean(absentTemplateOf(endpoints.develop.experiment.rerun))),
  } = {},
) {
  const normalizedStatus = experiment?.status?.toLowerCase();
  if (!COMPLETED_STATUSES.includes(normalizedStatus)) {
    return {
      isTerminal: false,
      eligible: false,
      reason: null,
    };
  }
  if (!canRunExp) {
    return {
      isTerminal: true,
      eligible: false,
      reason: CLASSIC_RERUN_MESSAGES.viewer,
    };
  }
  const serverCapDisabled =
    !capabilityAvailable ||
    experiment?.capabilities?.rerun === false ||
    experiment?.rerun_supported === false;
  if (serverCapDisabled) {
    return {
      isTerminal: true,
      eligible: false,
      reason:
        experiment?.rerun_disabled_reason ||
        CLASSIC_RERUN_MESSAGES.capabilityUnavailable,
    };
  }
  const explicitIneligible =
    experiment?.can_rerun === false ||
    experiment?.rerun_eligible === false ||
    experiment?.is_rerunnable === false;
  if (explicitIneligible) {
    return {
      isTerminal: true,
      eligible: false,
      reason:
        experiment?.rerun_disabled_reason ||
        experiment?.rerun_ineligible_reason ||
        CLASSIC_RERUN_MESSAGES.ineligible,
    };
  }
  const expType = String(
    experiment?.experiment_type ||
      experiment?.origin_type ||
      experiment?.source ||
      "",
  ).toLowerCase();
  if (experiment?.is_external === true || NON_RERUNNABLE_TYPES.has(expType)) {
    return {
      isTerminal: true,
      eligible: false,
      reason:
        experiment?.rerun_disabled_reason || CLASSIC_RERUN_MESSAGES.externalRun,
    };
  }
  const hasExplicitZeroTargets =
    typeof experiment?.models_count === "number" &&
    typeof experiment?.eval_templates_count === "number" &&
    experiment.models_count === 0 &&
    experiment.eval_templates_count === 0 &&
    (experiment?.agents_count === undefined || experiment.agents_count === 0);
  if (hasExplicitZeroTargets) {
    return {
      isTerminal: true,
      eligible: false,
      reason:
        experiment?.rerun_disabled_reason ||
        CLASSIC_RERUN_MESSAGES.noRunnableConfig,
    };
  }
  return {
    isTerminal: true,
    eligible: true,
    reason: CLASSIC_RERUN_MESSAGES.enabled,
  };
}

const IneligibleExperimentRerunAction = ({ reason }) => (
  <Box
    sx={{
      display: "flex",
      alignItems: "center",
      justifyContent: "center",
      height: "100%",
      width: "100%",
      gap: 1,
    }}
    onClick={(e) => e.stopPropagation()}
  >
    <CustomTooltip
      size="small"
      type="black"
      arrow={true}
      show={true}
      title={reason || CLASSIC_RERUN_MESSAGES.ineligible}
    >
      <span>
        <IconButton
          size="small"
          sx={{
            border: "1px solid",
            borderColor: "text.disabled",
            backgroundColor: "transparent",
            p: 0,
          }}
          aria-label="Rerun Experiment"
          data-testid="classic-experiment-rerun"
          onClick={() => {}}
          disabled
        >
          <SvgColor
            sx={{ width: 20, height: 20 }}
            src="/assets/icons/navbar/ic_refresh.svg"
          />
        </IconButton>
      </span>
    </CustomTooltip>
  </Box>
);

IneligibleExperimentRerunAction.propTypes = {
  reason: PropTypes.string,
};

const ExperimentActions = ({ experimentId, status, onRefresh }) => {
  const normalizedStatus = status?.toLowerCase();
  const { stopExperiment, isStoppingExperiment } = useStopExperiment(
    experimentId,
    onRefresh,
  );
  const { reRunExperiment, isReRunningExperiment } = useReRunExperiment(
    [experimentId],
    false,
    onRefresh,
  );
  const role = useContext(AuthContext)?.role;
  const canRunExp = role
    ? Boolean(RolePermission.PROTOTYPING[PERMISSIONS.RUN_EXP][role])
    : true;
  const experiment = useContext(ClassicExperimentRowContext);
  const rerunCheck = getClassicRerunEligibility(
    experiment || { id: experimentId, status },
    { canRunExp },
  );
  if (
    !isReRunningExperiment &&
    rerunCheck.isTerminal &&
    canRunExp &&
    !rerunCheck.eligible
  ) {
    return <IneligibleExperimentRerunAction reason={rerunCheck.reason} />;
  }

  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        height: "100%",
        width: "100%",
        gap: 1,
      }}
      onClick={(e) => e.stopPropagation()}
    >
      <ShowComponent
        condition={
          !isReRunningExperiment &&
          COMPLETED_STATUSES.includes(normalizedStatus)
        }
      >
        <CustomTooltip
          size="small"
          type="black"
          arrow={true}
          show={true}
          title={
            canRunExp
              ? "Rerun Experiment"
              : "Viewers can't rerun experiments. Ask a workspace admin for Member access."
          }
        >
          <span>
            <IconButton
              size="small"
              sx={{
                border: "1px solid",
                borderColor:
                  isReRunningExperiment || !canRunExp
                    ? "text.disabled"
                    : "divider",
                backgroundColor: "transparent",
                p: 0,
              }}
              aria-label="Rerun Experiment"
              data-testid="classic-experiment-rerun"
              onClick={() => reRunExperiment()}
              disabled={isReRunningExperiment || !canRunExp}
            >
              <SvgColor
                sx={{ width: 18, height: 18 }}
                src="/assets/icons/navbar/ic_evaluate.svg"
              />
            </IconButton>
          </span>
        </CustomTooltip>
      </ShowComponent>

      <ShowComponent condition={RUNNING_STATUSES.includes(normalizedStatus)}>
        <CustomTooltip
          size="small"
          type="black"
          arrow={true}
          show={true}
          title={
            !canRunExp
              ? "Viewers can't stop experiments. Ask a workspace admin for Member access."
              : normalizedStatus === "notstarted"
                ? "Experiment has not started yet"
                : "Stop Experiment"
          }
        >
          <span>
            <IconButton
              size="small"
              sx={{
                border: "1px solid",
                borderColor: isStoppingExperiment
                  ? "border.hover"
                  : "border.default",
                backgroundColor: "transparent",
                p: 0,
              }}
              aria-label="Stop Experiment"
              data-testid="classic-experiment-stop"
              onClick={() => stopExperiment()}
              disabled={
                isStoppingExperiment ||
                normalizedStatus === "notstarted" ||
                !canRunExp
              }
            >
              <SvgColor
                sx={{ width: 18, height: 18, color: "error.main" }}
                src="/assets/icons/ic_stop.svg"
              />
            </IconButton>
          </span>
        </CustomTooltip>
      </ShowComponent>
    </Box>
  );
};

ExperimentActions.propTypes = {
  experimentId: PropTypes.string,
  status: PropTypes.string,
  onRefresh: PropTypes.func,
};

// ── Refresh interval for running experiments ─────────────────────────
export const REFRESH_STATUSES = new Set(["Running", "NotStarted", "Queued"]);
export const PAGE_SIZE = 20;

// The page a list row opens (its own module, so a runs-view cell can link to
// it without loading this table).
export { classicExperimentPath } from "./classicExperimentPath";

// ── Columns (TanStack format → DataTable) ────────────────────────────
export function useClassicExperimentColumns(refetch) {
  return useMemo(
    () => [
      {
        id: "name",
        accessorKey: "name",
        header: "Experiment Name",
        meta: { flex: 1.5 },
        minSize: 200,
      },
      {
        id: "status",
        accessorKey: "status",
        header: "Status",
        size: 140,
        enableSorting: false,
        cell: ({ getValue }) => <StatusChip status={getValue()} />,
      },
      {
        id: "models_count",
        accessorKey: "models_count",
        header: "Models",
        size: 100,
        enableSorting: false,
        cell: ({ getValue }) => (
          <Box sx={{ textAlign: "center", width: "100%" }}>
            {getValue() ?? 0}
          </Box>
        ),
      },
      {
        id: "eval_templates_count",
        accessorKey: "eval_templates_count",
        header: "Evals",
        size: 100,
        enableSorting: false,
        cell: ({ getValue }) => (
          <Box sx={{ textAlign: "center", width: "100%" }}>
            {getValue() ?? 0}
          </Box>
        ),
      },
      {
        id: "actions",
        header: "Actions",
        size: 100,
        enableSorting: false,
        cell: ({ row }) => (
          <ClassicExperimentRowContext.Provider value={row.original}>
          <ExperimentActions
            experimentId={row.original.id}
            status={row.original.status}
            onRefresh={refetch}
          />
          </ClassicExperimentRowContext.Provider>
        ),
      },
      {
        id: "created_at",
        accessorKey: "created_at",
        header: "Created At",
        size: 170,
        cell: ({ getValue }) => {
          const v = getValue();
          if (!v) return "";
          try {
            return format(new Date(v), "MM-dd-yyyy, HH:mm");
          } catch {
            return v;
          }
        },
      },
    ],
    [refetch],
  );
}
