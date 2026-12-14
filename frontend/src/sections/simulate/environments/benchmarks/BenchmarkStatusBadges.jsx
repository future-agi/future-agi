import PropTypes from "prop-types";
import { Box, Stack } from "@mui/material";
import StatusBadge from "src/components/status-badge/StatusBadge";
import { BENCHMARK_COPY, benchmarkJobStatusLabelOf } from "./benchmarkCopy";

// Statuses in the import-benchmark flow and on a locked release, drawn by the
// shared StatusBadge so they look like every other status in the product
// (tinted badge, coloured dot, pulsing while work is in progress) instead of
// grey outlined chips or coloured text.

// A benchmark job's stage → the shared status map's key (for the dot's shape)
// and, where the map's colour doesn't fit, a role.
const JOB_STATUS_BADGE = {
  received: { status: "queued" },
  queued: { status: "queued" },
  admitted: { status: "queued" },
  provisioning: { status: "booting" },
  running: { status: "running" },
  finalizing: { status: "in_progress" },
  cleaning_up: { status: "in_progress" },
  retry_wait: { status: "in_progress", role: "warning" },
  completed: { status: "success" },
  failed: { status: "failed" },
  canceled: { status: "canceled" },
  parked: { status: "parked" },
};

export function BenchmarkJobStatusBadge({ status }) {
  const label = benchmarkJobStatusLabelOf(status);
  if (!label) return null;
  const badge = JOB_STATUS_BADGE[status] || { status: "in_progress" };
  return (
    <StatusBadge
      status={badge.status}
      role={badge.role}
      label={label}
      variant="badge"
      size="sm"
      data-testid="benchmark-job-status"
    />
  );
}
BenchmarkJobStatusBadge.propTypes = { status: PropTypes.string };

// "Matched" / "Not matched" as a status, with the counts beside it as plain
// text so the colour carries the verdict and the sentence carries the detail.
export function ParityResult({ isMatched, detail }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1}
      flexWrap="wrap"
      useFlexGap
    >
      <StatusBadge
        role={isMatched ? "success" : "danger"}
        label={isMatched ? "Matched" : "Not matched"}
        variant="badge"
        size="sm"
      />
      {detail && (
        <Box
          component="span"
          sx={{ typography: "s2", color: "text.secondary", minWidth: 0 }}
        >
          {detail}
        </Box>
      )}
    </Stack>
  );
}
ParityResult.propTypes = {
  isMatched: PropTypes.bool,
  detail: PropTypes.node,
};

// Not a pass/fail state but a property of the release (scores agents, never
// trains them), so a quiet neutral badge without a dot.
export function TestOnlyBadge() {
  return (
    <StatusBadge
      role="neutral"
      label={BENCHMARK_COPY.testOnlyLabel}
      variant="badge"
      size="sm"
      dot={false}
    />
  );
}
