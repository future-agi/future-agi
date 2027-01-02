import PropTypes from "prop-types";
import { Box } from "@mui/material";
import CustomTooltip from "src/components/tooltip";
import StatusBadge from "src/components/status-badge/StatusBadge";
import {
  STATUS_META,
  ENV_STATUS,
  STALE_BUILD_TOOLTIP,
} from "../myEnvironments.constants";

// Statuses this area uses that the shared status map doesn't name yet.
const ROLE_FALLBACK = {
  ready: "success",
  finalizing: "info",
  cancelling: "neutral",
};

// Design system: renders through the shared StatusBadge and the one status map,
// so an environment's status looks like every other status in the product.
export default function StatusPill({
  status,
  progress,
  awaitingApproval,
  designing,
  adapting,
  staleBuild = false,
}) {
  if (awaitingApproval && status === ENV_STATUS.BUILDING) {
    return (
      <StatusBadge
        status="needs_review"
        label="Awaiting approval"
        role="warning"
      />
    );
  }
  const meta = STATUS_META[status] || STATUS_META.not_run;
  const detail =
    staleBuild && status === ENV_STATUS.FAILED
      ? STALE_BUILD_TOOLTIP
      : status === ENV_STATUS.BUILDING && progress
        ? `${progress.done}/${progress.total} steps`
        : "";
  return (
    <CustomTooltip show={!!detail} arrow size="small" title={detail}>
      <Box component="span" sx={{ display: "inline-flex" }}>
        <StatusBadge
          status={status}
          label={
            adapting && status === ENV_STATUS.BUILDING
              ? "Adapting"
              : designing && status === ENV_STATUS.BUILDING
                ? STATUS_META.designing.label
                : meta.label
          }
          role={ROLE_FALLBACK[status]}
        />
      </Box>
    </CustomTooltip>
  );
}

StatusPill.propTypes = {
  status: PropTypes.string,
  awaitingApproval: PropTypes.bool,
  designing: PropTypes.bool,
  adapting: PropTypes.bool,
  staleBuild: PropTypes.bool,
  progress: PropTypes.shape({
    done: PropTypes.number,
    total: PropTypes.number,
  }),
};
