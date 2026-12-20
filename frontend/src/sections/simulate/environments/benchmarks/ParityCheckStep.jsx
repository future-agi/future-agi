import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import {
  BENCHMARK_COPY,
  parityProgressCopyOf,
  paritySummaryOf,
  subsetNoticeOf,
  verificationModeLabelOf,
} from "./benchmarkCopy";
import StatusBadge from "src/components/status-badge/StatusBadge";
import { BenchmarkJobStatusBadge, ParityResult } from "./BenchmarkStatusBadges";
import GraderDeterminismCallout from "./GraderDeterminismCallout";
import VerificationModeValue from "./VerificationModeValue";

const RESULT_LABEL = { pass: "Pass", fail: "Fail" };

// The live line while the parity job runs: spinner, what it's doing, and the
// job's stage as a status badge. Same panel the Lock step uses.
function ParityProgress({ message, jobStatus, sx }) {
  return (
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
        ...sx,
      }}
    >
      <CircularProgress size={16} aria-label="Running score parity check" />
      <Typography sx={{ typography: "s2", color: "text.primary" }}>
        {message}
      </Typography>
      <BenchmarkJobStatusBadge status={jobStatus} />
    </Stack>
  );
}
ParityProgress.propTypes = {
  message: PropTypes.node,
  jobStatus: PropTypes.string,
  sx: PropTypes.object,
};

function FactRow({ label, children }) {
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
      <Box sx={{ typography: "s2", color: "text.primary", minWidth: 0 }}>
        {children}
      </Box>
    </Stack>
  );
}
FactRow.propTypes = {
  label: PropTypes.node.isRequired,
  children: PropTypes.node,
};

/**
 * Step 3 (Screens 4 & 5): Score parity verification against the benchmark's own
 * grader on a pinned reference run, including a task the reference is known to
 * fail. Mirrors Vel's WorldParity.jsx.
 */
export default function ParityCheckStep({
  importDetail,
  benchmark,
  checking,
  fixing,
  error,
  onRerunCheck,
  onRetryPoll = null,
  onApplyFix,
  children = null,
}) {
  const parityJobStatus = importDetail?.parityJobStatus || null;
  const parityProgressMessage = parityProgressCopyOf(parityJobStatus);

  if (checking && !importDetail?.parity) {
    return (
      <Stack spacing={2}>
        {error && (
          <Alert
            severity="error"
            variant="outlined"
            action={
              <Button variant="outlined"
                size="small"
                color="inherit"
                disabled={fixing}
                onClick={onRetryPoll || onRerunCheck}
              >
                Retry
              </Button>
            }
          >
            {error}
          </Alert>
        )}
        <ParityProgress
          message={parityProgressMessage}
          jobStatus={parityJobStatus}
        />
        {importDetail?.upstream && (
          <Box
            sx={{
              border: "1px solid",
              borderColor: "divider",
              borderRadius: "8px",
            }}
          >
            <FactRow label="Upstream">
              {importDetail.upstreamRevision
                ? `${importDetail.upstream} @ ${importDetail.upstreamRevision}`
                : importDetail.upstream}
            </FactRow>
            {importDetail.graderLabel && (
              <FactRow label="Grader">{importDetail.graderLabel}</FactRow>
            )}
            <FactRow label="Score parity">
              <StatusBadge status="checking" variant="badge" size="sm" />
            </FactRow>
          </Box>
        )}
      </Stack>
    );
  }

  const parity = importDetail?.parity || null;
  const isMatched = Boolean(parity?.isMatched);
  const mismatch = parity?.mismatch || null;
  const rows = parity?.rows || [];
  const verificationLabel = verificationModeLabelOf(parity?.verificationMode);

  const lockFailed =
    importDetail?.lockJobStatus === "failed" ||
    importDetail?.lockJobStatus === "canceled";
  const parityJobEndedFailed =
    parityJobStatus === "failed" || parityJobStatus === "canceled";
  const isParityJobFailed =
    !checking &&
    (parityJobEndedFailed ||
      (importDetail?.status === "parity_failed" &&
        !parity &&
        !lockFailed &&
        Boolean(importDetail?.jobFailure?.message)));
  const jobFailureMessage = isParityJobFailed
    ? importDetail?.jobFailure?.message ||
      (parityJobStatus === "canceled"
        ? BENCHMARK_COPY.parityCanceledE2B
        : BENCHMARK_COPY.parityFailedE2B)
    : null;

  const subsetLine = subsetNoticeOf({
    isSubset: Boolean(importDetail?.isSubset),
    subsetLabel: importDetail?.subsetLabel,
    count: importDetail?.selectedTaskCount,
    total: importDetail?.upstreamTotalTasks,
  });

  const cellSx = {
    typography: "s2",
    py: 0.75,
    px: 1,
    borderBottom: 1,
    borderColor: "divider",
  };

  return (
    <Stack spacing={2}>
      <Typography sx={{ typography: "s2", color: "text.secondary" }}>
        {BENCHMARK_COPY.parityIntro(
          importDetail?.benchmarkName || "the benchmark",
        )}
      </Typography>

      {error && (
        <Alert
          severity="error"
          variant="outlined"
          action={
            onRetryPoll ? (
              <Button variant="outlined"
                size="small"
                color="inherit"
                disabled={checking || fixing}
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

      {isParityJobFailed && (
        <Alert
          severity="error"
          variant="outlined"
          action={
            <Button variant="outlined"
              size="small"
              color="inherit"
              disabled={checking || fixing}
              onClick={onRerunCheck}
            >
              Retry check
            </Button>
          }
        >
          {jobFailureMessage}
        </Alert>
      )}

      <Box
        sx={{
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "8px",
        }}
      >
        <FactRow label="Upstream">
          {`${importDetail?.upstream} @ ${importDetail?.upstreamRevision}`}
        </FactRow>
        <FactRow label="Grader">{importDetail?.graderLabel}</FactRow>
        <FactRow label="Tasks">
          {subsetLine || `All tasks (${importDetail?.upstreamTotalTasks})`}
        </FactRow>
        <FactRow label="Score parity">
          {parity ? (
            <ParityResult
              isMatched={isMatched}
              detail={paritySummaryOf(parity)}
            />
          ) : (
            <StatusBadge status="not_started" label="Not checked yet" />
          )}
        </FactRow>
        {verificationLabel && (
          <FactRow label="Verification">
            <VerificationModeValue
              verificationMode={parity?.verificationMode}
              worldRuntime={
                parity?.worldRuntime ?? importDetail?.worldRuntime ?? null
              }
            />
          </FactRow>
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

      {!isMatched && mismatch && (
        <Box
          role="alert"
          sx={{
            border: "1px solid",
            borderColor: "status.danger.fg",
            borderRadius: "8px",
            px: 1.5,
            py: 1.25,
          }}
        >
          <Stack
            direction={{ xs: "column", sm: "row" }}
            alignItems={{ sm: "center" }}
            justifyContent="space-between"
            spacing={1.5}
          >
            <Box minWidth={0}>
              <Typography sx={{ typography: "s2", fontWeight: 600 }}>
                {`${mismatch.task} scores differently here`}
              </Typography>
              <Typography
                sx={{ typography: "s3", color: "text.secondary", mt: 0.25 }}
              >
                {mismatch.why}
              </Typography>
            </Box>
            <Stack direction="row" spacing={1} flexShrink={0}>
              <Button
                size="small"
                variant="contained"
                color="primary"
                disabled={fixing || checking}
                onClick={() =>
                  onApplyFix(mismatch.fixAction || "raise_limit_to_match")
                }
              >
                {fixing
                  ? "Applying fix…"
                  : mismatch.fixLabel || "Raise limit to match"}
              </Button>
            </Stack>
          </Stack>
        </Box>
      )}

      {!isMatched && parity && !mismatch && (
        <Alert severity="error" variant="outlined">
          Reference parity did not match upstream (known failure check did not
          match).
        </Alert>
      )}

      {/* The Lock section, once parity matches (the import drawer passes it). */}
      {children}

      {!parity &&
        !checking &&
        !isParityJobFailed &&
        !onRetryPoll &&
        importDetail?.id && (
          <Stack direction="row" justifyContent="flex-end">
            <Button
              size="small"
              variant="outlined"
              disabled={checking || fixing}
              onClick={onRerunCheck}
              startIcon={<Iconify icon="solar:refresh-linear" width={14} />}
              sx={{ color: "text.primary", borderColor: "divider" }}
            >
              Re-run check
            </Button>
          </Stack>
        )}

      {parity && (
        <Box>
          {checking && (
            <ParityProgress
              message={parityProgressMessage}
              jobStatus={parityJobStatus}
              sx={{ mb: 1.25 }}
            />
          )}
          <Stack
            direction="row"
            alignItems="center"
            justifyContent="space-between"
            sx={{ mb: 0.75 }}
          >
            <Typography sx={{ typography: "s2", fontWeight: 600 }}>
              Reference run
            </Typography>
            <Button
              size="small"
              variant="outlined"
              disabled={checking || fixing}
              onClick={onRerunCheck}
              startIcon={<Iconify icon="solar:refresh-linear" width={14} />}
              sx={{ color: "text.primary", borderColor: "divider" }}
            >
              {checking ? "Checking…" : "Re-run check"}
            </Button>
          </Stack>

          <Box sx={{ overflowX: "auto" }}>
            <Box
              component="table"
              sx={{ width: 1, borderCollapse: "collapse" }}
            >
              <Box component="thead">
                <Box component="tr">
                  {["Task", "Parity"].map((heading, index) => (
                    <Box
                      component="th"
                      key={heading}
                      sx={{
                        ...cellSx,
                        typography: "s3",
                        color: "text.tertiary",
                        fontWeight: 500,
                        textAlign: index === 1 ? "right" : "left",
                      }}
                    >
                      {heading}
                    </Box>
                  ))}
                </Box>
              </Box>
              <Box component="tbody">
                {rows.map((row) => {
                  const off = !row.match;
                  const upstreamLabel =
                    RESULT_LABEL[row.upstream] || row.upstream;
                  const hostedLabel = RESULT_LABEL[row.hosted] || row.hosted;
                  const parityTooltip = `Upstream: ${upstreamLabel} · Hosted here: ${hostedLabel}`;
                  return (
                    <Box component="tr" key={row.task}>
                      <Box
                        component="td"
                        sx={{
                          ...cellSx,
                          fontFamily: "ui-monospace, Menlo, monospace",
                        }}
                      >
                        {row.task}
                        {row.knownFailure && (
                          <Box
                            component="span"
                            sx={{
                              typography: "s3",
                              color: "text.tertiary",
                              fontFamily: "inherit",
                              ml: 1,
                            }}
                          >
                            known failure
                          </Box>
                        )}
                      </Box>
                      <Box
                        component="td"
                        sx={{
                          ...cellSx,
                          textAlign: "right",
                          whiteSpace: "nowrap",
                        }}
                      >
                        <Tooltip
                          title={parityTooltip}
                          describeChild
                          arrow
                          placement="top"
                        >
                          {off ? (
                            <Stack
                              component="span"
                              direction="row"
                              alignItems="center"
                              justifyContent="flex-end"
                              spacing={0.5}
                              aria-label={`Mismatch (${parityTooltip})`}
                              sx={{
                                display: "inline-flex",
                                color: "status.danger.fg",
                                verticalAlign: "middle",
                              }}
                            >
                              <Iconify
                                icon="solar:close-circle-linear"
                                width={16}
                                sx={{
                                  color: "status.danger.fg",
                                  flexShrink: 0,
                                }}
                              />
                              <Typography
                                component="span"
                                sx={{
                                  typography: "s3",
                                  color: "status.danger.fg",
                                }}
                              >
                                {`${upstreamLabel} → ${hostedLabel}`}
                              </Typography>
                            </Stack>
                          ) : (
                            <Box
                              component="span"
                              role="img"
                              aria-label={`Matched (${parityTooltip})`}
                              sx={{
                                display: "inline-flex",
                                alignItems: "center",
                                justifyContent: "flex-end",
                                color: "status.success.fg",
                                verticalAlign: "middle",
                              }}
                            >
                              <Iconify
                                icon="solar:check-circle-linear"
                                width={16}
                                sx={{
                                  color: "status.success.fg",
                                  display: "block",
                                }}
                              />
                            </Box>
                          )}
                        </Tooltip>
                      </Box>
                    </Box>
                  );
                })}
              </Box>
            </Box>
          </Box>
          <Typography
            sx={{ typography: "s3", color: "text.tertiary", mt: 0.75 }}
          >
            {`Showing ${rows.length} of ${parity.total} tasks.`}
          </Typography>
        </Box>
      )}
    </Stack>
  );
}

ParityCheckStep.propTypes = {
  importDetail: PropTypes.object,
  benchmark: PropTypes.object,
  checking: PropTypes.bool,
  fixing: PropTypes.bool,
  error: PropTypes.string,
  onRerunCheck: PropTypes.func.isRequired,
  onRetryPoll: PropTypes.func,
  onApplyFix: PropTypes.func.isRequired,
  children: PropTypes.node,
};
