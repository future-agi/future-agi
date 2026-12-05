import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { useParams } from "react-router-dom";
import { Helmet } from "react-helmet-async";
import { alpha, useTheme } from "@mui/material/styles";
import {
  Box,
  Button,
  Chip,
  InputAdornment,
  Skeleton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TablePagination,
  TableRow,
  TextField,
  Typography,
} from "@mui/material";
import EmptyState from "src/components/empty-state";
import Iconify from "src/components/iconify";
import MetricStrip from "src/components/metric-strip/MetricStrip";
import Section from "src/components/section";
import StatusBadge from "src/components/status-badge/StatusBadge";
import {
  LIVE_TRIAL_STATE,
  LIVE_TRIAL_VERDICT,
} from "src/api/simulate-environments/liveRun.constants";
import { useSharedRunReport } from "src/api/simulate-environments/runShare";
import {
  fDateLocal,
  fDateTimeLocal,
  formatDuration,
  toValidDate,
} from "src/utils/format-time";
import { dataColor } from "../../runs.constants";
import { stopChipOf, stopLiveLineOf, stopNoteOf } from "../../runStop";
import {
  RUN_SHARE_COPY,
  SHARED_RUN_STATUS_META,
  SHARED_TRIAL_FILTER,
  SHARED_TRIAL_STATE_META,
  SHARED_TRIAL_VERDICT_META,
} from "./runShare.constants";

const EMPTY_LIST = Object.freeze([]);
const DEFAULT_ROWS_PER_PAGE = 25;
const ROWS_PER_PAGE_OPTIONS = Object.freeze([25, 50, 100]);

function formatDurationMilliseconds(durationMs) {
  if (typeof durationMs !== "number" || !Number.isFinite(durationMs)) {
    return null;
  }
  const safeMs = Math.max(0, durationMs);
  if (safeMs > 0 && safeMs < 1000) {
    return safeMs < 100
      ? `${Math.round(safeMs)}ms`
      : `${(safeMs / 1000).toFixed(1)}s`;
  }
  return formatDuration(Math.round(safeMs / 1000));
}

function formatRangeDuration(startedAt, endedAt) {
  const start = toValidDate(startedAt);
  const end = toValidDate(endedAt);
  if (!start || !end) return null;
  return formatDurationMilliseconds(end.getTime() - start.getTime());
}

function formatTrialDuration(trial) {
  if (
    typeof trial?.duration_ms === "number" &&
    Number.isFinite(trial.duration_ms) &&
    trial.duration_ms >= 0
  ) {
    if (trial.duration_ms > 0) {
      return formatDurationMilliseconds(trial.duration_ms);
    }
    const fromRange = formatRangeDuration(trial.started_at, trial.ended_at);
    return fromRange && fromRange !== "0s" ? fromRange : "0s";
  }
  if (
    typeof trial?.duration_s === "number" &&
    Number.isFinite(trial.duration_s) &&
    trial.duration_s >= 0
  ) {
    if (trial.duration_s > 0) {
      return formatDurationMilliseconds(trial.duration_s * 1000);
    }
    const fromRange = formatRangeDuration(trial.started_at, trial.ended_at);
    return fromRange && fromRange !== "0s" ? fromRange : "0s";
  }
  return formatRangeDuration(trial?.started_at, trial?.ended_at);
}

function matchesTrialFilter(trial, filter) {
  switch (filter) {
    case SHARED_TRIAL_FILTER.PASSED:
      return trial.verdict === LIVE_TRIAL_VERDICT.PASSED;
    case SHARED_TRIAL_FILTER.FAILED:
      return trial.verdict === LIVE_TRIAL_VERDICT.FAILED;
    case SHARED_TRIAL_FILTER.NOT_SCORED:
      return trial.verdict === LIVE_TRIAL_VERDICT.UNMEASURED;
    case SHARED_TRIAL_FILTER.INTERRUPTED:
      return trial.state === LIVE_TRIAL_STATE.INTERRUPTED;
    case SHARED_TRIAL_FILTER.NOT_STARTED:
      return trial.state === LIVE_TRIAL_STATE.NOT_STARTED;
    case SHARED_TRIAL_FILTER.CRITICAL:
      return Boolean(trial.critical);
    case SHARED_TRIAL_FILTER.ALL:
    default:
      return true;
  }
}

function matchesTrialSearch(trial, query) {
  if (!query) return true;
  const normalized = query.trim().toLowerCase();
  if (!normalized) return true;
  const haystacks = [
    trial.scenario_name,
    trial.scenario_key,
    trial.persona_label,
    trial.ended_reason?.text,
  ];
  return haystacks.some(
    (value) =>
      typeof value === "string" && value.toLowerCase().includes(normalized),
  );
}

function FilterPill({ label, count, active, onClick }) {
  return (
    <Chip
      size="small"
      clickable
      variant={active ? "filled" : "outlined"}
      aria-pressed={active}
      onClick={onClick}
      label={`${label} ${count}`}
      sx={{
        borderColor: active ? "text.primary" : "divider",
        bgcolor: active ? "action.selected" : "background.paper",
        color: active ? "text.primary" : "text.secondary",
      }}
    />
  );
}

FilterPill.propTypes = {
  label: PropTypes.string.isRequired,
  count: PropTypes.number.isRequired,
  active: PropTypes.bool.isRequired,
  onClick: PropTypes.func.isRequired,
};

function SharedReportSkeleton() {
  return (
    <Box sx={{ minHeight: "100vh", bgcolor: "background.default" }}>
      <Box
        sx={{
          borderBottom: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
          py: 1.5,
          px: 3,
        }}
      >
        <Box sx={{ maxWidth: 1200, mx: "auto" }}>
          <Skeleton variant="text" width={240} height={24} />
        </Box>
      </Box>
      <Box sx={{ maxWidth: 1200, mx: "auto", px: 3, py: 3 }}>
        <Stack spacing={2.5}>
          <Skeleton variant="text" width={360} height={32} />
          <Skeleton variant="rounded" height={76} />
          <Skeleton variant="rounded" height={56} />
          <Skeleton variant="rounded" height={280} />
        </Stack>
      </Box>
    </Box>
  );
}

function SharedReportErrorScreen({ isNotFound, onRetry }) {
  const title = isNotFound
    ? RUN_SHARE_COPY.report.notFoundTitle
    : RUN_SHARE_COPY.report.loadErrorTitle;
  const description = isNotFound
    ? RUN_SHARE_COPY.report.notFoundDescription
    : RUN_SHARE_COPY.report.loadErrorDescription;

  return (
    <>
      <Helmet>
        <title>
          {isNotFound
            ? `${RUN_SHARE_COPY.report.documentTitlePrefix} — Not found`
            : RUN_SHARE_COPY.report.documentTitlePrefix}
        </title>
      </Helmet>
      <Box
        sx={{
          minHeight: "100vh",
          bgcolor: "background.default",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          px: 3,
        }}
      >
        <Box sx={{ maxWidth: 440, textAlign: "center", py: 4 }}>
          <Box
            sx={{
              width: 52,
              height: 52,
              borderRadius: "12px",
              bgcolor: "background.paper",
              border: "1px solid",
              borderColor: "divider",
              display: "inline-flex",
              alignItems: "center",
              justifyContent: "center",
              mb: 2,
            }}
          >
            <Iconify
              icon={
                isNotFound
                  ? "solar:link-broken-linear"
                  : "solar:danger-triangle-linear"
              }
              width={26}
              sx={{ color: "text.disabled" }}
            />
          </Box>
          <Typography
            component="h1"
            sx={{ fontSize: 16, fontWeight: 600, color: "text.primary", mb: 1 }}
          >
            {title}
          </Typography>
          <Typography sx={{ fontSize: 13, color: "text.secondary", mb: 2.5 }}>
            {description}
          </Typography>
          {!isNotFound && onRetry && (
            <Button
              size="small"
              variant="outlined"
              onClick={onRetry}
              startIcon={<Iconify icon="solar:refresh-linear" width={15} />}
            >
              {RUN_SHARE_COPY.report.retryButton}
            </Button>
          )}
        </Box>
      </Box>
    </>
  );
}

SharedReportErrorScreen.propTypes = {
  isNotFound: PropTypes.bool.isRequired,
  onRetry: PropTypes.func,
};

function OutcomeBar({ counts }) {
  const total = Math.max(0, Number(counts?.total) || 0);
  if (total === 0) return null;

  const segments = [
    { key: "passed", value: counts.passed || 0, color: "status.success.solid" },
    { key: "failed", value: counts.failed || 0, color: "status.danger.solid" },
    {
      key: "not_scored",
      value: counts.not_scored || 0,
      color: "text.disabled",
    },
    {
      key: "interrupted",
      value: counts.interrupted || 0,
      color: "status.warning.solid",
    },
    { key: "not_started", value: counts.not_started || 0, color: "divider" },
  ].filter((segment) => segment.value > 0);

  return (
    <Box
      role="img"
      aria-label={`Outcome breakdown: ${counts.passed} passed, ${counts.failed} failed, ${counts.not_scored} not scored, ${counts.interrupted} interrupted, ${counts.not_started} not started of ${total} total`}
      sx={{
        display: "flex",
        width: "100%",
        height: 6,
        borderRadius: "3px",
        overflow: "hidden",
        bgcolor: "action.hover",
        gap: "1px",
      }}
    >
      {segments.map((segment) => (
        <Box
          key={segment.key}
          sx={{
            flexGrow: segment.value,
            bgcolor: segment.color,
          }}
        />
      ))}
    </Box>
  );
}

OutcomeBar.propTypes = {
  counts: PropTypes.shape({
    total: PropTypes.number,
    passed: PropTypes.number,
    failed: PropTypes.number,
    not_scored: PropTypes.number,
    interrupted: PropTypes.number,
    not_started: PropTypes.number,
  }),
};

function CriticalScenariosBar({ critical }) {
  if (!critical || !critical.total) return null;
  const passed = Number(critical.passed) || 0;
  const failed = Number(critical.failed) || 0;
  const total = Number(critical.total) || 0;
  const remaining = Math.max(0, total - passed - failed);

  const iconName =
    failed > 0
      ? "solar:danger-triangle-linear"
      : passed === total
        ? "solar:shield-check-linear"
        : "solar:shield-linear";
  const iconColor =
    failed > 0
      ? "status.danger.fg"
      : passed === total
        ? "status.success.fg"
        : "text.secondary";

  return (
    <Section variant="panel" sx={{ bgcolor: "background.paper" }}>
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        flexWrap="wrap"
        gap={1}
        sx={{ mb: 1.25 }}
      >
        <Stack direction="row" alignItems="center" spacing={1}>
          <Iconify icon={iconName} width={16} sx={{ color: iconColor }} />
          <Typography
            sx={{ fontSize: 13, fontWeight: 600, color: "text.primary" }}
          >
            {RUN_SHARE_COPY.report.critical.title}
          </Typography>
        </Stack>
        <Stack direction="row" alignItems="center" spacing={1.5}>
          <Typography
            sx={{
              fontSize: 12,
              fontWeight: 500,
              color: "text.primary",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {RUN_SHARE_COPY.report.critical.passedOfTotal(passed, total)}
          </Typography>
          <Typography
            sx={{
              fontSize: 12,
              fontWeight: 500,
              color: failed > 0 ? "status.danger.fg" : "text.tertiary",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {RUN_SHARE_COPY.report.critical.failedCount(failed)}
          </Typography>
          {remaining > 0 && (
            <Typography
              sx={{
                fontSize: 12,
                color: "text.tertiary",
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {RUN_SHARE_COPY.report.critical.unscoredCount(remaining)}
            </Typography>
          )}
        </Stack>
      </Stack>

      <Box
        role="img"
        aria-label={`Critical scenarios: ${passed} passed, ${failed} failed, ${remaining} not evaluated of ${total}`}
        sx={{
          display: "flex",
          width: "100%",
          height: 6,
          borderRadius: "3px",
          overflow: "hidden",
          bgcolor: "action.hover",
          gap: "1px",
        }}
      >
        {passed > 0 && (
          <Box sx={{ flexGrow: passed, bgcolor: "status.success.solid" }} />
        )}
        {failed > 0 && (
          <Box sx={{ flexGrow: failed, bgcolor: "status.danger.solid" }} />
        )}
        {remaining > 0 && (
          <Box sx={{ flexGrow: remaining, bgcolor: "action.hover" }} />
        )}
      </Box>
    </Section>
  );
}

CriticalScenariosBar.propTypes = {
  critical: PropTypes.shape({
    total: PropTypes.number,
    passed: PropTypes.number,
    failed: PropTypes.number,
  }),
};

function StopHistorySection({ stops }) {
  if (!Array.isArray(stops) || stops.length === 0) return null;

  return (
    <Section
      variant="panel"
      title={RUN_SHARE_COPY.report.stops.title}
      sx={{ bgcolor: "background.paper" }}
    >
      <Stack spacing={1.25}>
        {stops.map((stop, index) => {
          const chipKey = stopChipOf(stop) || stop.status;
          const summaryLine = stopLiveLineOf(stop);
          const note = stopNoteOf(stop);
          const requestedLabel = stop.requested_at
            ? `${RUN_SHARE_COPY.report.stops.requestedAt} ${fDateTimeLocal(stop.requested_at)}`
            : null;
          const confirmedLabel = stop.confirmed_at
            ? `${RUN_SHARE_COPY.report.stops.confirmedAt} ${fDateTimeLocal(stop.confirmed_at)}`
            : null;
          const metaLine = [
            stop.provider || stop.kind || null,
            requestedLabel,
            confirmedLabel,
          ]
            .filter(Boolean)
            .join(" · ");

          return (
            <Box
              key={`${stop.requested_at || "stop"}-${index}`}
              sx={{
                p: 1.5,
                borderRadius: "6px",
                border: "1px solid",
                borderColor: "divider",
                bgcolor: "background.default",
              }}
            >
              <Stack
                direction="row"
                alignItems="center"
                justifyContent="space-between"
                flexWrap="wrap"
                gap={1}
                sx={{ mb: 0.75 }}
              >
                <StatusBadge status={chipKey} />
                {metaLine && (
                  <Typography sx={{ fontSize: 12, color: "text.tertiary" }}>
                    {metaLine}
                  </Typography>
                )}
              </Stack>
              {summaryLine && (
                <Typography sx={{ fontSize: 13, color: "text.primary" }}>
                  {summaryLine}
                </Typography>
              )}
              {note?.body && note.body !== summaryLine && (
                <Typography
                  sx={{ fontSize: 12, color: "text.secondary", mt: 0.5 }}
                >
                  {note.body}
                </Typography>
              )}
            </Box>
          );
        })}
      </Stack>
    </Section>
  );
}

StopHistorySection.propTypes = {
  stops: PropTypes.arrayOf(PropTypes.object),
};

export default function SharedRunReportPage({ token: tokenProp = null }) {
  const theme = useTheme();
  const params = useParams();
  const token = (tokenProp ?? params.token ?? "").trim();

  const [activeFilter, setActiveFilter] = useState(SHARED_TRIAL_FILTER.ALL);
  const [searchQuery, setSearchQuery] = useState("");
  const [page, setPage] = useState(0);
  const [rowsPerPage, setRowsPerPage] = useState(DEFAULT_ROWS_PER_PAGE);

  const { report, isLoading, isError, error, refetch } = useSharedRunReport(
    token,
    { enabled: Boolean(token) },
  );

  const trials = report?.trials ?? EMPTY_LIST;
  const counts = report?.counts ?? null;

  const filterCounts = useMemo(() => {
    const result = {
      [SHARED_TRIAL_FILTER.ALL]: trials.length,
      [SHARED_TRIAL_FILTER.PASSED]: 0,
      [SHARED_TRIAL_FILTER.FAILED]: 0,
      [SHARED_TRIAL_FILTER.NOT_SCORED]: 0,
      [SHARED_TRIAL_FILTER.INTERRUPTED]: 0,
      [SHARED_TRIAL_FILTER.NOT_STARTED]: 0,
      [SHARED_TRIAL_FILTER.CRITICAL]: 0,
    };
    for (const trial of trials) {
      if (trial.verdict === LIVE_TRIAL_VERDICT.PASSED) {
        result[SHARED_TRIAL_FILTER.PASSED] += 1;
      } else if (trial.verdict === LIVE_TRIAL_VERDICT.FAILED) {
        result[SHARED_TRIAL_FILTER.FAILED] += 1;
      } else if (trial.verdict === LIVE_TRIAL_VERDICT.UNMEASURED) {
        result[SHARED_TRIAL_FILTER.NOT_SCORED] += 1;
      }
      if (trial.state === LIVE_TRIAL_STATE.INTERRUPTED) {
        result[SHARED_TRIAL_FILTER.INTERRUPTED] += 1;
      } else if (trial.state === LIVE_TRIAL_STATE.NOT_STARTED) {
        result[SHARED_TRIAL_FILTER.NOT_STARTED] += 1;
      }
      if (trial.critical) {
        result[SHARED_TRIAL_FILTER.CRITICAL] += 1;
      }
    }
    return result;
  }, [trials]);

  const filteredTrials = useMemo(
    () =>
      trials.filter(
        (trial) =>
          matchesTrialFilter(trial, activeFilter) &&
          matchesTrialSearch(trial, searchQuery),
      ),
    [trials, activeFilter, searchQuery],
  );

  const clampedPage =
    filteredTrials.length === 0
      ? 0
      : Math.min(
          page,
          Math.max(0, Math.ceil(filteredTrials.length / rowsPerPage) - 1),
        );

  const visibleTrials = useMemo(
    () =>
      filteredTrials.slice(
        clampedPage * rowsPerPage,
        clampedPage * rowsPerPage + rowsPerPage,
      ),
    [filteredTrials, clampedPage, rowsPerPage],
  );

  if (!token) {
    return <SharedReportErrorScreen isNotFound />;
  }

  if (isLoading) {
    return <SharedReportSkeleton />;
  }

  if (isError || !report) {
    const status =
      error?.statusCode ?? error?.response?.status ?? error?.status;
    const isNotFound = !isError || status === 404 || status === 410;
    return (
      <SharedReportErrorScreen
        isNotFound={isNotFound}
        onRetry={isNotFound ? null : refetch}
      />
    );
  }

  const statusMeta = SHARED_RUN_STATUS_META[report.status] || {
    role: "neutral",
    label: report.status,
  };
  const ordinal = Number.isFinite(report.ordinal) ? report.ordinal : 1;
  const runAccent = dataColor(theme, Math.max(0, ordinal - 1));

  const scoredCount = (counts?.passed || 0) + (counts?.failed || 0);
  const passRate =
    scoredCount > 0
      ? Math.round(((counts?.passed || 0) / scoredCount) * 100)
      : null;
  const passRateRole =
    passRate === null
      ? "neutral"
      : counts.failed === 0
        ? "success"
        : counts.passed === 0
          ? "danger"
          : "neutral";

  const versions = report.versions || {};
  const versionParts = [
    versions.agent_label ? `agent ${versions.agent_label}` : null,
    versions.environment_label ? `env ${versions.environment_label}` : null,
    versions.suite_label ? `suite ${versions.suite_label}` : null,
  ].filter(Boolean);

  const runDuration = formatRangeDuration(report.started_at, report.ended_at);
  const sublineParts = [
    versionParts.length > 0 ? versionParts.join(" · ") : null,
    runDuration,
    counts
      ? RUN_SHARE_COPY.report.evaluatedOfTotal(counts.done, counts.total)
      : null,
  ].filter(Boolean);

  const sharedAtLabel = report.shared_at
    ? `${RUN_SHARE_COPY.report.sharedPrefix} ${fDateTimeLocal(report.shared_at)}`
    : null;
  const expiresAtLabel = report.expires_at
    ? `${RUN_SHARE_COPY.report.expiresPrefix} ${fDateLocal(report.expires_at)}`
    : null;

  const metricItems = counts
    ? [
        {
          key: "total",
          label: RUN_SHARE_COPY.report.metrics.total,
          value: counts.total,
        },
        {
          key: "done",
          label: RUN_SHARE_COPY.report.metrics.done,
          value: counts.done,
          hint: `${scoredCount} scored`,
        },
        {
          key: "passed",
          label: RUN_SHARE_COPY.report.metrics.passed,
          value: counts.passed,
          hint: passRate !== null ? `${passRate}% of scored` : undefined,
          hintRole: counts.passed > 0 ? "success" : "neutral",
        },
        {
          key: "failed",
          label: RUN_SHARE_COPY.report.metrics.failed,
          value: counts.failed,
          hintRole: counts.failed > 0 ? "danger" : "neutral",
        },
        {
          key: "not_scored",
          label: RUN_SHARE_COPY.report.metrics.notScored,
          value: counts.not_scored,
        },
        {
          key: "interrupted",
          label: RUN_SHARE_COPY.report.metrics.interrupted,
          value: counts.interrupted,
          hintRole: counts.interrupted > 0 ? "warning" : "neutral",
        },
        {
          key: "not_started",
          label: RUN_SHARE_COPY.report.metrics.notStarted,
          value: counts.not_started,
        },
      ]
    : [];

  const filterKeys = [
    SHARED_TRIAL_FILTER.ALL,
    SHARED_TRIAL_FILTER.PASSED,
    SHARED_TRIAL_FILTER.FAILED,
    SHARED_TRIAL_FILTER.NOT_SCORED,
    SHARED_TRIAL_FILTER.INTERRUPTED,
    SHARED_TRIAL_FILTER.NOT_STARTED,
    SHARED_TRIAL_FILTER.CRITICAL,
  ].filter(
    (filterKey) =>
      filterKey === SHARED_TRIAL_FILTER.ALL || filterCounts[filterKey] > 0,
  );

  const hasActiveFilters =
    activeFilter !== SHARED_TRIAL_FILTER.ALL || searchQuery.trim().length > 0;

  return (
    <>
      <Helmet>
        <title>
          {`${report.environment_name} · ${RUN_SHARE_COPY.report.runPrefix} ${ordinal} — ${RUN_SHARE_COPY.report.documentTitlePrefix}`}
        </title>
      </Helmet>

      <Box
        sx={{
          minHeight: "100vh",
          bgcolor: "background.default",
          pb: 6,
        }}
      >
        {/* Top public read-only bar */}
        <Box
          component="header"
          sx={{
            borderBottom: "1px solid",
            borderColor: "divider",
            bgcolor: "background.paper",
          }}
        >
          <Stack
            direction="row"
            alignItems="center"
            justifyContent="space-between"
            flexWrap="wrap"
            gap={1}
            sx={{ maxWidth: 1200, mx: "auto", px: 3, py: 1.5 }}
          >
            <Stack direction="row" alignItems="center" spacing={1.25}>
              <Iconify
                icon="solar:chart-2-linear"
                width={18}
                sx={{ color: "primary.main" }}
              />
              <Typography
                sx={{ fontSize: 13, fontWeight: 600, color: "text.primary" }}
              >
                {RUN_SHARE_COPY.report.brandLabel}
              </Typography>
              <StatusBadge
                role="neutral"
                variant="badge"
                dot={false}
                icon={<Iconify icon="solar:eye-linear" width={13} />}
                label={RUN_SHARE_COPY.report.readOnlyBadge}
              />
            </Stack>
            {(sharedAtLabel || expiresAtLabel) && (
              <Typography sx={{ fontSize: 12, color: "text.tertiary" }}>
                {[sharedAtLabel, expiresAtLabel].filter(Boolean).join(" · ")}
              </Typography>
            )}
          </Stack>
        </Box>

        {/* Main report content */}
        <Box component="main" sx={{ maxWidth: 1200, mx: "auto", px: 3, pt: 3 }}>
          <Stack spacing={2.5}>
            {/* Run header */}
            <Box
              sx={{
                p: 2.5,
                borderRadius: "8px",
                border: "1px solid",
                borderColor: "divider",
                bgcolor: "background.paper",
              }}
            >
              <Stack
                direction="row"
                alignItems="center"
                flexWrap="wrap"
                gap={1.25}
              >
                <Box
                  sx={{
                    width: 28,
                    height: 28,
                    borderRadius: "6px",
                    bgcolor: alpha(runAccent, 0.14),
                    color: runAccent,
                    display: "inline-flex",
                    alignItems: "center",
                    justifyContent: "center",
                    fontSize: 13,
                    fontWeight: 600,
                    fontVariantNumeric: "tabular-nums",
                    flexShrink: 0,
                  }}
                >
                  {ordinal}
                </Box>
                <Typography
                  component="h1"
                  sx={{
                    fontSize: 20,
                    lineHeight: "28px",
                    fontWeight: 600,
                    color: "text.primary",
                  }}
                >
                  {report.environment_name}
                </Typography>
                <Typography
                  sx={{
                    fontSize: 14,
                    fontWeight: 500,
                    color: "text.secondary",
                  }}
                >
                  {`${RUN_SHARE_COPY.report.runPrefix} ${ordinal}`}
                </Typography>
                <StatusBadge
                  status={report.status}
                  role={statusMeta.role}
                  label={statusMeta.label}
                />
                {passRate !== null ? (
                  <StatusBadge
                    variant="badge"
                    dot={false}
                    role={passRateRole}
                    label={`${passRate}% ${RUN_SHARE_COPY.report.passedSuffix}`}
                  />
                ) : (
                  <StatusBadge
                    variant="dot"
                    role="neutral"
                    label={RUN_SHARE_COPY.report.noScoredTrials}
                  />
                )}
              </Stack>

              {sublineParts.length > 0 && (
                <Typography
                  sx={{
                    fontSize: 12,
                    color: "text.secondary",
                    mt: 1,
                  }}
                >
                  {sublineParts.join(" · ")}
                </Typography>
              )}

              {counts && (
                <Box sx={{ mt: 2 }}>
                  <OutcomeBar counts={counts} />
                </Box>
              )}
            </Box>

            {/* Additive counts */}
            {metricItems.length > 0 && (
              <MetricStrip
                items={metricItems}
                wrap
                sx={{ bgcolor: "background.paper" }}
              />
            )}

            {/* Critical scenarios bar */}
            <CriticalScenariosBar critical={report.critical} />

            {/* Stop history */}
            <StopHistorySection stops={report.stops} />

            {/* Trials table */}
            <Section
              variant="panel"
              title={`${RUN_SHARE_COPY.report.trials.title} (${trials.length})`}
              sx={{ bgcolor: "background.paper" }}
            >
              {trials.length === 0 ? (
                <EmptyState
                  variant="first-run"
                  icon="solar:document-text-linear"
                  title={RUN_SHARE_COPY.report.trials.emptyTitle}
                  description={RUN_SHARE_COPY.report.trials.emptyDescription}
                />
              ) : (
                <>
                  <Stack
                    direction={{ xs: "column", md: "row" }}
                    alignItems={{ xs: "stretch", md: "center" }}
                    justifyContent="space-between"
                    gap={1.5}
                    sx={{ mb: 2 }}
                  >
                    <Stack direction="row" flexWrap="wrap" gap={0.75}>
                      {filterKeys.map((filterKey) => (
                        <FilterPill
                          key={filterKey}
                          label={
                            RUN_SHARE_COPY.report.trials.filters[filterKey]
                          }
                          count={filterCounts[filterKey]}
                          active={activeFilter === filterKey}
                          onClick={() => {
                            setActiveFilter(filterKey);
                            setPage(0);
                          }}
                        />
                      ))}
                    </Stack>

                    <TextField
                      size="small"
                      placeholder={
                        RUN_SHARE_COPY.report.trials.searchPlaceholder
                      }
                      value={searchQuery}
                      onChange={(event) => {
                        setSearchQuery(event.target.value);
                        setPage(0);
                      }}
                      sx={{ minWidth: { md: 280 } }}
                      InputProps={{
                        startAdornment: (
                          <InputAdornment position="start">
                            <Iconify
                              icon="solar:magnifer-linear"
                              width={16}
                              sx={{ color: "text.disabled" }}
                            />
                          </InputAdornment>
                        ),
                      }}
                    />
                  </Stack>

                  {filteredTrials.length === 0 ? (
                    <EmptyState
                      variant="no-results"
                      title={RUN_SHARE_COPY.report.trials.noMatchTitle}
                      description={
                        RUN_SHARE_COPY.report.trials.noMatchDescription
                      }
                      onClearFilters={
                        hasActiveFilters
                          ? () => {
                              setActiveFilter(SHARED_TRIAL_FILTER.ALL);
                              setSearchQuery("");
                            }
                          : undefined
                      }
                    />
                  ) : (
                    <TableContainer
                      sx={{
                        border: "1px solid",
                        borderColor: "divider",
                        borderRadius: "8px",
                        overflowX: "auto",
                      }}
                    >
                      <Table size="small">
                        <TableHead>
                          <TableRow sx={{ bgcolor: "background.default" }}>
                            <TableCell
                              sx={{
                                fontSize: 12,
                                fontWeight: 500,
                                color: "text.secondary",
                              }}
                            >
                              {RUN_SHARE_COPY.report.trials.columns.scenario}
                            </TableCell>
                            <TableCell
                              sx={{
                                fontSize: 12,
                                fontWeight: 500,
                                color: "text.secondary",
                              }}
                            >
                              {RUN_SHARE_COPY.report.trials.columns.state}
                            </TableCell>
                            <TableCell
                              sx={{
                                fontSize: 12,
                                fontWeight: 500,
                                color: "text.secondary",
                              }}
                            >
                              {RUN_SHARE_COPY.report.trials.columns.verdict}
                            </TableCell>
                            <TableCell
                              align="right"
                              sx={{
                                fontSize: 12,
                                fontWeight: 500,
                                color: "text.secondary",
                              }}
                            >
                              {RUN_SHARE_COPY.report.trials.columns.turns}
                            </TableCell>
                            <TableCell
                              align="right"
                              sx={{
                                fontSize: 12,
                                fontWeight: 500,
                                color: "text.secondary",
                              }}
                            >
                              {RUN_SHARE_COPY.report.trials.columns.duration}
                            </TableCell>
                            <TableCell
                              sx={{
                                fontSize: 12,
                                fontWeight: 500,
                                color: "text.secondary",
                              }}
                            >
                              {RUN_SHARE_COPY.report.trials.columns.notes}
                            </TableCell>
                          </TableRow>
                        </TableHead>
                        <TableBody>
                          {visibleTrials.map((trial) => {
                            const stateMeta = SHARED_TRIAL_STATE_META[
                              trial.state
                            ] || { role: "neutral", label: trial.state };
                            const verdictMeta = trial.verdict
                              ? SHARED_TRIAL_VERDICT_META[trial.verdict] || {
                                  role: "neutral",
                                  label: trial.verdict,
                                }
                              : null;
                            const durationText = formatTrialDuration(trial);
                            const trialMeta = [
                              trial.persona_label,
                              Number.isFinite(trial.trial_index)
                                ? `${RUN_SHARE_COPY.report.trials.trialIndexPrefix} ${trial.trial_index}`
                                : null,
                            ]
                              .filter(Boolean)
                              .join(" · ");

                            return (
                              <TableRow
                                key={
                                  trial.call_execution_id ||
                                  `${trial.scenario_key}-${trial.trial_index}`
                                }
                                sx={{
                                  "&:last-child td": { borderBottom: 0 },
                                }}
                              >
                                <TableCell sx={{ py: 1.25 }}>
                                  <Stack
                                    direction="row"
                                    alignItems="center"
                                    spacing={1}
                                  >
                                    <Typography
                                      sx={{
                                        fontSize: 13,
                                        fontWeight: 500,
                                        color: "text.primary",
                                      }}
                                    >
                                      {trial.scenario_name}
                                    </Typography>
                                    {trial.critical && (
                                      <StatusBadge
                                        variant="badge"
                                        size="sm"
                                        role="warning"
                                        dot={false}
                                        label={
                                          RUN_SHARE_COPY.report.trials
                                            .criticalBadge
                                        }
                                      />
                                    )}
                                  </Stack>
                                  {trialMeta && (
                                    <Typography
                                      sx={{
                                        fontSize: 12,
                                        color: "text.tertiary",
                                        mt: 0.25,
                                      }}
                                    >
                                      {trialMeta}
                                    </Typography>
                                  )}
                                </TableCell>
                                <TableCell sx={{ py: 1.25 }}>
                                  <StatusBadge
                                    status={trial.state}
                                    role={stateMeta.role}
                                    label={stateMeta.label}
                                    variant={
                                      trial.state ===
                                      LIVE_TRIAL_STATE.INTERRUPTED
                                        ? "badge"
                                        : "dot"
                                    }
                                  />
                                </TableCell>
                                <TableCell sx={{ py: 1.25 }}>
                                  {verdictMeta ? (
                                    <StatusBadge
                                      status={trial.verdict}
                                      role={verdictMeta.role}
                                      label={verdictMeta.label}
                                    />
                                  ) : (
                                    <Typography
                                      sx={{
                                        fontSize: 12,
                                        color: "text.disabled",
                                      }}
                                    >
                                      —
                                    </Typography>
                                  )}
                                </TableCell>
                                <TableCell
                                  align="right"
                                  sx={{
                                    py: 1.25,
                                    fontSize: 12,
                                    color: "text.primary",
                                    fontVariantNumeric: "tabular-nums",
                                  }}
                                >
                                  {trial.turn_count ?? 0}
                                </TableCell>
                                <TableCell
                                  align="right"
                                  sx={{
                                    py: 1.25,
                                    fontSize: 12,
                                    color: "text.secondary",
                                    fontVariantNumeric: "tabular-nums",
                                    whiteSpace: "nowrap",
                                  }}
                                >
                                  {durationText || "—"}
                                </TableCell>
                                <TableCell sx={{ py: 1.25, maxWidth: 320 }}>
                                  <Typography
                                    sx={{
                                      fontSize: 12,
                                      color: trial.ended_reason?.text
                                        ? "text.secondary"
                                        : "text.disabled",
                                    }}
                                  >
                                    {trial.ended_reason?.text || "—"}
                                  </Typography>
                                </TableCell>
                              </TableRow>
                            );
                          })}
                        </TableBody>
                      </Table>
                      {filteredTrials.length > DEFAULT_ROWS_PER_PAGE && (
                        <TablePagination
                          component="div"
                          count={filteredTrials.length}
                          page={clampedPage}
                          onPageChange={(_, nextPage) => setPage(nextPage)}
                          rowsPerPage={rowsPerPage}
                          rowsPerPageOptions={ROWS_PER_PAGE_OPTIONS}
                          onRowsPerPageChange={(event) => {
                            setRowsPerPage(Number(event.target.value));
                            setPage(0);
                          }}
                        />
                      )}
                    </TableContainer>
                  )}
                </>
              )}
            </Section>
          </Stack>
        </Box>
      </Box>
    </>
  );
}

SharedRunReportPage.propTypes = {
  token: PropTypes.string,
};
