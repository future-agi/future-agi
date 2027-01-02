import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";
import EmptyState from "src/components/empty-state";
import Iconify from "src/components/iconify";
import Section from "src/components/section";
import StatusBadge from "src/components/status-badge";
import {
  ENV_HUB_CHECK_STATUS,
  UNMEASURED_SAMPLE_LABEL,
  formatSampleSize,
} from "src/api/env-hub/submissions";
import { dsRadius } from "src/theme/ds-tokens";

const CHECK_STATUS_META = Object.freeze({
  [ENV_HUB_CHECK_STATUS.WAITING]: Object.freeze({
    label: "Waiting",
    badgeStatus: "pending",
    role: "info",
    icon: "solar:clock-circle-linear",
  }),
  [ENV_HUB_CHECK_STATUS.PASSED]: Object.freeze({
    label: "Passed",
    badgeStatus: "passed",
    role: "success",
    icon: "solar:check-circle-linear",
  }),
  [ENV_HUB_CHECK_STATUS.FAILED]: Object.freeze({
    label: "Failed",
    badgeStatus: "failed",
    role: "danger",
    icon: "solar:close-circle-linear",
  }),
  [ENV_HUB_CHECK_STATUS.NOT_CHECKED]: Object.freeze({
    label: "Not checked",
    badgeStatus: "unmeasured",
    role: "neutral",
    icon: "solar:minus-circle-linear",
  }),
});

const DEFAULT_CHECK_STATUS_META =
  CHECK_STATUS_META[ENV_HUB_CHECK_STATUS.NOT_CHECKED];

function formatGroupSummary(checks) {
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

function CheckRow({ check }) {
  const statusMeta = CHECK_STATUS_META[check.status] || DEFAULT_CHECK_STATUS_META;
  const sampleText = formatSampleSize(
    check.checked,
    check.total,
    check.not_checked_count,
  );
  const isFailed = check.status === ENV_HUB_CHECK_STATUS.FAILED;
  // A finished check without a task sample (S1–S10) shows only its verdict.
  const showSample =
    sampleText !== UNMEASURED_SAMPLE_LABEL ||
    (check.status !== ENV_HUB_CHECK_STATUS.PASSED && !isFailed);

  return (
    <Box
      component="li"
      data-check-id={check.id}
      data-check-status={check.status}
      sx={{
        py: 1.25,
        px: 0.5,
        borderTop: "1px solid",
        borderColor: "divider",
        "&:first-of-type": { borderTop: "none", pt: 0.25 },
        "&:last-of-type": { pb: 0.25 },
      }}
    >
      <Stack
        direction={{ xs: "column", sm: "row" }}
        alignItems={{ xs: "flex-start", sm: "center" }}
        justifyContent="space-between"
        spacing={1}
        sx={{ minWidth: 0 }}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{ minWidth: 0, flex: 1 }}
        >
          <Box
            component="span"
            sx={{
              typography: "code_sm",
              fontWeight: 600,
              color: "text.secondary",
              bgcolor: "background.muted",
              border: "1px solid",
              borderColor: "divider",
              borderRadius: `${dsRadius.sm}px`,
              px: 0.75,
              py: 0.25,
              minWidth: 36,
              textAlign: "center",
              flexShrink: 0,
            }}
          >
            {check.id}
          </Box>
          <Typography
            component="span"
            sx={{
              typography: "s1",
              fontWeight: 500,
              color: "text.primary",
              overflowWrap: "anywhere",
              minWidth: 0,
            }}
          >
            {check.label}
          </Typography>
        </Stack>

        <Stack
          direction="row"
          alignItems="center"
          spacing={1.5}
          flexWrap="wrap"
          useFlexGap
          sx={{ flexShrink: 0 }}
        >
          {showSample && (
            <Typography
              component="span"
              data-testid={`check-sample-${check.id}`}
              sx={{
                typography: "s3",
                color: "text.secondary",
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {sampleText}
            </Typography>
          )}
          <StatusBadge
            status={statusMeta.badgeStatus}
            role={statusMeta.role}
            label={statusMeta.label}
            variant="badge"
            icon={<Iconify icon={statusMeta.icon} width={14} />}
          />
        </Stack>
      </Stack>

      {!isFailed && check.detail && (
        <Typography
          sx={{
            typography: "s3",
            color: "text.secondary",
            mt: 0.75,
            pl: { xs: 0, sm: 5.5 },
            overflowWrap: "anywhere",
          }}
        >
          {check.detail}
        </Typography>
      )}

      {isFailed && (check.reason || check.fix) && (
        <Stack
          spacing={0.75}
          sx={{
            mt: 1,
            ml: { xs: 0, sm: 5.5 },
            p: 1.25,
            borderRadius: `${dsRadius.md}px`,
            border: "1px solid",
            borderColor: "status.danger.border",
            bgcolor: "status.danger.bg",
          }}
        >
          {check.reason && (
            <Box>
              <Typography
                component="span"
                sx={{
                  typography: "s3",
                  fontWeight: 600,
                  color: "status.danger.fg",
                }}
              >
                {"Reason: "}
              </Typography>
              <Typography
                component="span"
                data-testid={`check-reason-${check.id}`}
                sx={{
                  typography: "s3",
                  color: "text.primary",
                  overflowWrap: "anywhere",
                }}
              >
                {check.reason}
              </Typography>
            </Box>
          )}
          {check.fix && (
            <Box>
              <Typography
                component="span"
                sx={{
                  typography: "s3",
                  fontWeight: 600,
                  color: "text.primary",
                }}
              >
                {"Fix: "}
              </Typography>
              <Typography
                component="span"
                data-testid={`check-fix-${check.id}`}
                sx={{
                  typography: "s3",
                  color: "text.secondary",
                  overflowWrap: "anywhere",
                }}
              >
                {check.fix}
              </Typography>
            </Box>
          )}
        </Stack>
      )}
    </Box>
  );
}

CheckRow.propTypes = {
  check: PropTypes.shape({
    id: PropTypes.string.isRequired,
    label: PropTypes.string.isRequired,
    status: PropTypes.string.isRequired,
    detail: PropTypes.string,
    reason: PropTypes.string,
    fix: PropTypes.string,
    checked: PropTypes.number,
    total: PropTypes.number,
    not_checked_count: PropTypes.number,
  }).isRequired,
};

function CheckGroupSection({ title, description, checks, testId }) {
  if (!checks.length) return null;

  return (
    <Section
      variant="panel"
      title={title}
      description={description}
      data-testid={testId}
      actions={
        <Typography
          sx={{
            typography: "s3",
            color: "text.secondary",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {formatGroupSummary(checks)}
        </Typography>
      }
    >
      <Box
        component="ul"
        sx={{
          listStyle: "none",
          m: 0,
          p: 0,
        }}
      >
        {checks.map((check) => (
          <CheckRow key={check.id} check={check} />
        ))}
      </Box>
    </Section>
  );
}

CheckGroupSection.propTypes = {
  title: PropTypes.string.isRequired,
  description: PropTypes.string.isRequired,
  checks: PropTypes.arrayOf(PropTypes.object).isRequired,
  testId: PropTypes.string.isRequired,
};

export default function CheckList({
  staticChecks = [],
  certificationChecks = [],
}) {
  if (!staticChecks.length && !certificationChecks.length) {
    return (
      <EmptyState
        variant="no-results"
        icon="solar:checklist-linear"
        title="No checks recorded yet"
        description="Static and certification checks will appear once validation begins."
      />
    );
  }

  return (
    <Stack spacing={2}>
      <CheckGroupSection
        title="Static checks (S1–S10)"
        description="Archive, manifest, licence, and safety checks before sandbox execution."
        checks={staticChecks}
        testId="static-checks-section"
      />
      <CheckGroupSection
        title="Certification checks (C1–C8)"
        description="Isolated sandbox verification of tools, solvability, baselines, splits, and leak guards."
        checks={certificationChecks}
        testId="certification-checks-section"
      />
    </Stack>
  );
}

CheckList.propTypes = {
  staticChecks: PropTypes.arrayOf(PropTypes.object),
  certificationChecks: PropTypes.arrayOf(PropTypes.object),
};
