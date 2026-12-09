import PropTypes from "prop-types";
import { Box, Button, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import ViewerLock from "../../components/ViewerLock";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import { BENCHMARK_COPY } from "../../benchmarks/benchmarkCopy";
import { historyCard } from "./historyCard";

/**
 * Screen 7: Single upstream benchmark update row in Versions / History.
 * Shows the newer upstream revision, "Not comparable" badge, explanation that
 * importing creates a new locked release while old scores stay, and the
 * "Import new release" action button.
 */
export default function UpstreamUpdateRow({ upstreamUpdate, onImport }) {
  const { canEdit } = useSimulationAccess();
  if (!upstreamUpdate?.available) return null;

  const revisionLine =
    upstreamUpdate.currentRevision && upstreamUpdate.upstreamRevision
      ? `${upstreamUpdate.currentRevision} → ${upstreamUpdate.upstreamRevision}`
      : upstreamUpdate.upstreamRevision || "New upstream revision";

  return (
    <Box
      data-testid="benchmark-upstream-update-row"
      sx={{
        ...historyCard,
        bgcolor: "background.paper",
        px: 2.5,
        py: 1.75,
      }}
    >
      <Stack
        direction={{ xs: "column", sm: "row" }}
        alignItems={{ sm: "center" }}
        justifyContent="space-between"
        spacing={1.5}
      >
        <Box minWidth={0} flex={1}>
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            flexWrap="wrap"
            useFlexGap
          >
            <Typography sx={{ typography: "s1", fontWeight: 600 }}>
              Upstream update available
            </Typography>
            <Typography
              component="span"
              sx={{
                typography: "s2",
                fontFamily: "ui-monospace, Menlo, monospace",
                color: "text.secondary",
              }}
            >
              {revisionLine}
            </Typography>
            {upstreamUpdate.notComparable && (
              <StatusBadge
                status={upstreamUpdate.notComparableLabel}
                label={upstreamUpdate.notComparableLabel || "Not comparable"}
                role="warning"
                variant="badge"
                size="sm"
                dot={false}
              />
            )}
          </Stack>
          <Typography
            sx={{ typography: "s3", color: "text.subtitle", mt: 0.5 }}
          >
            {upstreamUpdate.summary || BENCHMARK_COPY.upstreamUpdateSummary}
          </Typography>
        </Box>

        <ViewerLock locked={!canEdit} title={BENCHMARK_COPY.viewerImport}>
          <Button
            size="small"
            variant="outlined"
            disabled={!canEdit}
            startIcon={<Iconify icon="solar:import-linear" width={14} />}
            onClick={onImport}
            sx={{
              flexShrink: 0,
              color: "text.primary",
              borderColor: "divider",
            }}
          >
            {upstreamUpdate.actionLabel || "Import new release"}
          </Button>
        </ViewerLock>
      </Stack>
    </Box>
  );
}

UpstreamUpdateRow.propTypes = {
  upstreamUpdate: PropTypes.shape({
    available: PropTypes.bool,
    benchmarkId: PropTypes.string,
    currentRevision: PropTypes.string,
    upstreamRevision: PropTypes.string,
    releaseId: PropTypes.string,
    notComparable: PropTypes.bool,
    notComparableLabel: PropTypes.string,
    actionLabel: PropTypes.string,
    summary: PropTypes.string,
  }),
  onImport: PropTypes.func.isRequired,
};
