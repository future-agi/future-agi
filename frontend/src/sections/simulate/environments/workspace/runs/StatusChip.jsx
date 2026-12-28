import PropTypes from "prop-types";
import { Box, Tooltip } from "@mui/material";
import StatusBadge from "src/components/status-badge/StatusBadge";
import {
  STATUS_META,
  LIVE_STATUSES,
  PULSING_DOT_CLASS,
} from "./runs.constants";
import { STOP_CHIP_STATUSES } from "src/api/simulate-environments/runLifecycle";

// Statuses this area uses that the shared status map doesn't name yet.
const ROLE_FALLBACK = {
  inconclusive: "neutral",
  finished: "neutral",
  cancelling: "neutral",
};

// Stopped and Cancelled are grey like Completed, so they take a square dot:
// a run that ended on purpose reads differently from one that finished.
const SQUARE_DOT_STATUSES = new Set(["stopped", "cancelled"]);

function SquareDot() {
  return (
    <Box
      component="span"
      data-testid="square-dot"
      sx={{
        width: 6,
        height: 6,
        borderRadius: "1.5px",
        flexShrink: 0,
        bgcolor: "status.neutral.solid",
      }}
    />
  );
}

// Design system: every run status renders through the shared StatusBadge and
// the one status map (src/utils/runStatus.js), so it matches every other screen.
export default function StatusChip({ status, label, tip, attention }) {
  // A missing status reads as queued. A status this map doesn't know shows its
  // own name in grey, so it never passes for a run that is merely waiting.
  const known = status ? STATUS_META[status] : STATUS_META.queued;
  const meta = known || { role: "neutral" };
  const key = status === "finished" ? "completed" : (status ?? "queued");
  const badge = (
    <StatusBadge
      status={key}
      // Every status sits in a tinted box. The badge's own default draws grey
      // states as a bare dot, which left Completed, Queued and Cancelled
      // looking unlike Running or Failed in the same column.
      variant="badge"
      label={label ?? known?.label}
      icon={SQUARE_DOT_STATUSES.has(status) ? <SquareDot /> : undefined}
      role={
        // A finished run that left calls unfinished is not a clean finish.
        (attention && status === "finished" ? "warning" : undefined) ??
        ROLE_FALLBACK[status] ??
        (STOP_CHIP_STATUSES.has(status) || !known ? meta.role : undefined)
      }
      className={LIVE_STATUSES.includes(status) ? PULSING_DOT_CLASS : undefined}
    />
  );
  return tip ? (
    <Tooltip title={tip} arrow>
      <Box component="span" sx={{ display: "inline-flex" }}>
        {badge}
      </Box>
    </Tooltip>
  ) : (
    badge
  );
}

StatusChip.propTypes = {
  status: PropTypes.string,
  // Overrides the status's own label, for a caller whose vocabulary differs.
  label: PropTypes.string,
  tip: PropTypes.string,
  // Some of the run's calls did not finish: a finished run then reads amber.
  attention: PropTypes.bool,
};
