import PropTypes from "prop-types";
import { useNavigate, useParams } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  IconButton,
  Stack,
  Typography,
} from "@mui/material";
import ContentSkeleton from "src/components/content-skeleton";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import Iconify from "src/components/iconify";
import MetricStrip from "src/components/metric-strip";
import PageHeader from "src/components/page-header";
import Section from "src/components/section";
import StatusBadge from "src/components/status-badge";
import {
  ENV_HUB_CERTIFICATION_STATUS,
  ENV_HUB_CHECK_STATUS,
  SUBMISSION_POLL_INTERVAL_MS,
  UNMEASURED_SAMPLE_LABEL,
  formatSampleSize,
  httpStatusCode,
  isSubmissionInFlight,
  useEnvHubSubmission,
} from "src/api/env-hub/submissions";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { paths } from "src/routes/paths";
import CheckList from "./CheckList";

const CERTIFICATION_STATUS_META = Object.freeze({
  [ENV_HUB_CERTIFICATION_STATUS.NONE]: Object.freeze({
    label: "Not queued",
    badgeStatus: "not_started",
    role: "neutral",
  }),
  [ENV_HUB_CERTIFICATION_STATUS.PENDING]: Object.freeze({
    label: "Waiting",
    badgeStatus: "pending",
    role: "info",
  }),
  [ENV_HUB_CERTIFICATION_STATUS.CERTIFYING]: Object.freeze({
    label: "Certifying",
    badgeStatus: "checking",
    role: "info",
  }),
  [ENV_HUB_CERTIFICATION_STATUS.CERTIFIED]: Object.freeze({
    label: "Certified",
    badgeStatus: "passed",
    role: "success",
  }),
  [ENV_HUB_CERTIFICATION_STATUS.REJECTED]: Object.freeze({
    label: "Rejected",
    badgeStatus: "failed",
    role: "danger",
  }),
});

const DEFAULT_CERTIFICATION_STATUS_META =
  CERTIFICATION_STATUS_META[ENV_HUB_CERTIFICATION_STATUS.NONE];

const DIGEST_FIELDS = Object.freeze([
  { key: "package_digest", label: "Package digest" },
  { key: "archive_sha256", label: "Archive SHA-256" },
  { key: "environment_digest", label: "Environment digest" },
  { key: "suite_digest", label: "Suite digest" },
  { key: "public_suite_digest", label: "Public suite digest" },
]);

function summarizeCheckProgress(checks) {
  if (!checks.length) return UNMEASURED_SAMPLE_LABEL;
  const measuredCount = checks.filter(
    (check) =>
      check.status === ENV_HUB_CHECK_STATUS.PASSED ||
      check.status === ENV_HUB_CHECK_STATUS.FAILED,
  ).length;
  if (measuredCount === 0) {
    const hasWaiting = checks.some(
      (check) => check.status === ENV_HUB_CHECK_STATUS.WAITING,
    );
    return hasWaiting ? "Waiting" : UNMEASURED_SAMPLE_LABEL;
  }
  const passedCount = checks.filter(
    (check) => check.status === ENV_HUB_CHECK_STATUS.PASSED,
  ).length;
  return `${passedCount} of ${checks.length} passed`;
}

function DigestRow({ label, value }) {
  return (
    <Stack
      direction={{ xs: "column", sm: "row" }}
      spacing={{ xs: 0.25, sm: 2 }}
      sx={{
        py: 1,
        borderTop: "1px solid",
        borderColor: "divider",
        "&:first-of-type": { borderTop: "none", pt: 0 },
        "&:last-of-type": { pb: 0 },
      }}
    >
      <Typography
        sx={{
          typography: "s3",
          color: "text.secondary",
          width: { sm: 160 },
          flexShrink: 0,
        }}
      >
        {label}
      </Typography>
      <Typography
        sx={{
          typography: value ? "code_sm" : "s3",
          color: value ? "text.primary" : "text.tertiary",
          overflowWrap: "anywhere",
          minWidth: 0,
        }}
      >
        {value || "Not generated yet"}
      </Typography>
    </Stack>
  );
}

DigestRow.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.string,
};

export default function SubmissionStatusPage({
  submissionId: submissionIdProp,
  pollIntervalMs = SUBMISSION_POLL_INTERVAL_MS,
}) {
  const { id: routeSubmissionId } = useParams();
  const navigate = useNavigate();
  const submissionId = submissionIdProp || routeSubmissionId || "";

  const { data, isLoading, isFetching, error, refetch } = useEnvHubSubmission(
    submissionId,
    { pollIntervalMs },
  );

  const navigateToCatalogue = () =>
    navigate(paths.dashboard.simulate.environments.templates);

  if (isLoading) {
    return (
      <Box
        data-testid="submission-status-loading"
        sx={{ px: { xs: 2, sm: 3 }, py: { xs: 2, sm: 3 } }}
      >
        <ContentSkeleton variant="page" label="Loading submission status" />
      </Box>
    );
  }

  const isNotFound = !submissionId || httpStatusCode(error) === 404;
  const isFlagDisabled = Boolean(data) && data.features?.private_registry !== true;

  if (isNotFound || isFlagDisabled) {
    return (
      <Box
        data-testid="submission-status-unavailable"
        sx={{ px: { xs: 2, sm: 3 }, py: { xs: 2, sm: 3 } }}
      >
        <EmptyState
          icon="solar:box-linear"
          title="Submission not found"
          description="This submission is unavailable or private publishing is not enabled for this workspace."
          action={
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              onClick={navigateToCatalogue}
            >
              Back to catalogue
            </Button>
          }
        />
      </Box>
    );
  }

  if (error || !data) {
    return (
      <Box
        data-testid="submission-status-error"
        sx={{ px: { xs: 2, sm: 3 }, py: { xs: 2, sm: 3 } }}
      >
        <ErrorState
          title="Couldn't load submission status"
          detail={errorMessage(error)}
          onRetry={() => refetch()}
          retrying={isFetching}
        />
      </Box>
    );
  }

  const staticChecks = Array.isArray(data.static_checks)
    ? data.static_checks
    : [];
  const certificationChecks = Array.isArray(data.certification_checks)
    ? data.certification_checks
    : [];
  const certMeta =
    CERTIFICATION_STATUS_META[data.certification_status] ||
    DEFAULT_CERTIFICATION_STATUS_META;
  const inFlight = isSubmissionInFlight(data);
  const sampleText = formatSampleSize(data.sample?.checked, data.sample?.total);
  const subtitleParts = [
    data.ref,
    data.version ? `v${data.version}` : "",
    data.packaging_kind,
    data.runtime_kind,
  ].filter(Boolean);

  const metricItems = [
    {
      key: "static",
      label: "Static checks",
      value: summarizeCheckProgress(staticChecks),
      hint: "S1–S10",
    },
    {
      key: "certification",
      label: "Certification checks",
      value: summarizeCheckProgress(certificationChecks),
      hint: "C1–C8",
    },
    {
      key: "sample",
      testId: "submission-sample-size",
      label: "Sample size",
      value: sampleText,
    },
    {
      key: "version",
      label: "Version",
      value: data.version ? `v${data.version}` : "—",
      hint: data.visibility || undefined,
      mono: true,
    },
  ];

  const hasFailure =
    Boolean(data.failure) ||
    data.certification_status === ENV_HUB_CERTIFICATION_STATUS.REJECTED;
  const warnings = Array.isArray(data.warnings) ? data.warnings : [];
  const strippedFiles = Array.isArray(data.stripped_files)
    ? data.stripped_files
    : [];
  const digests = data.digests || {};

  return (
    <Box
      data-testid="submission-status-page"
      sx={{
        px: { xs: 2, sm: 3 },
        py: { xs: 2, sm: 3 },
        maxWidth: 1120,
        mx: "auto",
        width: "100%",
        minWidth: 0,
      }}
    >
      <Stack spacing={2.5} sx={{ minWidth: 0 }}>
        <PageHeader
          title={data.title || data.ref}
          description={subtitleParts.join(" · ")}
          badge={
            <StatusBadge
              status={certMeta.badgeStatus}
              role={certMeta.role}
              label={certMeta.label}
              variant="badge"
              data-testid="submission-certification-status"
            />
          }
          back={
            <IconButton
              aria-label="Back to catalogue"
              size="small"
              onClick={navigateToCatalogue}
              sx={{ color: "text.secondary", mt: 0.25 }}
            >
              <Iconify icon="solar:alt-arrow-left-linear" width={18} />
            </IconButton>
          }
          actions={
            <Stack direction="row" spacing={1} alignItems="center">
              {inFlight && (
                <Stack
                  direction="row"
                  spacing={0.75}
                  alignItems="center"
                  role="status"
                >
                  <CircularProgress size={14} aria-label="Checking status" />
                  <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                    Checking status…
                  </Typography>
                </Stack>
              )}
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                disabled={isFetching}
                startIcon={<Iconify icon="solar:refresh-linear" width={14} />}
                onClick={() => refetch()}
              >
                Refresh
              </Button>
            </Stack>
          }
          sx={{ mb: 0 }}
        />

        {data.summary && (
          <Typography
            sx={{
              typography: "s1",
              color: "text.secondary",
              overflowWrap: "anywhere",
            }}
          >
            {data.summary}
          </Typography>
        )}

        {hasFailure && (
          <Alert severity="error" data-testid="submission-failure-banner">
            <Stack spacing={0.5}>
              <Typography sx={{ typography: "s1", fontWeight: 600 }}>
                {data.failure?.code
                  ? `Submission rejected (${data.failure.code})`
                  : "Submission rejected"}
              </Typography>
              {data.failure?.reason && (
                <Typography
                  data-testid="submission-failure-reason"
                  sx={{ typography: "s3", overflowWrap: "anywhere" }}
                >
                  {`Reason: ${data.failure.reason}`}
                </Typography>
              )}
              {data.failure?.fix && (
                <Typography
                  data-testid="submission-failure-fix"
                  sx={{ typography: "s3", overflowWrap: "anywhere" }}
                >
                  {`Fix: ${data.failure.fix}`}
                </Typography>
              )}
            </Stack>
          </Alert>
        )}

        {data.yanked_at && (
          <Alert severity="warning">
            <Typography sx={{ typography: "s3", overflowWrap: "anywhere" }}>
              {data.yanked_reason
                ? `This version was yanked: ${data.yanked_reason}`
                : "This version was yanked."}
            </Typography>
          </Alert>
        )}

        {(warnings.length > 0 || strippedFiles.length > 0) && (
          <Alert severity="info">
            <Stack spacing={0.5}>
              {warnings.map((warningText, index) => (
                <Typography
                  key={`warning-${index}`}
                  sx={{ typography: "s3", overflowWrap: "anywhere" }}
                >
                  {warningText}
                </Typography>
              ))}
              {strippedFiles.length > 0 && (
                <Typography sx={{ typography: "s3", overflowWrap: "anywhere" }}>
                  {`Stripped uploaded proof files: ${strippedFiles.join(", ")}`}
                </Typography>
              )}
            </Stack>
          </Alert>
        )}

        <MetricStrip items={metricItems} wrap size="sm" />

        <CheckList
          staticChecks={staticChecks}
          certificationChecks={certificationChecks}
        />

        <Section
          variant="panel"
          title="Package digests"
          description="Content digests recorded for this submission and its sealed releases."
        >
          {DIGEST_FIELDS.map((field) => (
            <DigestRow
              key={field.key}
              label={field.label}
              value={digests[field.key] || ""}
            />
          ))}
        </Section>
      </Stack>
    </Box>
  );
}

SubmissionStatusPage.propTypes = {
  submissionId: PropTypes.string,
  pollIntervalMs: PropTypes.number,
};
