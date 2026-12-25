import React, { useMemo } from "react";
import PropTypes from "prop-types";
import { Box, Button, Stack, Tooltip, Typography } from "@mui/material";
import { useQuery } from "@tanstack/react-query";
import { formatDistanceToNow } from "date-fns";
import { useNavigate } from "react-router-dom";
import ContentSkeleton from "src/components/content-skeleton";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import axios, { endpoints } from "src/utils/axios";
import { paths } from "src/routes/paths";
import {
  VIEWER_CANT_CREATE_ALERTS,
  useCanCreateAlerts,
} from "src/sections/projects/runPermission";

export function buildEvalAlertCreateUrl(evalName) {
  const params = new URLSearchParams({
    create: "1",
    metric_type: "evaluation_metrics",
  });
  const trimmed = typeof evalName === "string" ? evalName.trim() : "";
  if (trimmed) {
    params.set("metric", trimmed);
  }
  return `${paths.dashboard.alerts}?${params.toString()}`;
}

export function filterAlertsForEval(monitors, evalName) {
  if (!Array.isArray(monitors)) return [];
  const target =
    typeof evalName === "string" ? evalName.trim().toLowerCase() : "";
  if (!target) return [];
  return monitors.filter((monitor) => {
    const label =
      typeof monitor?.metric_type === "string"
        ? monitor.metric_type.trim().toLowerCase()
        : "";
    if (!label) return false;
    return label === target || label.startsWith(`${target} (`);
  });
}

function formatLastTriggered(timestamp) {
  if (!timestamp) return "Never triggered";
  const parsed = new Date(timestamp);
  if (Number.isNaN(parsed.getTime())) return "Never triggered";
  return formatDistanceToNow(parsed, { addSuffix: true });
}

function statusBadgeProps(monitor) {
  if (monitor?.is_mute) {
    return { label: "Muted", role: "neutral" };
  }
  if (monitor?.status === "triggered") {
    return { label: "Triggered", role: "danger" };
  }
  if (monitor?.status === "needs_project") {
    return { label: "Needs project", role: "warning" };
  }
  return { label: "Healthy", role: "success" };
}

const EvalAlertsTab = ({ evalName = "" }) => {
  const navigate = useNavigate();
  const listEndpoint = endpoints?.project?.getMonitorList;

  const {
    data: queryResult,
    isLoading,
    isFetching,
    isError,
    refetch,
  } = useQuery({
    queryKey: ["eval-template-alerts", evalName],
    queryFn: async ({ signal }) => {
      const res = await axios.get(listEndpoint(), {
        signal,
        params: {
          metric_type: "evaluation_metrics",
          page_number: 0,
          page_size: 100,
        },
      });
      const table = res?.data?.result?.table ?? [];
      const totalRows = res?.data?.result?.metadata?.total_rows ?? table.length;
      return { monitors: table, totalRows };
    },
    enabled: Boolean(evalName && typeof listEndpoint === "function"),
    meta: { errorHandled: true },
  });

  const monitors = queryResult?.monitors ?? [];
  const totalRows = queryResult?.totalRows ?? monitors.length;
  const isTruncated = totalRows > monitors.length;

  const matchingAlerts = useMemo(
    () => filterAlertsForEval(monitors, evalName),
    [monitors, evalName],
  );

  const canCreateAlerts = useCanCreateAlerts();

  const handleCreateAlert = () => {
    navigate(buildEvalAlertCreateUrl(evalName));
  };

  const showHeaderAction = isLoading || isError || matchingAlerts.length > 0;

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 2,
        height: "100%",
        overflow: "auto",
        pb: 2,
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        flexWrap="wrap"
        gap={1.5}
      >
        <Box>
          <Typography variant="m3" component="h2" color="text.primary">
            Alerts for this evaluation
          </Typography>
          <Typography variant="s2" color="text.secondary">
            Monitors tracking evaluation metrics for{" "}
            {evalName || "this template"}.
          </Typography>
        </Box>
        {showHeaderAction && (
          <Tooltip title={canCreateAlerts ? "" : VIEWER_CANT_CREATE_ALERTS}>
            <span>
              <Button
                variant="contained"
                size="small"
                disabled={!canCreateAlerts}
                startIcon={<Iconify icon="solar:bell-bing-linear" width={16} />}
                onClick={handleCreateAlert}
              >
                Create alert
              </Button>
            </span>
          </Tooltip>
        )}
      </Stack>

      {isLoading ? (
        <Box data-testid="eval-alerts-loading">
          <ContentSkeleton variant="rows" rows={3} label="Loading alerts" />
        </Box>
      ) : isError ? (
        <ErrorState
          title="Could not load alerts"
          detail="Check your connection and try again."
          onRetry={() => refetch()}
          retrying={isFetching}
        />
      ) : matchingAlerts.length === 0 ? (
        <Box data-testid="eval-alerts-empty">
          <EmptyState
            variant="first-run"
            icon="solar:bell-off-linear"
            title="No alerts yet"
            description="Get notified on Slack, email, or webhook when this evaluation crosses a threshold."
            action={
              <Tooltip title={canCreateAlerts ? "" : VIEWER_CANT_CREATE_ALERTS}>
                <span>
                  <Button
                    variant="contained"
                    size="small"
                    disabled={!canCreateAlerts}
                    startIcon={
                      <Iconify icon="solar:bell-bing-linear" width={16} />
                    }
                    onClick={handleCreateAlert}
                  >
                    Create alert
                  </Button>
                </span>
              </Tooltip>
            }
          />
        </Box>
      ) : (
        <Stack spacing={1} data-testid="eval-alerts-list">
          {matchingAlerts.map((monitor) => {
            const badge = statusBadgeProps(monitor);
            return (
              <Box
                key={monitor.id}
                role="button"
                tabIndex={0}
                onClick={() => navigate(paths.dashboard.alerts)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    navigate(paths.dashboard.alerts);
                  }
                }}
                sx={{
                  p: 1.75,
                  borderRadius: 1.5,
                  border: "1px solid",
                  borderColor: "divider",
                  bgcolor: "background.paper",
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  gap: 2,
                  cursor: "pointer",
                  transition: "background-color 120ms ease",
                  "&:hover": {
                    bgcolor: "action.hover",
                  },
                  "&:focus-visible": {
                    outline: "2px solid",
                    outlineColor: "border.focus",
                    outlineOffset: 2,
                  },
                }}
              >
                <Box sx={{ minWidth: 0 }}>
                  <Typography variant="s1" color="text.primary" noWrap>
                    {monitor.name}
                  </Typography>
                  <Typography variant="s3" color="text.secondary" noWrap>
                    {monitor.metric_type} · {monitor.no_of_alerts ?? 0} triggers
                    {" · "}
                    {formatLastTriggered(monitor.last_triggered)}
                  </Typography>
                </Box>
                <Stack direction="row" alignItems="center" spacing={1}>
                  <StatusBadge
                    role={badge.role}
                    label={badge.label}
                    size="sm"
                  />
                  <Iconify
                    icon="solar:alt-arrow-right-linear"
                    width={16}
                    sx={{ color: "text.disabled" }}
                  />
                </Stack>
              </Box>
            );
          })}
          {isTruncated && (
            <Typography
              variant="s3"
              color="text.secondary"
              data-testid="eval-alerts-truncated"
              sx={{ pt: 0.5 }}
            >
              Showing alerts from the first {monitors.length} of {totalRows}{" "}
              evaluation monitors. Open Alerts to view all.
            </Typography>
          )}
        </Stack>
      )}
    </Box>
  );
};

EvalAlertsTab.propTypes = {
  evalName: PropTypes.string,
};

export default EvalAlertsTab;
