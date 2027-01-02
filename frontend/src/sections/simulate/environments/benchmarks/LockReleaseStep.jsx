import { AboutThisImport } from "./ImportExplainer";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import {
  BENCHMARK_COPY,
  formatRepeatsMetric,
  lockedParityDetailOf,
  lockProgressCopyOf,
  splitCountsOf,
  subsetNoticeOf,
  verificationModeLabelOf,
} from "./benchmarkCopy";
import {
  BenchmarkJobStatusBadge,
  ParityResult,
  TestOnlyBadge,
} from "./BenchmarkStatusBadges";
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
 * Lock: review the frozen specification (Release ID, upstream pin,
 * splits/Test-only, grader, repeats, license, parity) and lock the release.
 *
 * `embedded` draws it inside the Check step once parity matches, so it leaves
 * out what the check already shows above it (upstream, grader, score parity,
 * verification and the grader determinism note) and adds a section heading.
 */
export default function LockReleaseStep({
  importDetail,
  benchmark,
  environmentName,
  onNameChange,
  error,
  locking = false,
  onRetryPoll = null,
  embedded = false,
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
  const lockJobStatus = importDetail?.lockJobStatus || null;
  const lockProgressMessage = lockProgressCopyOf(lockJobStatus);

  const isLockJobFailed =
    !locking && (lockJobStatus === "failed" || lockJobStatus === "canceled");
  const lockFailureMessage = isLockJobFailed
    ? importDetail?.jobFailure?.message ||
      (lockJobStatus === "canceled"
        ? BENCHMARK_COPY.lockCanceledE2B
        : BENCHMARK_COPY.lockFailedE2B)
    : null;

  return (
    <Stack
      spacing={2}
      component={embedded ? "section" : "div"}
      aria-label={embedded ? BENCHMARK_COPY.lockSectionTitle : undefined}
      sx={
        embedded
          ? { pt: 2, borderTop: "1px solid", borderColor: "divider" }
          : undefined
      }
    >
      {embedded && (
        <Typography sx={{ typography: "s1", fontWeight: 600 }}>
          {BENCHMARK_COPY.lockSectionTitle}
        </Typography>
      )}
      <Typography sx={{ typography: "s2", color: "text.secondary" }}>
        Locking freezes the task set, upstream revision, grader, and repeats
        into an immutable release so every agent score stays comparable.
      </Typography>

      {locking && (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.25}
          role="status"
          aria-live="polite"
          sx={{
            px: 1.5,
            py: 1,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "8px",
            bgcolor: "action.hover",
          }}
        >
          <CircularProgress size={16} aria-label="Sealing locked release" />
          <Typography sx={{ typography: "s2", color: "text.primary" }}>
            {lockProgressMessage}
          </Typography>
          <BenchmarkJobStatusBadge status={lockJobStatus} />
        </Stack>
      )}

      {error && (
        <Alert
          severity="error"
          variant="outlined"
          action={
            onRetryPoll ? (
              <Button variant="outlined"
                size="small"
                color="inherit"
                disabled={locking}
                onClick={onRetryPoll}
              >
                Retry
              </Button>
            ) : undefined
          }
        >
          {error}
        </Alert>
      )}

      {lockFailureMessage && (
        <Alert severity="error" variant="outlined">
          {lockFailureMessage}
        </Alert>
      )}

      <AboutThisImport importDetail={importDetail} benchmark={benchmark} />

      <TextField
        size="small"
        fullWidth
        disabled={locking}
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

        {!embedded && (
          <SpecRow label="Upstream">
            {`${importDetail?.upstream} @ ${importDetail?.upstreamRevision}`}
          </SpecRow>
        )}

        <SpecRow label="Tasks / Splits">
          <Stack spacing={0.5}>
            {isTestOnly ? (
              <Stack
                direction="row"
                alignItems="center"
                spacing={1}
                flexWrap="wrap"
              >
                <TestOnlyBadge />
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

        {!embedded && (
          <SpecRow label="Grader">{importDetail?.graderLabel}</SpecRow>
        )}

        <SpecRow label="Repeats">
          {formatRepeatsMetric(importDetail?.repeats, importDetail?.metricName)}
        </SpecRow>

        <SpecRow label="License">{importDetail?.license}</SpecRow>

        {!embedded && (
          <SpecRow label="Score parity">
            <ParityResult
              isMatched
              detail={lockedParityDetailOf(importDetail?.parity)}
            />
          </SpecRow>
        )}

        {!embedded && verificationLabel && (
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

      {!embedded && (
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
      )}
    </Stack>
  );
}

LockReleaseStep.propTypes = {
  importDetail: PropTypes.object.isRequired,
  benchmark: PropTypes.object,
  environmentName: PropTypes.string.isRequired,
  onNameChange: PropTypes.func.isRequired,
  error: PropTypes.string,
  locking: PropTypes.bool,
  onRetryPoll: PropTypes.func,
  embedded: PropTypes.bool,
};
