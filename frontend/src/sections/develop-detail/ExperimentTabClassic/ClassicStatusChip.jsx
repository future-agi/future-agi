import { keyframes } from "@mui/material";
import PropTypes from "prop-types";
import SvgColor from "src/components/svg-color";
import StatusBadge from "src/components/status-badge/StatusBadge";
import { EXECUTION_STATUS_ROLE } from "src/sections/common/simulation/constants/statusStyles";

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
