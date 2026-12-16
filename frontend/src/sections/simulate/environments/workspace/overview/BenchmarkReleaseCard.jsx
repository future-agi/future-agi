import PropTypes from "prop-types";
import { Alert, Box, Stack, Typography } from "@mui/material";
import SectionCard from "../../components/SectionCard";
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
import LicenseBadge, {
  HOSTABLE_CORPUS_LICENSES,
  formatBackedTaskCount,
} from "../../catalogue/LicenseBadge";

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

  const backedCountLabel =
    typeof release.backedTaskCount === "number" &&
    release.upstreamTotalTasks != null &&
    release.backedTaskCount < release.upstreamTotalTasks
      ? formatBackedTaskCount(release.backedTaskCount, release.upstreamTotalTasks)
      : null;

  const tasksSummary = subsetLine
    ? null
    : backedCountLabel ||
      splitCounts ||
      (release.upstreamTotalTasks != null
        ? `${release.upstreamTotalTasks} tasks`
        : null);

  const resolvedSpdx = release.licenseSpdx || release.license || "";
  const resolvedCommercialUse =
    typeof release.commercialUse === "boolean"
      ? release.commercialUse
      : HOSTABLE_CORPUS_LICENSES.has(resolvedSpdx);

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

        {resolvedSpdx && (
          <ReleaseFactRow label="License">
            <LicenseBadge
              spdx={resolvedSpdx}
              commercialUse={resolvedCommercialUse}
              attribution={release.attribution}
            />
          </ReleaseFactRow>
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
    licenseSpdx: PropTypes.string,
    commercialUse: PropTypes.bool,
    attribution: PropTypes.string,
    backedTaskCount: PropTypes.number,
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
};
