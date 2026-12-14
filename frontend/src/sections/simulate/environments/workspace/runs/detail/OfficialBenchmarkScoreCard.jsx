import PropTypes from "prop-types";
import { Alert, Box, Chip, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import SectionCard from "../../../components/SectionCard";
import {
  BENCHMARK_COPY,
  formatRepeatsMetric,
  graderLabelOf,
  subsetNoticeOf,
} from "../../../benchmarks/benchmarkCopy";

const formatFractionPercent = (score) => `${Math.round(score * 1000) / 10}%`;

/**
 * Dedicated "Official score" card for public benchmark runs (T26).
 * Keeps the benchmark's own grader score unmistakably separate from Future AGI
 * evaluations on the Run page, and honestly surfaces ungraded / partial states.
 */
export default function OfficialBenchmarkScoreCard({ officialScore, sx }) {
  if (!officialScore) return null;

  const isPartialWithheld =
    officialScore.gradingStatus === "partial" && officialScore.score == null;
  const isUngraded =
    !isPartialWithheld &&
    (officialScore.gradingStatus === "ungraded" || officialScore.score == null);
  const isPartial = officialScore.gradingStatus === "partial";

  const subsetLine = subsetNoticeOf({
    isSubset: officialScore.isSubset,
    subsetLabel: officialScore.subsetLabel,
    count: officialScore.total,
  });

  const subtitleParts = [
    officialScore.benchmarkName,
    officialScore.upstreamRevision && `@ ${officialScore.upstreamRevision}`,
  ].filter(Boolean);

  const resolvedGraderLabel = graderLabelOf(
    officialScore.graderKind,
    officialScore.graderLabel,
  );

  const partialDetailParts = [
    officialScore.gradedTasks != null &&
      officialScore.total != null &&
      `${officialScore.gradedTasks} of ${officialScore.total} tasks graded`,
    officialScore.excludedTasks > 0 &&
      `${officialScore.excludedTasks} task${officialScore.excludedTasks === 1 ? "" : "s"} excluded`,
    officialScore.erroredTrials > 0 &&
      `${officialScore.erroredTrials} errored trial${officialScore.erroredTrials === 1 ? "" : "s"}`,
    officialScore.ungradedTrials > 0 &&
      `${officialScore.ungradedTrials} ungraded trial${officialScore.ungradedTrials === 1 ? "" : "s"}`,
  ].filter(Boolean);

  return (
    <SectionCard
      title={
        <Stack direction="row" spacing={1} alignItems="center" flexWrap="wrap">
          <span>{BENCHMARK_COPY.officialScoreTitle}</span>
          {officialScore.releaseId && (
            <Chip
              size="small"
              variant="outlined"
              label={officialScore.releaseId}
              sx={{ fontFamily: "ui-monospace, Menlo, monospace" }}
            />
          )}
          {isPartial && (
            <Chip
              size="small"
              color="warning"
              variant="outlined"
              label="Partial"
            />
          )}
        </Stack>
      }
      subtitle={subtitleParts.join(" · ")}
      sx={sx}
    >
      <Stack spacing={1.5} sx={{ p: 2 }}>
        <Stack
          direction={{ xs: "column", sm: "row" }}
          spacing={3}
          alignItems={{ sm: "baseline" }}
          flexWrap="wrap"
        >
          <Box>
            <Typography
              sx={{
                typography: "m1",
                fontWeight: 600,
                fontVariantNumeric: "tabular-nums",
                color:
                  isUngraded || isPartialWithheld
                    ? "text.secondary"
                    : "text.primary",
              }}
            >
              {isPartialWithheld
                ? "Score withheld (partial)"
                : isUngraded
                  ? "Pending benchmark grader"
                  : formatFractionPercent(officialScore.score)}
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              {formatRepeatsMetric(
                officialScore.repeats,
                officialScore.metricName,
              )}
            </Typography>
          </Box>

          {!isUngraded &&
            officialScore.passed != null &&
            officialScore.total != null && (
              <Box>
                <Typography
                  sx={{
                    typography: "s1",
                    fontWeight: 600,
                    fontVariantNumeric: "tabular-nums",
                  }}
                >
                  {`${officialScore.passed} / ${officialScore.total} tasks passed`}
                </Typography>
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  {isPartial && partialDetailParts.length > 0
                    ? partialDetailParts.join(" · ")
                    : `${officialScore.repeats} repeat${officialScore.repeats === 1 ? "" : "s"}`}
                </Typography>
              </Box>
            )}

          {resolvedGraderLabel && (
            <Box>
              <Typography sx={{ typography: "s2", fontWeight: 500 }}>
                {resolvedGraderLabel}
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                Benchmark grader
              </Typography>
            </Box>
          )}
        </Stack>

        {subsetLine && (
          <Alert
            severity="warning"
            variant="outlined"
            icon={<Iconify icon="solar:danger-triangle-linear" width={16} />}
          >
            {subsetLine}
          </Alert>
        )}

        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {officialScore.note || BENCHMARK_COPY.officialScoreNote}
        </Typography>
      </Stack>
    </SectionCard>
  );
}

OfficialBenchmarkScoreCard.propTypes = {
  officialScore: PropTypes.shape({
    benchmarkName: PropTypes.string,
    releaseId: PropTypes.string,
    upstreamRevision: PropTypes.string,
    graderKind: PropTypes.string,
    graderLabel: PropTypes.string,
    metricName: PropTypes.string,
    repeats: PropTypes.number,
    score: PropTypes.number,
    passed: PropTypes.number,
    total: PropTypes.number,
    gradedTasks: PropTypes.number,
    excludedTasks: PropTypes.number,
    erroredTrials: PropTypes.number,
    ungradedTrials: PropTypes.number,
    gradingStatus: PropTypes.string,
    isSubset: PropTypes.bool,
    subsetLabel: PropTypes.string,
    note: PropTypes.string,
  }),
  sx: PropTypes.object,
};
