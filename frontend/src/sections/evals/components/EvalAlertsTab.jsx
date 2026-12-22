import React, { useMemo } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Chip,
  Skeleton,
  Stack,
  Typography,
} from "@mui/material";
import { useQuery } from "@tanstack/react-query";
import { formatDistanceToNow } from "date-fns";
import { useNavigate } from "react-router-dom";
import Iconify from "src/components/iconify";
import axios, { endpoints } from "src/utils/axios";
import { paths } from "src/routes/paths";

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

function statusChipProps(monitor) {
  if (monitor?.is_mute) {
    return { label: "Muted", color: "default", variant: "outlined" };
  }
  if (monitor?.status === "triggered") {
    return { label: "Triggered", color: "error", variant: "soft" };
  }
  if (monitor?.status === "needs_project") {
    return { label: "Needs project", color: "warning", variant: "soft" };
  }
  return { label: "Healthy", color: "success", variant: "soft" };
}

const EvalAlertsTab = ({ evalName = "" }) => {
  const navigate = useNavigate();
  const listEndpoint = endpoints?.project?.getMonitorList;

  const {
    data: monitors = [],
    isLoading,
    isError,
    refetch,
  } = useQuery({
    queryKey: ["eval-template-alerts", evalName],
    queryFn: async () => {
      const res = await axios.get(listEndpoint(), {
        params: {
          metric_type: "evaluation_metrics",
          page_number: 0,
          page_size: 100,
        },
      });
      return res?.data?.result?.table ?? [];
    },
    enabled: Boolean(evalName && typeof listEndpoint === "function"),
    meta: { errorHandled: true },
  });

  const matchingAlerts = useMemo(
    () => filterAlertsForEval(monitors, evalName),
    [monitors, evalName],
  );

  const handleCreateAlert = () => {
    navigate(buildEvalAlertCreateUrl(evalName));
  };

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
          <Typography variant="subtitle1" color="text.primary">
            Alerts for this evaluation
          </Typography>
          <Typography variant="body2" color="text.secondary">
            Monitors tracking evaluation metrics for{" "}
            {evalName || "this template"}.
          </Typography>
        </Box>
        <Button
          variant="contained"
          size="small"
          startIcon={<Iconify icon="solar:bell-bing-bold" width={16} />}
          onClick={handleCreateAlert}
        >
          Create alert
        </Button>
      </Stack>

      {isLoading ? (
        <Stack spacing={1.25} data-testid="eval-alerts-loading">
          <Skeleton variant="rounded" height={64} />
          <Skeleton variant="rounded" height={64} />
        </Stack>
      ) : isError ? (
        <Box
          sx={{
            p: 3,
            borderRadius: 1.5,
            border: "1px solid",
            borderColor: "divider",
            bgcolor: "background.paper",
            textAlign: "center",
          }}
        >
          <Typography variant="body2" color="text.secondary" sx={{ mb: 1.5 }}>
            Could not load alerts for this evaluation.
          </Typography>
          <Button variant="outlined" size="small" onClick={() => refetch()}>
            Retry
          </Button>
        </Box>
      ) : matchingAlerts.length === 0 ? (
        <Box
          data-testid="eval-alerts-empty"
          sx={{
            p: 4,
            borderRadius: 1.5,
            border: "1px dashed",
            borderColor: "divider",
            bgcolor: "background.neutral",
            textAlign: "center",
          }}
        >
          <Iconify
            icon="solar:bell-off-linear"
            width={28}
            sx={{ color: "text.disabled", mb: 1 }}
          />
          <Typography variant="subtitle2" color="text.primary" sx={{ mb: 0.5 }}>
            No alerts configured yet
          </Typography>
          <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
            Get notified on Slack, email, or webhook when this evaluation
            crosses a threshold.
          </Typography>
          <Button
            variant="outlined"
            size="small"
            startIcon={<Iconify icon="solar:bell-bing-bold" width={16} />}
            onClick={handleCreateAlert}
          >
            Create alert
          </Button>
        </Box>
      ) : (
        <Stack spacing={1} data-testid="eval-alerts-list">
          {matchingAlerts.map((monitor) => {
            const chip = statusChipProps(monitor);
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
                }}
              >
                <Box sx={{ minWidth: 0 }}>
                  <Typography variant="subtitle2" color="text.primary" noWrap>
                    {monitor.name}
                  </Typography>
                  <Typography variant="caption" color="text.secondary" noWrap>
                    {monitor.metric_type} · {monitor.no_of_alerts ?? 0} triggers
                    {" · "}
                    {formatLastTriggered(monitor.last_triggered)}
                  </Typography>
                </Box>
                <Stack direction="row" alignItems="center" spacing={1}>
                  <Chip
                    size="small"
                    label={chip.label}
                    color={chip.color}
                    variant={chip.variant}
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
        </Stack>
      )}
    </Box>
  );
};

EvalAlertsTab.propTypes = {
  evalName: PropTypes.string,
};

export default EvalAlertsTab;
