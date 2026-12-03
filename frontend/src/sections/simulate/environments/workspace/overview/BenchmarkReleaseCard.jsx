import PropTypes from "prop-types";
import { Alert, Box, Chip, Stack, Typography } from "@mui/material";
import SectionCard from "../../components/SectionCard";
import {
  BENCHMARK_COPY,
  formatRepeatsMetric,
  lockedParitySummaryOf,
  splitsSummaryOf,
  subsetNoticeOf,
} from "../../benchmarks/benchmarkCopy";
import GraderDeterminismCallout from "../../benchmarks/GraderDeterminismCallout";

function ReleaseFactRow({ label, children }) {
  return (
    <Stack
      direction="row"
      spacing={2}
      sx={{
        px: 1.5,
        py: 0.875,
        borderTop: "1px solid",
        borderColor: "divider",
        "&:first-of-type": { borderTop: 0 },
      }}
    >
      <Typography
        sx={{
          typography: "s2",
          color: "text.tertiary",
          width: 140,
          flexShrink: 0,
        }}
      >
        {label}
      </Typography>
      <Box
        sx={{ typography: "s2", color: "text.primary", minWidth: 0, flex: 1 }}
      >
        {children}
      </Box>
    </Stack>
  );
}
ReleaseFactRow.propTypes = {
  label: PropTypes.node.isRequired,
  children: PropTypes.node,
};

/**
 * Locked public benchmark release summary on the Overview tab (Screen 8).
 * Surfaces the frozen benchmark metadata and explicit RL availability state:
 * for test-only benchmarks, displays "Test-only" and "Scores agents, never
 * trains them." with no RL training action. Note: the "Locked" badge is pinned
 * once in WorkspaceHeader and intentionally not repeated here.
 */
export default function BenchmarkReleaseCard({ release }) {
  if (!release) return null;

  const subsetLine = subsetNoticeOf({
    isSubset: release.isSubset,
    subsetLabel: release.subsetLabel,
  });
  const isTestOnly = release.testOnly || !release.rlAllowed;

  return (
    <SectionCard
      title={release.benchmarkName || "Benchmark release"}
      subtitle="Public benchmark release · scored by its own grader"
      sx={{ mb: 3 }}
    >
      <Box>
        {release.releaseId && (
          <ReleaseFactRow label="Release ID">
            <Box
              component="span"
              sx={{ fontFamily: "ui-monospace, Menlo, monospace" }}
            >
              {release.releaseId}
            </Box>
          </ReleaseFactRow>
        )}

        {release.upstream && (
          <ReleaseFactRow label="Upstream">
            {release.upstreamRevision
              ? `${release.upstream} @ ${release.upstreamRevision}`
              : release.upstream}
          </ReleaseFactRow>
        )}

        {release.graderLabel && (
          <ReleaseFactRow label="Grader">{release.graderLabel}</ReleaseFactRow>
        )}

        {(release.determinism === "pinned_nondeterministic" ||
          release.nonDeterministicPinning) && (
          <ReleaseFactRow label="Determinism">
            <GraderDeterminismCallout
              determinism={release.determinism}
              deterministicChecks={release.deterministicChecks}
              llmJudgedChecks={release.llmJudgedChecks}
              determinismNote={release.determinismNote}
              pinning={release.nonDeterministicPinning}
              repeats={release.repeats}
            />
          </ReleaseFactRow>
        )}

        <ReleaseFactRow label="Repeats">
          {formatRepeatsMetric(release.repeats, release.metricName)}
        </ReleaseFactRow>

        {release.license && (
          <ReleaseFactRow label="License">{release.license}</ReleaseFactRow>
        )}

        {subsetLine && (
          <ReleaseFactRow label="Tasks">
            <Alert
              severity="warning"
              variant="outlined"
              sx={{ py: 0.25, px: 1 }}
            >
              {subsetLine}
            </Alert>
          </ReleaseFactRow>
        )}

        {release.parity && (
          <ReleaseFactRow label="Score parity">
            <Box
              component="span"
              sx={{ color: "status.success.fg", fontWeight: 500 }}
            >
              {lockedParitySummaryOf(release.parity)}
            </Box>
          </ReleaseFactRow>
        )}

        <ReleaseFactRow label="RL training">
          {isTestOnly ? (
            <Stack
              direction="row"
              alignItems="center"
              spacing={1}
              flexWrap="wrap"
              useFlexGap
            >
              <Chip
                size="small"
                variant="outlined"
                label={BENCHMARK_COPY.testOnlyLabel}
              />
              <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                {release.rlMessage || BENCHMARK_COPY.testOnlyMessage}
              </Typography>
            </Stack>
          ) : (
            <Stack
              direction="row"
              alignItems="center"
              spacing={1}
              flexWrap="wrap"
              useFlexGap
            >
              <span>{splitsSummaryOf(release.splits, false)}</span>
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                {release.rlMessage || "Train split available for RL training."}
              </Typography>
            </Stack>
          )}
        </ReleaseFactRow>
      </Box>
    </SectionCard>
  );
}

BenchmarkReleaseCard.propTypes = {
  release: PropTypes.shape({
    isLocked: PropTypes.bool,
    benchmarkName: PropTypes.string,
    releaseId: PropTypes.string,
    upstream: PropTypes.string,
    upstreamRevision: PropTypes.string,
    graderLabel: PropTypes.string,
    determinism: PropTypes.string,
    deterministicChecks: PropTypes.arrayOf(PropTypes.string),
    llmJudgedChecks: PropTypes.arrayOf(PropTypes.string),
    determinismNote: PropTypes.string,
    nonDeterministicPinning: PropTypes.object,
    metricName: PropTypes.string,
    repeats: PropTypes.number,
    license: PropTypes.string,
    isSubset: PropTypes.bool,
    subsetLabel: PropTypes.string,
    splits: PropTypes.shape({
      train: PropTypes.number,
      test: PropTypes.number,
    }),
    testOnly: PropTypes.bool,
    rlAllowed: PropTypes.bool,
    rlMessage: PropTypes.string,
    parity: PropTypes.object,
  }),
};
