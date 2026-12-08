import PropTypes from "prop-types";
import { Alert, Box, Button, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import SectionCard from "../../components/SectionCard";
import ViewerLock from "../../components/ViewerLock";
import { WORKSPACE_COPY } from "../workspace.constants";
import {
  BENCHMARK_COPY,
  formatRepeatsMetric,
  graderLabelOf,
  lockedParityDetailOf,
  splitCountsOf,
  subsetNoticeOf,
  verificationModeLabelOf,
} from "../../benchmarks/benchmarkCopy";
import {
  ParityResult,
  TestOnlyBadge,
} from "../../benchmarks/BenchmarkStatusBadges";
import GraderDeterminismCallout from "../../benchmarks/GraderDeterminismCallout";
import VerificationModeValue from "../../benchmarks/VerificationModeValue";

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
export default function BenchmarkReleaseCard({
  release,
  onUseWithMyAgent,
  canEdit = true,
  actionLabel = "Use with my agent",
}) {
  if (!release) return null;

  const subsetLine = subsetNoticeOf({
    isSubset: release.isSubset,
    subsetLabel: release.subsetLabel,
  });
  const isTestOnly = release.testOnly || !release.rlAllowed;
  const splitCounts = splitCountsOf(release.splits);
  const verificationLabel = verificationModeLabelOf(
    release.parity?.verificationMode,
  );
  const verificationRuntime =
    release.worldRuntime ?? release.parity?.worldRuntime ?? null;
  const resolvedGraderLabel = graderLabelOf(
    release.graderKind,
    release.graderLabel,
  );

  const tasksSummary = subsetLine
    ? null
    : splitCounts ||
      (release.upstreamTotalTasks != null
        ? `${release.upstreamTotalTasks} tasks`
        : null);

  const useWithAgentAction =
    release.isLocked && onUseWithMyAgent ? (
      <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.create}>
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={!canEdit}
          onClick={onUseWithMyAgent}
          endIcon={<Iconify icon="solar:arrow-right-linear" width={14} />}
          sx={{ whiteSpace: "nowrap", flexShrink: 0 }}
        >
          {actionLabel}
        </Button>
      </ViewerLock>
    ) : null;

  return (
    <SectionCard
      title={release.benchmarkName || "Benchmark release"}
      subtitle="Public benchmark release · scored by its own grader"
      action={useWithAgentAction}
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

        {resolvedGraderLabel && (
          <ReleaseFactRow label="Grader">{resolvedGraderLabel}</ReleaseFactRow>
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

        {subsetLine ? (
          <ReleaseFactRow label="Tasks">
            <Alert
              severity="warning"
              variant="outlined"
              sx={{ py: 0.25, px: 1 }}
            >
              {subsetLine}
            </Alert>
          </ReleaseFactRow>
        ) : (
          tasksSummary && (
            <ReleaseFactRow label="Tasks">{tasksSummary}</ReleaseFactRow>
          )
        )}

        {release.parity && (
          <ReleaseFactRow label="Score parity">
            <ParityResult
              isMatched={release.parity.isMatched !== false}
              detail={lockedParityDetailOf(release.parity)}
            />
          </ReleaseFactRow>
        )}

        {verificationLabel && (
          <ReleaseFactRow label="Verification">
            <VerificationModeValue
              verificationMode={release.parity?.verificationMode}
              worldRuntime={verificationRuntime}
            />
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
              <TestOnlyBadge />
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
              {!tasksSummary && splitCounts && <span>{splitCounts}</span>}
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
    source: PropTypes.string,
    sourceMode: PropTypes.string,
    worldRuntime: PropTypes.string,
    category: PropTypes.string,
    runnerKind: PropTypes.string,
    benchmarkId: PropTypes.string,
    benchmarkName: PropTypes.string,
    releaseId: PropTypes.string,
    environmentReleaseId: PropTypes.string,
    environmentReleaseDigest: PropTypes.string,
    suiteReleaseId: PropTypes.string,
    suiteReleaseDigest: PropTypes.string,
    upstream: PropTypes.string,
    upstreamUrl: PropTypes.string,
    upstreamRevision: PropTypes.string,
    graderKind: PropTypes.string,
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
    upstreamTotalTasks: PropTypes.number,
    splits: PropTypes.shape({
      train: PropTypes.number,
      validation: PropTypes.number,
      test: PropTypes.number,
    }),
    testOnly: PropTypes.bool,
    rlAllowed: PropTypes.bool,
    rlMessage: PropTypes.string,
    frozenSummary: PropTypes.string,
    parity: PropTypes.shape({
      matched: PropTypes.number,
      total: PropTypes.number,
      isMatched: PropTypes.bool,
      knownFailures: PropTypes.number,
      knownFailureTask: PropTypes.string,
      knownFailureMatched: PropTypes.bool,
      referenceAgent: PropTypes.string,
      verificationMode: PropTypes.string,
      sourceMode: PropTypes.string,
      worldRuntime: PropTypes.string,
      fixtureDigest: PropTypes.string,
    }),
  }),
  onUseWithMyAgent: PropTypes.func,
  canEdit: PropTypes.bool,
  actionLabel: PropTypes.string,
};
