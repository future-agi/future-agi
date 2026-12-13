/* eslint-disable react/prop-types */
import StatusBadge from "src/components/status-badge/StatusBadge";
import React, { useState, useMemo, useCallback } from "react";
import { useNavigate, useParams } from "react-router-dom";
import {
  Box,
  Typography,
  Stack,
  Tab,
  Tabs,
  Grid,
  LinearProgress,
  Table,
  TableBody,
  TableCell,
  Tooltip,
  TableContainer,
  TableHead,
  TableRow,
  Chip,
  Skeleton,
  IconButton,
} from "@mui/material";
import Section from "src/components/section";
import MetricStrip from "src/components/metric-strip";
import Iconify from "src/components/iconify";
import { LoadingScreen } from "src/components/loading-screen";
import SectionHeader from "../components/SectionHeader";
import { GATEWAY_ICONS } from "../constants/gatewayIcons";
import { enqueueSnackbar } from "notistack";
import { useQuery } from "@tanstack/react-query";
import axiosInstance, { endpoints } from "src/utils/axios";
import {
  useGatewayConfig,
  useRemoveBudget,
} from "../providers/hooks/useGatewayConfig";
import { useAnalyticsOverview } from "../analytics/hooks/useAnalyticsOverview";
import { useGatewayContext } from "../context/useGatewayContext";

import SetBudgetDialog from "./SetBudgetDialog";
import {
  canonicalBudgetPeriod,
  useBudgetSpend,
} from "./hooks/useBudgetSpend";
import { val } from "../utils/analyticsHelpers";
import {
  formatCost,
  isUnpriced,
  UNPRICED_LABEL,
  UNPRICED_TOOLTIP,
} from "../utils/formatters";

const CHIP_ROLE = {
  success: "success",
  warning: "warning",
  error: "danger",
  info: "info",
  primary: "discovery",
  secondary: "discovery",
  default: "neutral",
};

const TAB_SLUGS = ["dashboard", "config", "access", "audit"];

function tabSlugToIndex(slug) {
  const idx = TAB_SLUGS.indexOf(slug);
  return idx >= 0 ? idx : 0;
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

// Config-level keys inside the budgets JSON blob — these are flags/settings, NOT budget levels
const BUDGET_CONFIG_KEYS = new Set([
  "enabled",
  "default_period",
  "defaultPeriod",
  "org_period",
  "orgPeriod",
  "warn_threshold",
  "warnThreshold",
]);

// Friendly labels for budget level keys
const BUDGET_LEVEL_LABELS = {
  org_limit: "Organization",
  orgLimit: "Organization",
  hard_limit: "Hard Limit",
  hardLimit: "Hard Limit",
};

function getBudgetLevelLabel(level) {
  return BUDGET_LEVEL_LABELS[level] || level;
}

function getBudgetValue(budget, snakeKey, camelKey = snakeKey) {
  return budget?.[snakeKey] ?? budget?.[camelKey];
}

function getBudgetAction(budget) {
  return (
    budget?.action ||
    budget?.action_mode ||
    budget?.on_exceed ||
    budget?.onExceed ||
    "warn"
  );
}

function extractBudgets(config) {
  const budgets = config?.budgets || config?.budget || {};
  if (typeof budgets !== "object") return [];
  if (Array.isArray(budgets)) return budgets;

  // Filter out config flags, only keep actual budget levels.
  // Budget values are either numbers (the limit) or objects (full config).
  // Strings/booleans are config flags or derived metadata, not budgets.
  return Object.entries(budgets)
    .filter(
      ([key, val]) =>
        !BUDGET_CONFIG_KEYS.has(key) &&
        (typeof val === "number" || (typeof val === "object" && val !== null)),
    )
    .map(([level, cfg]) => ({
      level,
      ...(typeof cfg === "object" ? cfg : { limit: cfg }),
    }));
}

function extractRBAC(config) {
  const rbac = config?.rbac || config?.roles || {};
  if (Array.isArray(rbac)) return rbac;
  if (typeof rbac === "object") {
    return Object.entries(rbac).map(([role, cfg]) => ({
      role,
      ...(typeof cfg === "object" ? cfg : { description: String(cfg) }),
    }));
  }
  return [];
}

// ---------------------------------------------------------------------------
// Budget Dashboard Tab
// ---------------------------------------------------------------------------

const ORG_BUDGET_LEVELS = new Set([
  "org_limit",
  "orgLimit",
  "org",
  "hard_limit",
  "hardLimit",
]);

function resolveEnforcedBudgetSpend(budget, budgetConfig, spendByPeriod) {
  const explicit = getBudgetValue(budget, "spent");
  const explicitNum =
    explicit !== undefined && explicit !== null && Number.isFinite(Number(explicit))
      ? Number(explicit)
      : null;

  const period = canonicalBudgetPeriod(
    getBudgetValue(budget, "period") ||
      budgetConfig?.org_period ||
      budgetConfig?.orgPeriod ||
      budgetConfig?.default_period ||
      budgetConfig?.defaultPeriod ||
      "monthly",
  );
  const summary = spendByPeriod?.[period];
  if (!summary) return explicitNum ?? 0;

  const level = budget?.level || budget?.name || "";
  if (ORG_BUDGET_LEVELS.has(level)) {
    const live = Number(summary.total_spend ?? 0);
    return explicitNum !== null ? Math.max(explicitNum, live) : live;
  }
  if (level === "per_key" || level === "keys") {
    const live = Object.values(summary.per_key || {}).reduce(
      (sum, v) => sum + Number(v || 0),
      0,
    );
    return explicitNum !== null ? Math.max(explicitNum, live) : live;
  }
  if (level === "per_user" || level === "users") {
    const live = Object.values(summary.per_user || {}).reduce(
      (sum, v) => sum + Number(v || 0),
      0,
    );
    return explicitNum !== null ? Math.max(explicitNum, live) : live;
  }
  if (level === "per_model" || level === "models") {
    const live = Object.values(summary.per_model || {}).reduce(
      (sum, v) => sum + Number(v || 0),
      0,
    );
    return explicitNum !== null ? Math.max(explicitNum, live) : live;
  }
  return explicitNum ?? Number(summary.total_spend ?? 0);
}

const BudgetDashboardTab = ({
  budgets: rawBudgets,
  budgetConfig,
  overview,
  gatewayId,
}) => {
  const navigate = useNavigate();
  const totalSpend = Number(val(overview?.total_cost) ?? 0);
  const totalRequests = Number(val(overview?.total_requests) ?? 0);
  const removeBudget = useRemoveBudget();
  const [removedLevels, setRemovedLevels] = useState(new Set());

  const budgets = useMemo(
    () => rawBudgets.filter((b) => !removedLevels.has(b.level || b.name)),
    [rawBudgets, removedLevels],
  );

  const budgetPeriods = useMemo(
    () =>
      budgets.map(
        (b) =>
          getBudgetValue(b, "period") ||
          budgetConfig?.org_period ||
          budgetConfig?.orgPeriod ||
          budgetConfig?.default_period ||
          budgetConfig?.defaultPeriod ||
          "monthly",
      ),
    [budgets, budgetConfig],
  );
  const { data: spendByPeriod } = useBudgetSpend(budgetPeriods);

  const handleRemoveBudget = (level) => {
    // Optimistic: hide immediately
    setRemovedLevels((prev) => new Set([...prev, level]));
    removeBudget.mutate(
      { gatewayId, level },
      {
        onSuccess: () => {
          enqueueSnackbar(`Budget "${level}" removed`, { variant: "success" });
        },
        onError: () => {
          // Rollback: show it again
          setRemovedLevels((prev) => {
            const next = new Set(prev);
            next.delete(level);
            return next;
          });
          enqueueSnackbar("Failed to remove budget", { variant: "error" });
        },
      },
    );
  };

  return (
    <Stack spacing={3}>
      <MetricStrip
        items={[
          { label: "Total spend", value: formatCost(totalSpend) },
          { label: "Budget levels", value: budgets.length },
          { label: "Requests", value: totalRequests.toLocaleString() },
          {
            label: "Avg cost/request",
            value:
              totalRequests > 0
                ? formatCost(totalSpend / totalRequests)
                : "$0.00",
          },
        ]}
      />

      {/* Budget utilization */}
      <Section variant="panel">
        <Typography variant="h6" mb={2}>
          Budget Utilization
        </Typography>
        {budgets.length > 0 ? (
          <Stack spacing={2}>
            {budgets.map((b, idx) => {
              const limit = Number(
                getBudgetValue(b, "limit") ??
                  getBudgetValue(b, "max") ??
                  getBudgetValue(b, "hard_cap", "hardCap") ??
                  0,
              );
              const spent = resolveEnforcedBudgetSpend(
                b,
                budgetConfig,
                spendByPeriod,
              );
              const pct = limit > 0 ? Math.min((spent / limit) * 100, 100) : 0;
              return (
                <Box key={b.level || b.name || idx}>
                  <Stack
                    direction="row"
                    justifyContent="space-between"
                    alignItems="center"
                    mb={0.5}
                  >
                    <Typography
                      variant="body2"
                      fontWeight={500}
                      sx={{
                        cursor: "pointer",
                        "&:hover": {
                          textDecoration: "underline",
                          color: "primary.main",
                        },
                      }}
                      onClick={() =>
                        navigate(
                          `/dashboard/gateway/analytics?tab=cost&budget=${encodeURIComponent(b.level || b.name || "")}`,
                        )
                      }
                    >
                      {getBudgetLevelLabel(b.level || b.name) ||
                        `Budget ${idx + 1}`}
                    </Typography>
                    <Stack direction="row" spacing={1} alignItems="center">
                      <Typography variant="body2" color="text.secondary">
                        {formatCost(spent)} /{" "}
                        {limit > 0 ? formatCost(limit) : "No limit"}
                      </Typography>
                      <IconButton
                        size="small"
                        color="error"
                        onClick={() => handleRemoveBudget(b.level || b.name)}
                        title="Remove budget"
                      >
                        <Iconify
                          icon="solar:trash-bin-trash-linear"
                          width={16}
                        />
                      </IconButton>
                    </Stack>
                  </Stack>
                  <LinearProgress
                    variant="determinate"
                    value={pct}
                    color={
                      pct >= 90 ? "error" : pct >= 70 ? "warning" : "primary"
                    }
                    sx={{ height: 8, borderRadius: 1 }}
                  />
                </Box>
              );
            })}
          </Stack>
        ) : (
          <Typography variant="body2" color="text.secondary">
            No budget limits configured. Click &quot;Set Budget&quot; above to
            add spending limits.
          </Typography>
        )}
      </Section>
    </Stack>
  );
};

// ---------------------------------------------------------------------------
// Budget Config Tab
// ---------------------------------------------------------------------------

const BudgetConfigTab = ({ config }) => {
  const entries = extractBudgets(config);

  return (
    <Stack spacing={2}>
      {entries.length > 0 ? (
        entries.map((budget, idx) => {
          const level = budget.level || budget.name || `Budget ${idx + 1}`;
          const hardCap =
            getBudgetValue(budget, "hard_cap", "hardCap") ??
            getBudgetValue(budget, "max");
          const alertThreshold = getBudgetValue(
            budget,
            "alert_threshold",
            "alertThreshold",
          );
          const resetDay = getBudgetValue(budget, "reset_day", "resetDay");
          return (
            <Section variant="panel" key={level}>
              <Stack
                direction="row"
                justifyContent="space-between"
                alignItems="center"
                mb={1.5}
              >
                <Typography variant="h6">
                  {getBudgetLevelLabel(level)}
                </Typography>
                <Chip
                  label={getBudgetAction(budget)}
                  color={
                    getBudgetAction(budget) === "block"
                      ? "error"
                      : getBudgetAction(budget) === "throttle"
                        ? "warning"
                        : "info"
                  }
                  size="small"
                  variant="outlined"
                />
              </Stack>
              <Stack spacing={0.75}>
                {budget.limit != null && (
                  <Stack direction="row" spacing={2}>
                    <Typography
                      variant="body2"
                      color="text.secondary"
                      sx={{ minWidth: 140 }}
                    >
                      Limit
                    </Typography>
                    <Typography
                      variant="body2"
                      sx={{ fontFamily: "monospace" }}
                    >
                      {formatCost(budget.limit)}
                    </Typography>
                  </Stack>
                )}
                {hardCap != null && (
                  <Stack direction="row" spacing={2}>
                    <Typography
                      variant="body2"
                      color="text.secondary"
                      sx={{ minWidth: 140 }}
                    >
                      Hard Cap
                    </Typography>
                    <Typography
                      variant="body2"
                      sx={{ fontFamily: "monospace" }}
                    >
                      {formatCost(hardCap)}
                    </Typography>
                  </Stack>
                )}
                {alertThreshold != null && (
                  <Stack direction="row" spacing={2}>
                    <Typography
                      variant="body2"
                      color="text.secondary"
                      sx={{ minWidth: 140 }}
                    >
                      Alert Threshold
                    </Typography>
                    <Typography variant="body2">{alertThreshold}%</Typography>
                  </Stack>
                )}
                {budget.period && (
                  <Stack direction="row" spacing={2}>
                    <Typography
                      variant="body2"
                      color="text.secondary"
                      sx={{ minWidth: 140 }}
                    >
                      Period
                    </Typography>
                    <Typography variant="body2">{budget.period}</Typography>
                  </Stack>
                )}
                {resetDay != null && (
                  <Stack direction="row" spacing={2}>
                    <Typography
                      variant="body2"
                      color="text.secondary"
                      sx={{ minWidth: 140 }}
                    >
                      Reset Day
                    </Typography>
                    <Typography variant="body2">{resetDay}</Typography>
                  </Stack>
                )}
                {budget.description && (
                  <Stack direction="row" spacing={2}>
                    <Typography
                      variant="body2"
                      color="text.secondary"
                      sx={{ minWidth: 140 }}
                    >
                      Description
                    </Typography>
                    <Typography variant="body2">
                      {budget.description}
                    </Typography>
                  </Stack>
                )}
              </Stack>
            </Section>
          );
        })
      ) : (
        <Section variant="panel" sx={{ p: 4 }}>
          <Typography variant="body2" color="text.secondary" textAlign="center">
            No budget configuration found. Set a budget from the Dashboard tab.
          </Typography>
        </Section>
      )}
    </Stack>
  );
};

// ---------------------------------------------------------------------------
// RBAC Tab
// ---------------------------------------------------------------------------

const RBACTab = ({ roles, config }) => {
  const authConfig = config?.auth || {};

  return (
    <Stack spacing={2}>
      <Section variant="panel">
        <Typography variant="h6" mb={2}>
          Authentication
        </Typography>
        <Stack spacing={1}>
          <Stack direction="row" spacing={2}>
            <Typography
              variant="body2"
              color="text.secondary"
              sx={{ minWidth: 120 }}
            >
              Auth Enabled
            </Typography>
            <Chip
              label={authConfig.enabled ? "Yes" : "No"}
              color={authConfig.enabled ? "success" : "default"}
              size="small"
            />
          </Stack>
        </Stack>
      </Section>

      <Section variant="panel">
        <Typography variant="h6" mb={2}>
          Roles & Permissions
        </Typography>
        {roles.length > 0 ? (
          <TableContainer>
            <Table size="small">
              <TableHead>
                <TableRow>
                  <TableCell>Role</TableCell>
                  <TableCell>Permissions</TableCell>
                  <TableCell>Description</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {roles.map((r, idx) => (
                  <TableRow key={r.role || idx}>
                    <TableCell>
                      <Typography variant="body2" fontWeight={500}>
                        {r.role}
                      </Typography>
                    </TableCell>
                    <TableCell>
                      <Typography variant="body2" color="text.secondary">
                        {(r.permissions || []).join(" \u00B7 ") || "\u2014"}
                      </Typography>
                    </TableCell>
                    <TableCell>
                      <Typography variant="body2" color="text.secondary">
                        {r.description || "\u2014"}
                      </Typography>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>
        ) : (
          <Typography variant="body2" color="text.secondary">
            No RBAC roles configured. The gateway uses API key-based
            authentication.
          </Typography>
        )}
      </Section>
    </Stack>
  );
};

// ---------------------------------------------------------------------------
// Audit Log Tab
// ---------------------------------------------------------------------------

const AuditLogTab = ({ gatewayId }) => {
  const { data: logs, isLoading } = useQuery({
    queryKey: ["agentcc-audit-logs", gatewayId],
    queryFn: async () => {
      const { data } = await axiosInstance.get(
        `${endpoints.gateway.requestLogs}?limit=50`,
      );
      return data?.result?.results ?? data?.results ?? data?.result ?? [];
    },
    enabled: Boolean(gatewayId),
    staleTime: 30000,
  });

  const logList = Array.isArray(logs) ? logs : logs?.results || [];

  if (isLoading) {
    return <LoadingScreen variant="orbit" sx={{ minHeight: "50vh" }} />;
  }

  return (
    <Section variant="panel">
      <Typography variant="h6" mb={2}>
        Recent Activity
      </Typography>
      <TableContainer>
        <Table size="small">
          <TableHead>
            <TableRow>
              <TableCell>Time</TableCell>
              <TableCell>Action</TableCell>
              <TableCell>Model</TableCell>
              <TableCell>API Key</TableCell>
              <TableCell>Cost</TableCell>
              <TableCell>Status</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {logList.slice(0, 25).map((log) => {
              const isError = log.is_error ?? Number(log.status_code) >= 400;

              return (
                <TableRow key={log.id}>
                  <TableCell>
                    <Typography variant="body2" fontSize="0.75rem">
                      {log.started_at
                        ? new Date(log.started_at).toLocaleString()
                        : "\u2014"}
                    </Typography>
                  </TableCell>
                  <TableCell>
                    <Typography variant="body2">
                      {isError ? "Error" : "Request"}
                    </Typography>
                  </TableCell>
                  <TableCell>
                    <Typography variant="body2">
                      {log.model || "\u2014"}
                    </Typography>
                  </TableCell>
                  <TableCell>
                    <Typography
                      variant="body2"
                      sx={{ fontFamily: "monospace", fontSize: "12px" }}
                    >
                      {log.api_key_id?.substring(0, 12) || "\u2014"}
                    </Typography>
                  </TableCell>
                  <TableCell sx={{ fontVariantNumeric: "tabular-nums" }}>
                    {isUnpriced(log) ? (
                      <Tooltip title={UNPRICED_TOOLTIP} placement="top" arrow>
                        <Chip
                          label={UNPRICED_LABEL}
                          size="small"
                          variant="outlined"
                          color="warning"
                        />
                      </Tooltip>
                    ) : (
                      <Typography variant="body2">
                        {formatCost(log.cost)}
                      </Typography>
                    )}
                  </TableCell>
                  <TableCell>
                    <StatusBadge
                      status={log.status_code || "\u2014"}
                      label={String(log.status_code || "\u2014")}
                      role={CHIP_ROLE[isError ? "error" : "success"]}
                    />
                  </TableCell>
                </TableRow>
              );
            })}
            {logList.length === 0 && (
              <TableRow>
                <TableCell colSpan={6} align="center">
                  <Typography variant="body2" color="text.secondary" py={4}>
                    No activity logs found
                  </Typography>
                </TableCell>
              </TableRow>
            )}
          </TableBody>
        </Table>
      </TableContainer>
    </Section>
  );
};

// ---------------------------------------------------------------------------
// Main component
// ---------------------------------------------------------------------------

const BudgetRBACSection = () => {
  const { tab: tabSlug } = useParams();
  const navigate = useNavigate();
  const tab = tabSlugToIndex(tabSlug);

  const handleTabChange = useCallback(
    (_, newIndex) => {
      if (newIndex === 0) {
        navigate("/dashboard/gateway/budgets", { replace: true });
      } else {
        navigate(`/dashboard/gateway/budgets/${TAB_SLUGS[newIndex]}`, {
          replace: true,
        });
      }
    },
    [navigate],
  );

  const [budgetDialogOpen, setBudgetDialogOpen] = useState(false);
  const { gatewayId, isLoading: gwLoading } = useGatewayContext();

  const { data: config, isLoading: configLoading } =
    useGatewayConfig(gatewayId);

  const now = useMemo(() => new Date().toISOString(), []);
  const monthAgo = useMemo(() => {
    const d = new Date();
    d.setDate(d.getDate() - 30);
    return d.toISOString();
  }, []);

  const { data: overview } = useAnalyticsOverview({
    start: monthAgo,
    end: now,
    gatewayId,
  });

  const budgets = useMemo(() => extractBudgets(config), [config]);
  const roles = useMemo(() => extractRBAC(config), [config]);

  if (gwLoading || configLoading) {
    return (
      <Box p={3}>
        <Stack direction="row" justifyContent="space-between" mb={3}>
          <Skeleton width={200} height={40} />
          <Skeleton width={110} height={36} variant="rounded" />
        </Stack>
        <Skeleton width="50%" height={40} sx={{ mb: 3 }} />
        <Grid container spacing={2}>
          {[...Array(4)].map((_, i) => (
            <Grid item xs={6} sm={3} key={i}>
              <Skeleton variant="rounded" height={90} />
            </Grid>
          ))}
        </Grid>
      </Box>
    );
  }

  return (
    <Box p={3}>
      <SectionHeader
        icon={GATEWAY_ICONS.budgets}
        title="Budgets"
        subtitle="Set spending limits and track cost utilization"
        actions={[
          {
            label: "Set Budget",
            variant: "contained",
            size: "small",
            icon: "solar:add-linear",
            onClick: () => setBudgetDialogOpen(true),
          },
        ]}
      />

      <Tabs
        value={tab}
        onChange={handleTabChange}
        sx={{ boxShadow: "none", mb: 3, borderBottom: 1, borderColor: "divider" }}
      >
        <Tab label="Budget Dashboard" />
        <Tab label="Budget Config" />
        <Tab label="Roles & Access (Read-Only)" />
        <Tab label="Recent Activity" />
      </Tabs>

      {tab === 0 && (
        <BudgetDashboardTab
              budgetConfig={config?.budgets || config?.budget}
          budgets={budgets}
          overview={overview}
          gatewayId={gatewayId}
        />
      )}
      {tab === 1 && <BudgetConfigTab config={config} />}
      {tab === 2 && <RBACTab roles={roles} config={config} />}
      {tab === 3 && <AuditLogTab gatewayId={gatewayId} />}

      <SetBudgetDialog
        open={budgetDialogOpen}
        onClose={() => setBudgetDialogOpen(false)}
        gatewayId={gatewayId}
      />
    </Box>
  );
};

export default BudgetRBACSection;
