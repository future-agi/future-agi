import PropTypes from "prop-types";
import { Alert, Box, Chip, Stack, TextField, Typography } from "@mui/material";
import {
  BENCHMARK_COPY,
  formatRepeatsMetric,
  lockedParitySummaryOf,
  splitCountsOf,
  subsetNoticeOf,
  verificationModeLabelOf,
} from "./benchmarkCopy";
import GraderDeterminismCallout from "./GraderDeterminismCallout";
import VerificationModeValue from "./VerificationModeValue";

function SpecRow({ label, children }) {
  return (
    <Stack
      direction="row"
      spacing={2}
      sx={{
        px: 1.5,
        py: 1,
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
SpecRow.propTypes = {
  label: PropTypes.node.isRequired,
  children: PropTypes.node,
};

/**
 * Step 4 (Screen 6): Review frozen specification (Release ID, upstream pin,
 * splits/Test-only, grader, repeats, license, parity) and lock the release.
 */
export default function LockReleaseStep({
  importDetail,
  benchmark,
  environmentName,
  onNameChange,
  error,
}) {
  const subsetLine = subsetNoticeOf({
    isSubset: Boolean(importDetail?.isSubset),
    subsetLabel: importDetail?.subsetLabel,
    count: importDetail?.selectedTaskCount,
    total: importDetail?.upstreamTotalTasks,
  });

  const isTestOnly = Boolean(importDetail?.testOnly);
  const splitCounts = splitCountsOf(importDetail?.splits);
  const verificationLabel = verificationModeLabelOf(
    importDetail?.parity?.verificationMode,
  );

  return (
    <Stack spacing={2}>
      <Typography sx={{ typography: "s2", color: "text.secondary" }}>
        Locking freezes the task set, upstream revision, grader, and repeats
        into an immutable release so every agent score stays comparable.
      </Typography>

      {error && (
        <Alert severity="error" variant="outlined">
          {error}
        </Alert>
      )}

      <TextField
        size="small"
        fullWidth
        label="Environment name"
        placeholder={importDetail?.benchmarkName || "Benchmark release name"}
        value={environmentName}
        onChange={(event) => onNameChange(event.target.value)}
      />

      <Box
        sx={{
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "8px",
        }}
      >
        <SpecRow label="Release ID">
          <Box
            component="span"
            sx={{ fontFamily: "ui-monospace, Menlo, monospace" }}
          >
            {importDetail?.releaseId}
          </Box>
        </SpecRow>

        <SpecRow label="Upstream">
          {`${importDetail?.upstream} @ ${importDetail?.upstreamRevision}`}
        </SpecRow>

        <SpecRow label="Tasks / Splits">
          <Stack spacing={0.5}>
            {isTestOnly ? (
              <Stack
                direction="row"
                alignItems="center"
                spacing={1}
                flexWrap="wrap"
              >
                <Chip
                  size="small"
                  variant="outlined"
                  label={BENCHMARK_COPY.testOnlyLabel}
                />
                <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                  {importDetail?.rlMessage || BENCHMARK_COPY.testOnlyMessage}
                </Typography>
              </Stack>
            ) : (
              <span>
                {splitCounts ||
                  (importDetail?.upstreamTotalTasks != null
                    ? `${importDetail.upstreamTotalTasks} tasks`
                    : "")}
              </span>
            )}
            {!subsetLine && isTestOnly && splitCounts && (
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                {splitCounts}
              </Typography>
            )}
            {subsetLine && (
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                {subsetLine}
              </Typography>
            )}
          </Stack>
        </SpecRow>

        <SpecRow label="Grader">{importDetail?.graderLabel}</SpecRow>

        <SpecRow label="Repeats">
          {formatRepeatsMetric(importDetail?.repeats, importDetail?.metricName)}
        </SpecRow>

        <SpecRow label="License">{importDetail?.license}</SpecRow>

        <SpecRow label="Score parity">
          <Box
            component="span"
            sx={{ color: "status.success.fg", fontWeight: 500 }}
          >
            {lockedParitySummaryOf(importDetail?.parity)}
          </Box>
        </SpecRow>

        {verificationLabel && (
          <SpecRow label="Verification">
            <VerificationModeValue
              verificationMode={importDetail?.parity?.verificationMode}
              worldRuntime={
                importDetail?.parity?.worldRuntime ??
                importDetail?.worldRuntime ??
                null
              }
            />
          </SpecRow>
        )}
      </Box>

      <GraderDeterminismCallout
        determinism={importDetail?.determinism || benchmark?.determinism}
        deterministicChecks={
          importDetail?.deterministicChecks?.length
            ? importDetail.deterministicChecks
            : benchmark?.deterministicChecks
        }
        llmJudgedChecks={
          importDetail?.llmJudgedChecks?.length
            ? importDetail.llmJudgedChecks
            : benchmark?.llmJudgedChecks
        }
        determinismNote={
          importDetail?.determinismNote || benchmark?.determinismNote
        }
        pinning={
          importDetail?.nonDeterministicPinning ||
          benchmark?.nonDeterministicPinning
        }
        repeats={importDetail?.repeats ?? benchmark?.defaultRepeats}
      />
    </Stack>
  );
}

LockReleaseStep.propTypes = {
  importDetail: PropTypes.object.isRequired,
  benchmark: PropTypes.object,
  environmentName: PropTypes.string.isRequired,
  onNameChange: PropTypes.func.isRequired,
  error: PropTypes.string,
};
