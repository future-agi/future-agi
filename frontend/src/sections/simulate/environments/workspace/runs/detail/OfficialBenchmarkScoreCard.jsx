import { useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  ButtonBase,
  Collapse,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import GraderDeterminismCallout from "../../../benchmarks/GraderDeterminismCallout";
import {
  BENCHMARK_COPY,
  graderLabelOf,
  resolveMetricLabel,
  subsetNoticeOf,
} from "../../../benchmarks/benchmarkCopy";

const formatFractionPercent = (score) => `${Math.round(score * 1000) / 10}%`;

/**
 * @typedef {object} OfficialBenchmarkScoreCardProps
 * @property {object | null} [officialScore]
 * @property {object | null} [release]
 * @property {boolean} [defaultExpanded]
 * @property {import("@mui/material/styles").SxProps<import("@mui/material/styles").Theme>} [sx]
 */

/**
 * Compact, collapsible "Official score" card for public benchmark runs (T26).
 * Collapsed to a single scannable header bar by default; expands on click to
 * show full metrics, grader details, subset notice, and NL-judge pinning.
 *
 * @param {OfficialBenchmarkScoreCardProps} props
 */
export default function OfficialBenchmarkScoreCard({
  officialScore,
  release = null,
  defaultExpanded = false,
  sx,
}) {
  const [expanded, setExpanded] = useState(defaultExpanded);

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

  const benchmarkLine = [
    officialScore.benchmarkName,
    officialScore.upstreamRevision,
  ]
    .filter(Boolean)
    .join(" · ");

  const metricLabel = resolveMetricLabel(
    officialScore.repeats,
    officialScore.metricName,
  );

  const resolvedGraderLabel = graderLabelOf(
    officialScore.graderKind,
    officialScore.graderLabel,
  );

  const determinism = officialScore.determinism || release?.determinism || null;
  const deterministicChecks =
    officialScore.deterministicChecks || release?.deterministicChecks || [];
  const llmJudgedChecks =
    officialScore.llmJudgedChecks || release?.llmJudgedChecks || [];
  const determinismNote =
    officialScore.determinismNote || release?.determinismNote || null;
  const nonDeterministicPinning =
    officialScore.nonDeterministicPinning ||
    release?.nonDeterministicPinning ||
    null;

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
    <Box
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        bgcolor: "background.paper",
        overflow: "hidden",
        ...sx,
      }}
    >
      <ButtonBase
        type="button"
        onClick={() => setExpanded((prev) => !prev)}
        aria-expanded={expanded}
        aria-label={
          expanded
            ? "Collapse official score details"
            : "Expand official score details"
        }
        sx={{
          width: "100%",
          textAlign: "left",
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 1.5,
          px: 2,
          py: 1.25,
          transition: "background-color 120ms ease",
          "&:hover": { bgcolor: "action.hover" },
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "primary.main",
            outlineOffset: -2,
          },
        }}
      >
        <Stack
          direction="row"
          spacing={1}
          alignItems="center"
          flexWrap="wrap"
          useFlexGap
          sx={{ minWidth: 0 }}
        >
          <Typography
            component="span"
            sx={{ typography: "s1", fontWeight: 500, color: "text.primary" }}
          >
            {BENCHMARK_COPY.officialScoreTitle}
          </Typography>
          {officialScore.releaseId && (
            <Typography
              component="span"
              sx={{ typography: "code_sm", color: "text.tertiary" }}
            >
              {officialScore.releaseId}
            </Typography>
          )}
          {benchmarkLine && (
            <Typography
              component="span"
              sx={{ typography: "s3", color: "text.secondary" }}
            >
              {benchmarkLine}
            </Typography>
          )}
          {isPartial && <StatusBadge status="partial" size="sm" />}
        </Stack>

        <Stack
          direction="row"
          spacing={1}
          alignItems="center"
          sx={{ flexShrink: 0 }}
        >
          {!expanded && (
            <Stack
              direction="row"
              spacing={0.75}
              alignItems="center"
              sx={{ fontVariantNumeric: "tabular-nums" }}
            >
              {isPartialWithheld ? (
                <Typography
                  component="span"
                  sx={{
                    typography: "s2",
                    fontWeight: 500,
                    color: "text.secondary",
                  }}
                >
                  Score withheld
                </Typography>
              ) : isUngraded ? (
                <Typography
                  component="span"
                  sx={{
                    typography: "s2",
                    fontWeight: 500,
                    color: "text.secondary",
                  }}
                >
                  Pending
                </Typography>
              ) : (
                <>
                  <Typography
                    component="span"
                    sx={{
                      typography: "s2",
                      fontWeight: 600,
                      color: "text.primary",
                    }}
                  >
                    {formatFractionPercent(officialScore.score)}
                  </Typography>
                  {officialScore.passed != null &&
                    officialScore.total != null && (
                      <Typography
                        component="span"
                        sx={{ typography: "s3", color: "text.secondary" }}
                      >
                        {`· ${officialScore.passed}/${officialScore.total} tasks`}
                      </Typography>
                    )}
                  {metricLabel && metricLabel !== "—" && (
                    <Typography
                      component="span"
                      sx={{ typography: "s3", color: "text.secondary" }}
                    >
                      {`· ${metricLabel}`}
                    </Typography>
                  )}
                </>
              )}
            </Stack>
          )}
          <Iconify
            icon={
              expanded
                ? "solar:alt-arrow-up-linear"
                : "solar:alt-arrow-down-linear"
            }
            width={14}
            sx={{ color: "text.secondary", flexShrink: 0 }}
          />
        </Stack>
      </ButtonBase>

      <Collapse in={expanded} unmountOnExit>
        <Stack
          spacing={1.25}
          sx={{
            px: 2,
            py: 1.5,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <Stack
            direction={{ xs: "column", sm: "row" }}
            spacing={3}
            alignItems={{ sm: "baseline" }}
            flexWrap="wrap"
            useFlexGap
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
                {metricLabel}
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
                      : officialScore.repeats != null
                        ? `${officialScore.repeats} repeat${officialScore.repeats === 1 ? "" : "s"}`
                        : null}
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
              icon={<Iconify icon="solar:danger-triangle-linear" width={14} />}
              sx={{ py: 0.5 }}
            >
              {subsetLine}
            </Alert>
          )}

          <GraderDeterminismCallout
            determinism={determinism}
            deterministicChecks={deterministicChecks}
            llmJudgedChecks={llmJudgedChecks}
            determinismNote={determinismNote}
            pinning={nonDeterministicPinning}
            repeats={officialScore.repeats ?? release?.repeats}
          />

          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            {officialScore.note || BENCHMARK_COPY.officialScoreNote}
          </Typography>
        </Stack>
      </Collapse>
    </Box>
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
    determinism: PropTypes.string,
    deterministicChecks: PropTypes.arrayOf(PropTypes.string),
    llmJudgedChecks: PropTypes.arrayOf(PropTypes.string),
    determinismNote: PropTypes.string,
    nonDeterministicPinning: PropTypes.object,
  }),
  release: PropTypes.object,
  defaultExpanded: PropTypes.bool,
  sx: PropTypes.object,
};
