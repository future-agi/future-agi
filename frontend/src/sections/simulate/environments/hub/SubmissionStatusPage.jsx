import PropTypes from "prop-types";
import { useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  IconButton,
  Link,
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
  ENV_HUB_ANSWER_EXPOSURE,
  ENV_HUB_COMMUNITY_MODERATION_ACTION,
  ENV_HUB_ENTRY_STATUS,
  ENV_HUB_REVIEW_STATUS,
} from "src/api/env-hub/moderation";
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
import ModerateDialog from "./ModerateDialog";
import ReviewPanel from "./ReviewPanel";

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

const ANSWER_EXPOSURE_LABEL = Object.freeze({
  [ENV_HUB_ANSWER_EXPOSURE.WITHHELD]:
    "Held-out answers are only on the platform",
  [ENV_HUB_ANSWER_EXPOSURE.PUBLIC_UPSTREAM]: "Answers are public upstream",
});

const ENTRY_STATUS_META = Object.freeze({
  [ENV_HUB_ENTRY_STATUS.LISTED]: Object.freeze({
    label: "Listed",
    badgeStatus: "live",
    role: "success",
  }),
  [ENV_HUB_ENTRY_STATUS.UNLISTED]: Object.freeze({
    label: "Unlisted",
    badgeStatus: "inactive",
    role: "neutral",
  }),
  [ENV_HUB_ENTRY_STATUS.QUARANTINED]: Object.freeze({
    label: "Quarantined",
    badgeStatus: "held",
    role: "warning",
  }),
  [ENV_HUB_ENTRY_STATUS.REMOVED]: Object.freeze({
    label: "Removed",
    badgeStatus: "blocked",
    role: "danger",
  }),
});

const NOT_PUBLIC_ENTRY_STATUS_META = Object.freeze({
  label: "Not public",
  badgeStatus: "inactive",
  role: "neutral",
});

function safeHttpsUrl(rawUrl) {
  if (typeof rawUrl !== "string") return null;
  const trimmed = rawUrl.trim();
  if (!trimmed) return null;
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== "https:" || !parsed.hostname) return null;
    if (parsed.username || parsed.password) return null;
    return trimmed;
  } catch {
    return null;
  }
}

function MetadataRow({ label, children, testId = undefined }) {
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
      <Box data-testid={testId} sx={{ minWidth: 0, flex: 1 }}>
        {children}
      </Box>
    </Stack>
  );
}

MetadataRow.propTypes = {
  label: PropTypes.string.isRequired,
  children: PropTypes.node,
  testId: PropTypes.string,
};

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
  const [moderateDialogAction, setModerateDialogAction] = useState(null);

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
  // "N of M" fits the two-column strip at 390 px; the label says what is counted.
  const sampleText = formatSampleSize(
    data.sample?.checked,
    data.sample?.total,
  ).replace(/ tasks? checked$/, "");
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
      label: "Tasks checked",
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
  const dataLicenses = Array.isArray(data.data_licenses)
    ? data.data_licenses
    : [];
  const communityHubEnabled = data.features?.community_hub === true;
  const canReview = communityHubEnabled && data.can_review === true;
  const canModerate = communityHubEnabled && data.can_moderate === true;
  const rawEntryStatus = data.entry_status || "";
  const isRemoved = rawEntryStatus === ENV_HUB_ENTRY_STATUS.REMOVED;
  const isQuarantined = rawEntryStatus === ENV_HUB_ENTRY_STATUS.QUARANTINED;
  const isVersionPublic =
    data.review_status === ENV_HUB_REVIEW_STATUS.APPROVED ||
    Boolean(data.published_at);
  const knownEntryStatusMeta = Object.hasOwn(ENTRY_STATUS_META, rawEntryStatus)
    ? ENTRY_STATUS_META[rawEntryStatus]
    : null;
  const isPubliclyModeratable =
    isQuarantined ||
    isRemoved ||
    (isVersionPublic && Boolean(knownEntryStatusMeta));
  const entryStatusMeta = isPubliclyModeratable
    ? knownEntryStatusMeta
    : NOT_PUBLIC_ENTRY_STATUS_META;
  const canQuarantine =
    isPubliclyModeratable &&
    (rawEntryStatus === ENV_HUB_ENTRY_STATUS.LISTED ||
      rawEntryStatus === ENV_HUB_ENTRY_STATUS.UNLISTED);
  const canRestore =
    isPubliclyModeratable &&
    (rawEntryStatus === ENV_HUB_ENTRY_STATUS.QUARANTINED ||
      rawEntryStatus === ENV_HUB_ENTRY_STATUS.UNLISTED);
  const canRemove =
    isPubliclyModeratable &&
    (rawEntryStatus === ENV_HUB_ENTRY_STATUS.LISTED ||
      rawEntryStatus === ENV_HUB_ENTRY_STATUS.UNLISTED ||
      rawEntryStatus === ENV_HUB_ENTRY_STATUS.QUARANTINED);
  const notPublicModerationNote =
    data.review_status === ENV_HUB_REVIEW_STATUS.REJECTED
      ? "This submission was rejected and is not publicly listed."
      : "This submission is not publicly listed yet. Moderation actions become available after approval.";
  const answerExposureText =
    ANSWER_EXPOSURE_LABEL[data.answer_exposure] ||
    data.answer_exposure ||
    "Not declared";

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
            <>
              {(isRemoved || isQuarantined) && (
                <StatusBadge
                  status={knownEntryStatusMeta.badgeStatus}
                  role={knownEntryStatusMeta.role}
                  label={knownEntryStatusMeta.label}
                  variant="badge"
                  data-testid="submission-header-moderation-status"
                />
              )}
              {/* A removed or quarantined entry is not usable, so its certificate is muted. */}
              <StatusBadge
                status={certMeta.badgeStatus}
                role={isRemoved || isQuarantined ? "neutral" : certMeta.role}
                label={certMeta.label}
                variant="badge"
                data-testid="submission-certification-status"
                data-status-role={
                  isRemoved || isQuarantined ? "neutral" : certMeta.role
                }
              />
            </>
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

        {(isQuarantined || isRemoved) && (
          <Alert
            severity={isRemoved ? "error" : "warning"}
            data-testid="submission-moderation-notice"
          >
            <Stack spacing={0.5}>
              <Typography sx={{ typography: "s1", fontWeight: 600 }}>
                {isRemoved
                  ? "This environment has been removed"
                  : "This environment is quarantined"}
              </Typography>
              {data.moderation_category && (
                <Typography
                  data-testid="submission-moderation-category"
                  sx={{ typography: "s3", overflowWrap: "anywhere" }}
                >
                  {`Category: ${data.moderation_category}`}
                </Typography>
              )}
              <Typography sx={{ typography: "s3" }}>
                {isRemoved
                  ? "This entry is permanently removed from the Hub and its version digests are blocklisted."
                  : "This entry is temporarily hidden from public listings and returns a 410 notice until restored."}
              </Typography>
            </Stack>
          </Alert>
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
          title="Licences & attribution"
          description="Declared package licence, upstream data licences, and held-out answer exposure."
          data-testid="submission-licences-section"
        >
          <MetadataRow
            label="Package licence"
            testId="submission-license-spdx"
          >
            <Typography
              sx={{
                typography: data.license_spdx ? "s1" : "s3",
                color: data.license_spdx ? "text.primary" : "text.tertiary",
                overflowWrap: "anywhere",
              }}
            >
              {data.license_spdx || "Not declared"}
            </Typography>
          </MetadataRow>

          <MetadataRow
            label="Licence notice"
            testId="submission-license-notice"
          >
            <Typography
              sx={{
                typography: data.license_notice ? "s1" : "s3",
                color: data.license_notice ? "text.primary" : "text.tertiary",
                overflowWrap: "anywhere",
              }}
            >
              {data.license_notice || "None declared"}
            </Typography>
          </MetadataRow>

          <MetadataRow
            label="Answer exposure"
            testId="submission-answer-exposure"
          >
            <Typography
              sx={{
                typography: "s1",
                color: "text.primary",
                overflowWrap: "anywhere",
              }}
            >
              {answerExposureText}
            </Typography>
          </MetadataRow>

          <MetadataRow label="Data licences" testId="submission-data-licenses">
            {dataLicenses.length === 0 ? (
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                None declared
              </Typography>
            ) : (
              <Stack
                component="ul"
                spacing={1}
                sx={{ listStyle: "none", m: 0, p: 0 }}
              >
                {dataLicenses.map((item, index) => {
                  if (typeof item === "string") {
                    return (
                      <Box component="li" key={`data-licence-${index}`}>
                        <Typography
                          sx={{
                            typography: "s1",
                            color: "text.primary",
                            overflowWrap: "anywhere",
                          }}
                        >
                          {item}
                        </Typography>
                      </Box>
                    );
                  }
                  const spdx =
                    typeof item?.spdx === "string" ? item.spdx.trim() : "";
                  const holder =
                    typeof item?.holder === "string" ? item.holder.trim() : "";
                  const attribution =
                    typeof item?.attribution === "string"
                      ? item.attribution.trim()
                      : "";
                  const rawSourceUrl =
                    typeof item?.source_url === "string"
                      ? item.source_url.trim()
                      : "";
                  const validSourceUrl = safeHttpsUrl(rawSourceUrl);
                  const headline = [holder, spdx].filter(Boolean).join(" · ");

                  return (
                    <Box component="li" key={`data-licence-${index}`}>
                      <Stack spacing={0.25}>
                        {headline && (
                          <Typography
                            sx={{
                              typography: "s1",
                              fontWeight: 500,
                              color: "text.primary",
                              overflowWrap: "anywhere",
                            }}
                          >
                            {headline}
                          </Typography>
                        )}
                        {validSourceUrl ? (
                          <Link
                            href={validSourceUrl}
                            target="_blank"
                            rel="nofollow ugc noopener"
                            underline="always"
                            sx={{
                              typography: "s3",
                              display: "inline-flex",
                              alignItems: "center",
                              gap: 0.5,
                              width: "fit-content",
                              maxWidth: "100%",
                              overflowWrap: "anywhere",
                            }}
                          >
                            {validSourceUrl}
                            <Iconify
                              icon="solar:arrow-right-up-linear"
                              width={12}
                            />
                          </Link>
                        ) : (
                          rawSourceUrl && (
                            <Typography
                              sx={{
                                typography: "s3",
                                color: "text.secondary",
                                overflowWrap: "anywhere",
                              }}
                            >
                              {rawSourceUrl}
                            </Typography>
                          )
                        )}
                        {attribution && (
                          <Typography
                            sx={{
                              typography: "s3",
                              color: "text.secondary",
                              overflowWrap: "anywhere",
                            }}
                          >
                            {attribution}
                          </Typography>
                        )}
                      </Stack>
                    </Box>
                  );
                })}
              </Stack>
            )}
          </MetadataRow>
        </Section>

        {canReview && (
          <ReviewPanel
            submission={data}
            communityHubEnabled={communityHubEnabled}
            canReview={canReview}
          />
        )}

        {canModerate && (
          <Section
            variant="panel"
            title="Entry moderation"
            description="Quarantine, restore, or permanently remove this public environment. The category is shown publicly; the note never is."
            data-testid="submission-moderation-section"
            actions={
              <StatusBadge
                status={entryStatusMeta.badgeStatus}
                role={entryStatusMeta.role}
                label={entryStatusMeta.label}
                variant="badge"
                data-testid="submission-entry-status-badge"
                data-status-role={entryStatusMeta.role}
              />
            }
          >
            {isRemoved && (
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                This entry has been permanently removed and cannot be restored.
              </Typography>
            )}
            {!isRemoved && !isPubliclyModeratable && (
              <Typography
                data-testid="submission-moderation-not-public-note"
                sx={{ typography: "s3", color: "text.secondary" }}
              >
                {notPublicModerationNote}
              </Typography>
            )}
            {!isRemoved && isPubliclyModeratable && (
              <Stack
                direction="row"
                spacing={1}
                alignItems="center"
                flexWrap="wrap"
                useFlexGap
              >
                {canRestore && (
                  <Button
                    size="small"
                    variant="outlined"
                    color="inherit"
                    data-testid="submission-restore-button"
                    startIcon={
                      <Iconify icon="solar:restart-linear" width={15} />
                    }
                    onClick={() =>
                      setModerateDialogAction(
                        ENV_HUB_COMMUNITY_MODERATION_ACTION.RESTORE,
                      )
                    }
                    sx={{ borderColor: "divider" }}
                  >
                    Restore
                  </Button>
                )}
                {canQuarantine && (
                  <Button
                    size="small"
                    variant="outlined"
                    color="inherit"
                    data-testid="submission-quarantine-button"
                    startIcon={
                      <Iconify icon="solar:shield-warning-linear" width={15} />
                    }
                    onClick={() =>
                      setModerateDialogAction(
                        ENV_HUB_COMMUNITY_MODERATION_ACTION.QUARANTINE,
                      )
                    }
                    sx={{ borderColor: "divider" }}
                  >
                    Quarantine
                  </Button>
                )}
                {canRemove && (
                  <Button
                    size="small"
                    variant="outlined"
                    color="inherit"
                    data-testid="submission-remove-button"
                    startIcon={
                      <Iconify icon="solar:trash-bin-trash-linear" width={15} />
                    }
                    onClick={() =>
                      setModerateDialogAction(
                        ENV_HUB_COMMUNITY_MODERATION_ACTION.REMOVE,
                      )
                    }
                    sx={{ borderColor: "divider" }}
                  >
                    Remove
                  </Button>
                )}
              </Stack>
            )}
          </Section>
        )}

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

      {canModerate && isPubliclyModeratable && !isRemoved && (
        <ModerateDialog
          open={Boolean(moderateDialogAction)}
          onClose={() => setModerateDialogAction(null)}
          handle={data.handle}
          name={data.name}
          entryRef={data.ref}
          title={data.title}
          entryStatus={rawEntryStatus}
          initialAction={moderateDialogAction || ""}
        />
      )}
    </Box>
  );
}

SubmissionStatusPage.propTypes = {
  submissionId: PropTypes.string,
  pollIntervalMs: PropTypes.number,
};
