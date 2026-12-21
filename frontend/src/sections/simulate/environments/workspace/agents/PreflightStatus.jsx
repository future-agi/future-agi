import PropTypes from "prop-types";
import { useState } from "react";
import { Box, Button, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { useAgentVersionPreflightLogs } from "src/api/simulate-environments/sandboxLogs";
import {
  LogExcerpt,
  LogsDrawer,
  errorExcerptOf,
  firstErrorOf,
} from "src/sections/simulate/components/logs";
import { VersionBadge } from "../versions/VersionBadge";
import { AGENT_VERSIONS_COPY as COPY } from "../workspace.constants";

const PREFLIGHT_ROLES = {
  pending: "info",
  failed: "danger",
  passed: "success",
};
export function PreflightBadge({ status }) {
  const label = COPY.preflight[status];
  if (!label) return null;
  return <VersionBadge label={label} role={PREFLIGHT_ROLES[status]} />;
}
PreflightBadge.propTypes = { status: PropTypes.string };

// The last check: each step's status, the names it found missing, and (when
// backed by a real agent version) the check sandbox's logs + failure excerpt.
export function PreflightReport({
  report,
  agentId = null,
  versionId = null,
  status = null,
  versionLabel = null,
  fetchExcerpt = false,
  fallback = null,
}) {
  const [logsOpen, setLogsOpen] = useState(false);
  const [focusLineId, setFocusLineId] = useState(null);

  const checks = Array.isArray(report?.checks) ? report.checks : [];
  const missing = Array.isArray(report?.missing) ? report.missing : [];
  const invalid = Array.isArray(report?.invalid) ? report.invalid : [];
  const unverified = Array.isArray(report?.unverified) ? report.unverified : [];
  const hasReportContent = Boolean(
    report &&
      (checks.length ||
        missing.length ||
        invalid.length ||
        unverified.length ||
        report.error),
  );
  const isLive = status === "pending";
  const isFailed = status === "failed";
  const hasSandboxCheck = Boolean(
    agentId &&
      versionId &&
      (isLive || isFailed || status === "passed" || hasReportContent),
  );

  const logsQuery = useAgentVersionPreflightLogs(agentId, versionId, {
    enabled: Boolean(hasSandboxCheck && (logsOpen || (isFailed && fetchExcerpt))),
    live: Boolean(isLive && logsOpen),
  });
  const preflightLog = logsQuery?.data ?? null;

  if (!hasReportContent && !hasSandboxCheck) {
    if (!fallback) return null;
    return (
      <Stack spacing={0.5} sx={{ mt: 0.5 }} data-testid="preflight-report">
        <Typography sx={{ typography: "s3", color: "text.secondary" }}>
          {fallback}
        </Typography>
      </Stack>
    );
  }

  const openLogs = (lineId = null) => {
    setFocusLineId(lineId || null);
    setLogsOpen(true);
  };
  const hasErrorExcerpt = Boolean(
    isFailed && preflightLog && errorExcerptOf(preflightLog),
  );
  const line = (text, color = "text.secondary") => (
    <Typography sx={{ typography: "s3", color }}>{text}</Typography>
  );
  return (
    <Stack spacing={0.5} sx={{ mt: 0.5 }} data-testid="preflight-report">
      {checks.map((check) => (
        <Typography
          key={check.id || check.label}
          sx={{
            typography: "s3",
            color:
              check.status === "failed" ? "status.danger.fg" : "text.secondary",
          }}
        >
          {`${check.label}: ${COPY.checks[check.status] || check.status}`}
          {check.missing?.length ? ` · ${COPY.missing(check.missing)}` : ""}
        </Typography>
      ))}
      {missing.length > 0 && line(COPY.missing(missing), "status.danger.fg")}
      {invalid.length > 0 && line(COPY.invalid(invalid), "status.danger.fg")}
      {unverified.length > 0 &&
        line(COPY.unverified(unverified), "status.danger.fg")}
      {report?.error && line(COPY.checkError(report.error), "status.danger.fg")}
      {hasErrorExcerpt && (
        <Box sx={{ pt: 0.5 }}>
          <LogExcerpt
            log={preflightLog}
            defaultOpen
            onViewAll={() => openLogs(firstErrorOf(preflightLog)?.line?.id)}
          />
        </Box>
      )}
      {hasSandboxCheck && (
        <Box>
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={() => openLogs(null)}
            startIcon={<Iconify icon="solar:document-text-linear" width={13} />}
          >
            Logs
          </Button>
        </Box>
      )}
      {hasSandboxCheck && (
        <LogsDrawer
          open={logsOpen}
          onClose={() => setLogsOpen(false)}
          log={preflightLog}
          loading={Boolean(logsQuery?.isLoading)}
          error={logsQuery?.error ?? null}
          onRetry={logsQuery?.refetch}
          retrying={Boolean(logsQuery?.isFetching)}
          title={
            preflightLog?.title ||
            (versionLabel ? `Check ${versionLabel}` : "Preflight check")
          }
          subtitle={
            isLive
              ? "Live while checking the agent"
              : versionLabel
                ? `Version ${versionLabel}`
                : "Agent version check"
          }
          backLabel="Back to the agent"
          focusLineId={focusLineId}
          emptyText="No sandbox log recorded for this check yet."
          onDownload={preflightLog ? logsQuery?.download : undefined}
          onLoadMore={logsQuery?.hasMore ? logsQuery.loadMore : undefined}
          loadingMore={Boolean(logsQuery?.loadingMore)}
        />
      )}
    </Stack>
  );
}
PreflightReport.propTypes = {
  report: PropTypes.object,
  agentId: PropTypes.string,
  versionId: PropTypes.string,
  status: PropTypes.string,
  versionLabel: PropTypes.string,
  fetchExcerpt: PropTypes.bool,
  fallback: PropTypes.string,
};
