/**
 * Usage Summary V2 — World-class usage dashboard
 *
 * - Hero: large current bill, projected cost, days remaining
 * - Score cards: key metrics at a glance
 * - Per-product usage gauge (multi-segment bar)
 * - Daily time-series charts + workspace drill-down
 */

import EmptyState from "src/components/empty-state";
import { useState, useMemo, useCallback, useEffect } from "react";
import PropTypes from "prop-types";
import {
  keepPreviousData,
  onlineManager,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import {
  Box,
  Typography,
  Stack,
  Skeleton,
  Chip,
  Alert,
  Collapse,
  Tooltip,
  useTheme,
  alpha,
  ToggleButtonGroup,
  ToggleButton,
  IconButton,
  ButtonBase,
  Button,
  Link,
} from "@mui/material";
import { visuallyHidden } from "@mui/utils";
import Section from "src/components/section";
import MetricStrip from "src/components/metric-strip";
import LoadFailedState from "src/components/load-failed-state";
import Iconify from "src/components/iconify";
import axios, { endpoints } from "src/utils/axios";
import { fUsage, formatUsageUnit } from "src/utils/format-number";
import { seriesColor } from "src/theme/data-colors";
import { paths } from "src/routes/paths";
import { runPolicyKey } from "src/api/simulate-environments/runPolicy";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import ContractPriceNote from "../BillingV2/ContractPriceNote";
import { formatUtcRange } from "../BillingV2/contractDates";
import PendingCancelNotice from "../BillingV2/PendingCancelNotice";
import { billingUnit } from "../billingUnits";
import CreditBalance from "./CreditBalance";
import MonthlyCreditsLeft from "./MonthlyCreditsLeft";
import KeptDataNotMeasured from "./KeptDataNotMeasured";
import SimulationRunLimitCard from "./SimulationRunLimitCard";
import UsageChart from "./UsageChart";
import WorkspaceBreakdown from "./WorkspaceBreakdown";
import LoadingValue from "./LoadingValue";
import { readOverview, sumTierUsage } from "./usage-overview";
import UpdatedAgo from "./UpdatedAgo";
import PrepaidUsagePanel from "./PrepaidUsagePanel";
import StatementFamilies, { ShowUnusedSwitch } from "./StatementFamilies";
import StatementTotals from "./StatementTotals";
import {
  buildStatement,
  familyForDimension,
  inAllowanceOrder,
  isPrepaidDimension,
  isShownOnKeptPlan,
  readsInFamilies,
  sharedAllowanceFor,
  shownFamilies,
  statementCounts,
} from "./statement-families";
import {
  addonNames,
  appliedCredits,
  commitmentName,
  commitmentPeriod,
  feeParts,
  hasStatementTotals,
  isYearlyFeePaid,
  periodDue,
  statementLines,
  yearlyFeeText,
} from "./statement-figures";
import { fMoney } from "./usage-pricing";
import {
  formatTierRate,
  formatUsage,
  formatUsageNumber,
  getSingularUnit,
  isDiscreteUnit,
  normalizeUsageValue,
  readableTierRange,
} from "./usage-format";

// ── Config ────────────────────────────────────────────────────────────────

// eslint-disable-next-line react-refresh/only-export-components
export const DIMENSION_CONFIG = {
  storage: {
    icon: "solar:database-linear",
    colorIndex: 1,
    label: "Storage",
  },
  living_memory: {
    icon: "solar:database-linear",
    colorIndex: 1,
    label: "Living Memory",
  },
  memory_storage_gb_month: {
    icon: "solar:database-linear",
    colorIndex: 1,
    label: "Memory Storage",
  },
  memory_extraction_tokens: {
    icon: "solar:magic-stick-3-linear",
    colorIndex: 1,
    label: "Memory Extraction",
  },
  memory_vault_tokens: {
    icon: "solar:layers-linear",
    colorIndex: 1,
    label: "Memory Vault",
  },
  memory_dreaming_tokens: {
    icon: "solar:clock-circle-linear",
    colorIndex: 1,
    label: "Memory Dreaming",
  },
  ai_credits: {
    icon: "solar:cpu-linear",
    colorIndex: 0,
    label: "AI Credits",
  },
  gateway_requests: {
    icon: "solar:transfer-horizontal-linear",
    colorIndex: 2,
    label: "Gateway Requests",
  },
  gateway_cache_hits: {
    icon: "solar:bolt-linear",
    colorIndex: 6,
    label: "Gateway Cache Hits",
  },
  gateway_logs_gb: {
    icon: "solar:document-text-linear",
    colorIndex: 2,
    label: "Gateway Logs",
  },
  mcp_tool_calls: {
    icon: "solar:plug-circle-linear",
    colorIndex: 0,
    label: "MCP Tool Calls",
  },
  mcp_byo_calls: {
    icon: "solar:plug-circle-linear",
    colorIndex: 0,
    label: "MCP BYO Calls",
  },
  mcp_managed_calls: {
    icon: "solar:plug-circle-linear",
    colorIndex: 7,
    label: "MCP Managed Calls",
  },
  trigger_events: {
    icon: "solar:bolt-linear",
    colorIndex: 6,
    label: "Trigger Events",
  },
  protect_ai_checks: {
    icon: "solar:shield-check-linear",
    colorIndex: 0,
    label: "Protect AI Checks",
  },
  model_passthrough_usd: {
    icon: "solar:transfer-horizontal-linear",
    colorIndex: 0,
    label: "Model Passthrough",
  },
  paid_tool_upstream_usd: {
    icon: "solar:plug-circle-linear",
    colorIndex: 0,
    label: "Paid Tool Upstream",
  },
  sandbox_compute: {
    icon: "solar:server-square-linear",
    colorIndex: 5,
    label: "Sandbox Compute",
  },
  sandbox_minutes: {
    icon: "solar:clock-circle-linear",
    colorIndex: 5,
    label: "Sandbox Minutes",
  },
  sandbox_vcpu_hours: {
    icon: "solar:cpu-linear",
    colorIndex: 0,
    label: "Sandbox vCPU",
  },
  sandbox_ram_gib_hours: {
    icon: "solar:server-linear",
    colorIndex: 1,
    label: "Sandbox RAM",
  },
  sandbox_perf_vcpu_hours: {
    icon: "solar:cpu-linear",
    colorIndex: 0,
    label: "Performance sandbox vCPU",
  },
  sandbox_perf_ram_gib_hours: {
    icon: "solar:server-linear",
    colorIndex: 1,
    label: "Performance sandbox RAM",
  },
  deployment_vcpu_hours: {
    icon: "solar:cloud-linear",
    colorIndex: 5,
    label: "Deployment vCPU",
  },
  deployment_ram_gib_hours: {
    icon: "solar:server-square-linear",
    colorIndex: 5,
    label: "Deployment RAM",
  },
  deployment_edge_requests: {
    icon: "solar:transfer-horizontal-linear",
    colorIndex: 5,
    label: "Deployment Edge Requests",
  },
  simulation: {
    icon: "solar:play-circle-linear",
    colorIndex: 3,
    label: "Simulation",
  },
  rl_environment_model_usd: {
    icon: "solar:play-circle-linear",
    colorIndex: 3,
    label: "Simulation",
  },
  simulate_text_tokens: {
    icon: "solar:play-circle-linear",
    colorIndex: 3,
    label: "Simulation",
  },
  text_sim_tokens: {
    icon: "solar:play-circle-linear",
    colorIndex: 3,
    label: "Simulation",
  },
  voice_sim_minutes: {
    icon: "solar:phone-linear",
    colorIndex: 3,
    label: "Simulation",
  },
  real_call_scoring_minutes: {
    icon: "solar:phone-linear",
    colorIndex: 4,
    label: "Real Call Scoring",
  },
  tracing_events: {
    icon: "solar:chart-2-linear",
    colorIndex: 4,
    label: "Tracing Events",
  },
  observe_ingestion: {
    icon: "solar:chart-2-linear",
    colorIndex: 4,
    label: "Observe Ingestion",
  },
  observe_ingest_gb: {
    icon: "solar:chart-2-linear",
    colorIndex: 4,
    label: "Observe Trace Ingest",
  },
  retention_extended_gb_month: {
    icon: "solar:history-linear",
    colorIndex: 5,
    label: "Extended Retention",
  },
  error_feed_traces: {
    icon: "solar:bug-linear",
    colorIndex: 4,
    label: "Error Feed Traces",
  },
  eval_runs: {
    icon: "solar:check-circle-linear",
    colorIndex: 4,
    label: "Eval Runs",
  },
  eval_code_checks: {
    icon: "solar:code-linear",
    colorIndex: 6,
    label: "Eval Code Checks",
  },
  eval_judge_runs: {
    icon: "solar:widget-linear",
    colorIndex: 3,
    label: "Eval Judge Runs",
  },
};

const SIMULATION_DIMENSION_KEYS = new Set([
  "text_sim_tokens",
  "simulate_text_tokens",
  "voice_sim_minutes",
  "rl_environment_model_usd",
]);

const SIMULATION_SUBLABEL_BY_KEY = {
  text_sim_tokens: "Text",
  simulate_text_tokens: "Text",
  voice_sim_minutes: "Voice",
  rl_environment_model_usd: "Model credits",
};

/**
 * Fold separate Text/Voice/RL Simulation dimensions into a single unified
 * Simulation usage card while retaining every source dimension for drill-down.
 *
 * Heterogeneous quantities (tokens, minutes, USD) are never summed together;
 * the folded card aggregates by USD cost while preserving per-source metrics
 * in ``simulation_breakdown`` and ``source_dimensions``.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function foldSimulationDimensions(dimensions) {
  if (!Array.isArray(dimensions) || dimensions.length === 0) return [];
  const simDims = dimensions.filter((d) =>
    SIMULATION_DIMENSION_KEYS.has(d?.key),
  );
  if (simDims.length === 0) return dimensions;
  // Older plans give Text and Voice Simulation separate free allowances; keep
  // their own cards so those allowances and per-meter tiers stay visible. Only
  // the new plans count model credits and simulate_text_tokens.
  const hasLegacyAllowances =
    !simDims.some((d) =>
      ["rl_environment_model_usd", "simulate_text_tokens"].includes(d.key),
    ) && simDims.some((d) => Number(d.free_allowance || 0) > 0);
  if (hasLegacyAllowances) return dimensions;

  const primary =
    simDims.find((d) => d.key === "rl_environment_model_usd") ||
    simDims.find(
      (d) =>
        Number(d.estimated_cost || 0) > 0 || Number(d.current_usage || 0) > 0,
    ) ||
    simDims[0];

  // Each cost comes in whole cents, but their float sum does not.
  // 1.1 + 2.2 = 3.3000000000000003.
  const totalCost =
    Math.round(
      simDims.reduce((sum, d) => sum + Number(d.estimated_cost || 0), 0) * 100,
    ) / 100;
  const hasActivity = simDims.some(
    (d) =>
      Number(d.current_usage || 0) > 0 || Number(d.estimated_cost || 0) > 0,
  );

  let unified;
  if (simDims.length === 1) {
    unified = {
      ...primary,
      key: "simulation",
      source_key: primary.key,
      display_name: "Simulation",
      estimated_cost: totalCost,
      has_activity: hasActivity,
      source_dimensions: simDims,
    };
  } else {
    const subMetrics = simDims.map((d) => ({
      key: d.key,
      label: SIMULATION_SUBLABEL_BY_KEY[d.key] || d.display_name || d.key,
      usage: d.current_usage_raw ?? d.current_usage ?? 0,
      current_usage: Number(d.current_usage || 0),
      projected_usage: Number(d.projected_usage || 0),
      free_allowance: Number(d.free_allowance || 0),
      unit: d.display_unit || "",
      estimated_cost: Number(d.estimated_cost || 0),
    }));
    unified = {
      key: "simulation",
      source_key: primary.key,
      display_name: "Simulation",
      display_unit: "USD",
      current_usage: totalCost,
      current_usage_raw: totalCost,
      projected_usage: 0,
      free_allowance: 0,
      estimated_cost: totalCost,
      has_activity: hasActivity,
      // Each kind is counted in its own unit.
      tier_breakdown: simDims.flatMap((d) =>
        (Array.isArray(d.tier_breakdown) ? d.tier_breakdown : []).map(
          (tier) => ({
            ...tier,
            display_unit: tier.display_unit || d.display_unit,
          }),
        ),
      ),
      simulation_breakdown: subMetrics,
      source_dimensions: simDims,
    };
  }

  const out = [];
  let inserted = false;
  for (const dim of dimensions) {
    if (SIMULATION_DIMENSION_KEYS.has(dim?.key)) {
      if (!inserted) {
        out.push(unified);
        inserted = true;
      }
    } else {
      out.push(dim);
    }
  }
  return out;
}

// Each dimension keeps one data-palette slot so its colour matches everywhere.
const dimensionColor = (theme, config) =>
  config.colorIndex === undefined
    ? undefined
    : seriesColor(theme, config.colorIndex);

function parseTierRate(rate) {
  const rateText = String(rate || "")
    .split("/")[0]
    .replace(/[$,\s]/g, "");
  const parsedRate = Number(rateText);
  return Number.isFinite(parsedRate) ? parsedRate : 0;
}

function getFirstPaidTierRate(tierBreakdown = []) {
  return (
    tierBreakdown
      .map((tier) => parseTierRate(tier.rate))
      .find((rate) => rate > 0) || 0
  );
}

function getPeriodAllowance(freeAllowance, periodMonthCount) {
  return (freeAllowance || 0) * periodMonthCount;
}

// Once something is billed, all the rest was free of charge. The tier rows are split
// month by month, so a month without use does not add its free amount.
function getUsedParts(dim) {
  const rows = dim.tier_breakdown || [];
  const isPaid = (tier) => parseTierRate(tier.rate) > 0;
  const billed = sumTierUsage(rows.filter(isPaid));
  if (billed <= 0) return undefined;
  const free = sumTierUsage(rows.filter((tier) => !isPaid(tier)));
  // Invoices keep four places, so a smaller difference is only their rounding.
  // Without a free amount today nothing says that use beyond the rows was free.
  const beyondRows = dim.free_allowance
    ? (dim.current_usage || 0) - sumTierUsage(rows)
    : 0;
  return {
    billed,
    free: beyondRows < 0.001 ? free : Number((free + beyondRows).toFixed(6)),
  };
}

// ── Usage Gauge (multi-segment bar) ───────────────────────────────────────

function UsageGauge({ current, projected, freeAllowance, color }) {
  const theme = useTheme();

  if (!(freeAllowance > 0)) {
    return null;
  }

  // Calculate segments as percentages of total capacity
  const maxVal = Math.max(current, projected, freeAllowance) * 1.3 || 1;
  const currentPct = (current / maxVal) * 100;
  const projectedPct = Math.max(0, ((projected - current) / maxVal) * 100);
  const freePct = freeAllowance > 0 ? (freeAllowance / maxVal) * 100 : 0;
  const isOverFree = freeAllowance > 0 && current > freeAllowance;
  const barColor = isOverFree ? theme.palette.error.main : color;

  return (
    <Box
      data-testid="usage-gauge"
      sx={{ position: "relative", width: "100%", mt: 1.5, mb: 0.5 }}
    >
      {/* Background track */}
      <Box
        sx={{
          height: 8,
          borderRadius: 4,
          bgcolor: "action.selected",
          position: "relative",
          overflow: "hidden",
        }}
      >
        {/* Current usage segment */}
        <Box
          sx={{
            position: "absolute",
            left: 0,
            top: 0,
            height: "100%",
            width: `${Math.min(currentPct, 100)}%`,
            bgcolor: barColor,
            borderRadius: 4,
            transition: "width 0.8s cubic-bezier(0.4, 0, 0.2, 1)",
          }}
        />
        {/* Projected usage segment (striped) */}
        {projected > current && (
          <Box
            sx={{
              position: "absolute",
              left: `${Math.min(currentPct, 100)}%`,
              top: 0,
              height: "100%",
              width: `${Math.min(projectedPct, 100 - currentPct)}%`,
              opacity: 0.5,
              borderRadius: "0 4px 4px 0",
              transition: "width 0.8s cubic-bezier(0.4, 0, 0.2, 1)",
              background: `repeating-linear-gradient(
                -45deg,
                ${barColor},
                ${barColor} 2px,
                transparent 2px,
                transparent 5px
              )`,
            }}
          />
        )}
      </Box>
      {/* Free tier marker */}
      {freeAllowance > 0 && freePct < 100 && (
        <Tooltip title={`Free tier limit`} arrow placement="top">
          <Box
            sx={{
              position: "absolute",
              left: `${Math.min(freePct, 99)}%`,
              top: -2,
              width: 2,
              height: 12,
              bgcolor: alpha(theme.palette.text.secondary, 0.4),
              borderRadius: 1,
            }}
          />
        </Tooltip>
      )}
    </Box>
  );
}

UsageGauge.propTypes = {
  current: PropTypes.number,
  projected: PropTypes.number,
  freeAllowance: PropTypes.number,
  color: PropTypes.string,
};

// ── Dimension Product Card ────────────────────────────────────────────────

function DimensionCard({ dim, periodCaption, periodMonthCount, loading }) {
  const theme = useTheme();
  // Open "How this was billed" by default when the meter actually billed
  // something, so users can see which tier they are in without a click.
  const hasBillableBreakdown =
    Array.isArray(dim.tier_breakdown) &&
    dim.tier_breakdown.length > 0 &&
    (Number(dim.estimated_cost || 0) > 0 ||
      (Number(dim.free_allowance || 0) > 0 &&
        Number(dim.current_usage || 0) > Number(dim.free_allowance || 0)));
  const [expandedChoice, setExpandedChoice] = useState(null);
  const expanded = expandedChoice ?? hasBillableBreakdown;
  const config = DIMENSION_CONFIG[dim.key] || {};
  const color = dimensionColor(theme, config) || theme.palette.primary.main;
  const periodFreeAllowance = getPeriodAllowance(
    dim.free_allowance,
    periodMonthCount,
  );
  const currentUsage = normalizeUsageValue(dim.current_usage, dim.display_unit);
  const projectedUsage = normalizeUsageValue(
    dim.projected_usage,
    dim.display_unit,
  );
  const usedParts = dim.free_allowance > 0 ? getUsedParts(dim) : undefined;
  const freeAllowance = normalizeUsageValue(
    usedParts?.free ?? periodFreeAllowance,
    dim.display_unit,
  );
  const showExactCurrentUsage = isDiscreteUnit(dim.display_unit);
  const displayedCurrentUsage = showExactCurrentUsage
    ? dim.current_usage_raw ?? dim.current_usage
    : dim.current_usage;
  const billableUsage = Math.max(
    0,
    normalizeUsageValue(
      usedParts ? usedParts.free + usedParts.billed : displayedCurrentUsage,
      dim.display_unit,
    ) - freeAllowance,
  );

  const isWithinAllowance = freeAllowance > 0 && billableUsage <= 0;
  const formatCurrentUsage = isWithinAllowance
    ? formatUsageNumber
    : formatUsage;

  const usagePct = freeAllowance > 0 ? (currentUsage / freeAllowance) * 100 : 0;
  const isOverFree = usagePct > 100;
  const tierUnits = Array.from(
    new Set(
      (dim.tier_breakdown || [])
        .map((tier) => tier.display_unit || dim.display_unit)
        .filter(Boolean),
    ),
  );
  // Rows in several units name them one by one, so the header names none.
  const tierHeaderUnit = tierUnits.length === 1 ? tierUnits[0] : null;

  // Only usage that never costs anything has no limit. Paid usage is held by the
  // spend cap or the credits left, also when it has no free part of its own.
  let limitNote = "";
  if (!(freeAllowance > 0)) {
    if (dim.is_included) limitNote = "No limit";
    else if (dim.free_allowance > 0) limitNote = "Free allowance used up";
    else limitNote = "No free allowance";
  }

  return (
    <Section variant="panel" sx={{ overflow: "hidden" }}>
      <Box>
        {/* Row 1: Product name + spend */}
        <Stack
          direction="row"
          alignItems="flex-start"
          justifyContent="space-between"
        >
          <Stack direction="row" alignItems="center" spacing={1.5}>
            <Box
              sx={{
                width: 40,
                height: 40,
                borderRadius: "8px",
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                bgcolor: "background.neutral",
                flexShrink: 0,
              }}
            >
              <Iconify
                icon={config.icon || "solar:pie-chart-2-linear"}
                width={18}
                sx={{ color }}
              />
            </Box>
            <Box>
              <Typography variant="subtitle1" fontWeight={600}>
                {dim.display_name}
              </Typography>
              <Stack direction="row" spacing={0.5} alignItems="center">
                {isOverFree && !loading && (
                  <Chip
                    label="Over free tier"
                    size="small"
                    color="warning"
                    variant="filled"
                  />
                )}
                {freeAllowance > 0 && !isOverFree && (
                  <Typography variant="caption" color="text.secondary">
                    <LoadingValue loading={loading}>
                      {usagePct > 0 && usagePct < 1
                        ? `${usagePct.toFixed(2)}`
                        : usagePct.toFixed(0)}
                      %
                    </LoadingValue>{" "}
                    of free tier used
                  </Typography>
                )}
              </Stack>
            </Box>
          </Stack>

          <Stack alignItems="flex-end" sx={{ textAlign: "right" }}>
            <Typography variant="h6" fontWeight={600}>
              <LoadingValue loading={loading}>
                {fMoney(dim.estimated_cost)}
              </LoadingValue>
            </Typography>
            <Typography variant="caption" color="text.secondary">
              {periodCaption}
            </Typography>
          </Stack>
        </Stack>

        {/* Usage gauge (only when the meter has a free allowance limit) */}
        {!dim.is_included && freeAllowance > 0 && (
          <UsageGauge
            current={loading ? 0 : currentUsage}
            projected={loading ? 0 : projectedUsage}
            freeAllowance={loading ? 0 : freeAllowance}
            color={color}
          />
        )}

        {/* Row 2: Usage numbers */}
        <Stack
          direction="row"
          justifyContent="space-between"
          alignItems="center"
          mt={0.5}
        >
          {Array.isArray(dim.simulation_breakdown) &&
          dim.simulation_breakdown.length > 0 ? (
            <Typography
              variant="caption"
              color="text.secondary"
              data-testid="simulation-unified-usage-summary"
            >
              <LoadingValue loading={loading}>
                {dim.simulation_breakdown
                  .map((part) => {
                    const used = `${part.label}: ${formatUsage(part.usage, part.unit, { exact: true })}`;
                    const allowance = getPeriodAllowance(
                      part.free_allowance,
                      periodMonthCount,
                    );
                    return allowance > 0
                      ? `${used} of ${formatUsage(allowance, part.unit, { exact: true })} free`
                      : used;
                  })
                  .join(" · ")}
              </LoadingValue>{" "}
              · Sandbox compute + model credits
            </Typography>
          ) : (
            <Typography variant="caption" color="text.secondary">
              <LoadingValue loading={loading}>
                <Box
                  component="span"
                  sx={{ fontWeight: 600, color: "text.primary" }}
                >
                  {formatCurrentUsage(displayedCurrentUsage, dim.display_unit, {
                    exact: showExactCurrentUsage,
                  })}
                </Box>
                {isWithinAllowance && (
                  <>
                    {" "}
                    of{" "}
                    {formatUsage(freeAllowance, dim.display_unit, {
                      exact: showExactCurrentUsage,
                    })}{" "}
                    free
                  </>
                )}
                {freeAllowance > 0 && billableUsage > 0 && (
                  <>
                    {" "}
                    (
                    {formatUsageNumber(freeAllowance, dim.display_unit, {
                      exact: true,
                    })}{" "}
                    free +{" "}
                    {formatUsageNumber(billableUsage, dim.display_unit, {
                      exact: true,
                    })}{" "}
                    billed)
                  </>
                )}
                {limitNote && ` · ${limitNote}`}
              </LoadingValue>
            </Typography>
          )}
          {projectedUsage > currentUsage && (
            <Stack direction="row" spacing={0.5} alignItems="center">
              <Iconify
                icon="solar:graph-up-linear"
                width={13}
                sx={{ color: "text.disabled" }}
              />
              <Typography variant="caption" color="text.disabled">
                <LoadingValue loading={loading}>
                  ~{formatUsage(projectedUsage, dim.display_unit)}
                </LoadingValue>{" "}
                projected
              </Typography>
            </Stack>
          )}
        </Stack>

        {/* Expandable tier breakdown */}
        {dim.tier_breakdown && dim.tier_breakdown.length > 0 && (
          <Box mt={1.5}>
            <ButtonBase
              component="div"
              onClick={() => setExpandedChoice(!expanded)}
              sx={{
                justifyContent: "flex-start",
                textAlign: "left",
                cursor: "pointer",
                display: "inline-flex",
                alignItems: "center",
                gap: 0.5,
                py: 0.5,
                "&:hover": { opacity: 0.8 },
              }}
            >
              <Typography variant="caption" color="primary" fontWeight={500}>
                {expanded ? "Hide" : "View"} pricing tiers
              </Typography>
              <Iconify
                icon="solar:alt-arrow-down-linear"
                sx={{
                  fontSize: 13,
                  color: "primary.main",
                  transform: expanded ? "rotate(180deg)" : "none",
                  transition: "transform 0.2s",
                }}
              />
            </ButtonBase>
            <Collapse in={expanded}>
              <Box
                sx={{
                  mt: 1,
                  p: 1.5,
                  borderRadius: "8px",
                  bgcolor: "background.neutral",
                  border: "1px solid",
                  borderColor: "divider",
                }}
              >
                <Box
                  sx={{
                    display: "grid",
                    gridTemplateColumns: "1fr 120px 140px 100px",
                    columnGap: 2,
                    pb: 0.75,
                    mb: 0.25,
                    borderBottom: "1px solid",
                    borderColor: "divider",
                  }}
                >
                  <Typography variant="overline" color="text.secondary">
                    {`Range${tierHeaderUnit ? ` (${formatUsageUnit(tierHeaderUnit)})` : ""}`}
                  </Typography>
                  <Typography
                    variant="overline"
                    color="text.secondary"
                    textAlign="right"
                  >
                    Used
                  </Typography>
                  <Typography
                    variant="overline"
                    color="text.secondary"
                    textAlign="right"
                  >
                    Rate
                  </Typography>
                  <Typography
                    variant="overline"
                    color="text.secondary"
                    textAlign="right"
                  >
                    Cost
                  </Typography>
                </Box>
                {dim.tier_breakdown.map((tier, i) => {
                  const tierUnit = tier.display_unit || dim.display_unit;
                  return (
                    <Box
                      key={i}
                      sx={{
                        display: "grid",
                        gridTemplateColumns: "1fr 120px 140px 100px",
                        columnGap: 2,
                        py: 0.75,
                        borderBottom:
                          i < dim.tier_breakdown.length - 1
                            ? "1px solid"
                            : "none",
                        borderColor: "divider",
                      }}
                    >
                      <Typography variant="caption" color="text.secondary">
                        {readableTierRange(tier.range, tierUnit)}
                      </Typography>
                      <Typography
                        variant="caption"
                        color="text.secondary"
                        sx={{ textAlign: "right" }}
                      >
                        <LoadingValue loading={loading}>
                          {fUsage(tier.usage, tierUnit)}
                        </LoadingValue>
                      </Typography>
                      <Typography
                        variant="caption"
                        color="text.secondary"
                        sx={{ textAlign: "right" }}
                      >
                        {formatTierRate(tier.rate)}/{getSingularUnit(tierUnit)}
                      </Typography>
                      <Typography
                        variant="caption"
                        fontWeight={600}
                        sx={{ textAlign: "right" }}
                      >
                        <LoadingValue loading={loading}>
                          {fMoney(tier.cost)}
                        </LoadingValue>
                      </Typography>
                    </Box>
                  );
                })}
              </Box>
            </Collapse>
          </Box>
        )}
      </Box>
    </Section>
  );
}

const dimensionPropType = PropTypes.shape({
  key: PropTypes.string,
  display_name: PropTypes.string,
  current_usage: PropTypes.number,
  current_usage_raw: PropTypes.number,
  projected_usage: PropTypes.number,
  free_allowance: PropTypes.number,
  is_included: PropTypes.bool,
  estimated_cost: PropTypes.number,
  display_unit: PropTypes.string,
  tier_breakdown: PropTypes.arrayOf(
    PropTypes.shape({
      range: PropTypes.string,
      rate: PropTypes.string,
      cost: PropTypes.number,
      display_unit: PropTypes.string,
    }),
  ),
  source_key: PropTypes.string,
  has_activity: PropTypes.bool,
  simulation_breakdown: PropTypes.arrayOf(
    PropTypes.shape({
      key: PropTypes.string,
      label: PropTypes.string,
      usage: PropTypes.number,
      current_usage: PropTypes.number,
      projected_usage: PropTypes.number,
      unit: PropTypes.string,
      estimated_cost: PropTypes.number,
    }),
  ),
  source_dimensions: PropTypes.arrayOf(PropTypes.object),
});

DimensionCard.propTypes = {
  dim: dimensionPropType.isRequired,
  periodCaption: PropTypes.string.isRequired,
  periodMonthCount: PropTypes.number.isRequired,
  loading: PropTypes.bool,
};

// ── Legend ─────────────────────────────────────────────────────────────────

function GaugeLegend() {
  const theme = useTheme();
  const items = [
    { label: "Current usage", color: theme.palette.primary.main },
    { label: "Projected", striped: true, color: theme.palette.primary.main },
    { label: "Free tier limit", marker: true },
  ];

  return (
    <Stack direction="row" spacing={2.5} alignItems="center" sx={{ mb: 2 }}>
      {items.map((item) => (
        <Stack
          key={item.label}
          direction="row"
          spacing={0.75}
          alignItems="center"
        >
          {item.marker ? (
            <Box
              sx={{
                width: 2,
                height: 12,
                bgcolor: alpha(theme.palette.text.secondary, 0.4),
                borderRadius: 1,
              }}
            />
          ) : (
            <Box
              sx={{
                width: 16,
                height: 8,
                borderRadius: 4,
                ...(item.striped
                  ? {
                      opacity: 0.5,
                      background: `repeating-linear-gradient(
                        -45deg,
                        ${item.color},
                        ${item.color} 2px,
                        transparent 2px,
                        transparent 5px
                      )`,
                    }
                  : { bgcolor: item.color }),
              }}
            />
          )}
          <Typography variant="caption" color="text.disabled">
            {item.label}
          </Typography>
        </Stack>
      ))}
    </Stack>
  );
}

// ── CSV Export helper ─────────────────────────────────────────────────────

// eslint-disable-next-line react-refresh/only-export-components
export function buildUsageCSVFilename(period, periodEnd) {
  const start = period || "current";
  if (periodEnd && periodEnd !== period) {
    return `usage-${start}-to-${periodEnd}.csv`;
  }
  return `usage-${start}.csv`;
}

// eslint-disable-next-line react-refresh/only-export-components
export function buildUsageCSV(
  dimensions,
  {
    period,
    periodEnd,
    periodMonthCount = 1,
    billingPeriodStart,
    billingPeriodEnd,
    totals = null,
  } = {},
) {
  if (!dimensions?.length) return "";
  let periodLabel = period || "current";
  if (billingPeriodStart && billingPeriodEnd) {
    periodLabel = `${billingPeriodStart} to ${billingPeriodEnd}`;
  } else if (period && periodEnd && periodEnd !== period) {
    periodLabel = `${period} to ${periodEnd}`;
  }
  const headers = [
    "Period",
    "Dimension",
    "Current Usage",
    "Unit",
    "Free Allowance",
    "Projected",
    "Estimated Cost",
    "Group",
    "Shared Allowance",
  ];
  const rows = dimensions.map((d) => [
    periodLabel,
    d.display_name,
    d.current_usage,
    billingUnit(d.display_unit),
    d.free_allowance == null
      ? ""
      : getPeriodAllowance(d.free_allowance, periodMonthCount),
    // A month cannot end below what is already used.
    d.projected_usage == null
      ? d.projected_usage
      : Math.max(d.projected_usage, d.current_usage || 0),
    d.estimated_cost,
    d.key ? familyForDimension(d.key).label : "",
    // The whole of a shared allowance is on each of its meters.
    d.key && sharedAllowanceFor(d.key)
      ? `Shared by ${sharedAllowanceFor(d.key).label}`
      : "",
  ]);
  // The lines from the usage to the total, under the meters.
  const line = (label, value) => [
    periodLabel,
    label,
    "",
    "",
    "",
    "",
    value.toFixed(2),
    "Total",
    "",
  ];
  const totalRows = totals
    ? [
        ...statementLines(totals).map(({ label, value }) => line(label, value)),
        ...(periodDue(totals).total === null
          ? []
          : [
              line(
                periodMonthCount > 1
                  ? "Total"
                  : "Estimated current period total",
                periodDue(totals).total,
              ),
            ]),
      ]
    : [];
  return [headers, ...rows, ...totalRows]
    .map((r) =>
      r.map((v) => `"${String(v ?? "").replace(/"/g, '""')}"`).join(","),
    )
    .join("\n");
}

function exportUsageCSV(dimensions, options = {}) {
  const csv = buildUsageCSV(dimensions, options);
  if (!csv) return;
  const blob = new Blob([csv], { type: "text/csv;charset=utf-8;" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = buildUsageCSVFilename(options.period, options.periodEnd);
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

// ── Time Range Options ───────────────────────────────────────────────────

const TIME_RANGES = [
  { value: "current", label: "This month" },
  { value: "3", label: "3M" },
  { value: "6", label: "6M" },
  { value: "12", label: "12M" },
];

const SHORT_MONTHS = [
  "Jan",
  "Feb",
  "Mar",
  "Apr",
  "May",
  "Jun",
  "Jul",
  "Aug",
  "Sep",
  "Oct",
  "Nov",
  "Dec",
];

function parseIsoDateParts(dateStr) {
  if (!dateStr) return null;
  const match = String(dateStr)
    .trim()
    .match(/^(\d{4})-(\d{2})-(\d{2})/);
  if (!match) return null;
  const year = Number(match[1]);
  const monthIndex = Number(match[2]) - 1;
  const day = Number(match[3]);
  if (monthIndex < 0 || monthIndex > 11 || day < 1 || day > 31) return null;
  return { year, month: SHORT_MONTHS[monthIndex], day };
}

// eslint-disable-next-line react-refresh/only-export-components
export function resolveEffectiveBillingPeriodEnd(apiEndStr, periodEndYYYYMM) {
  if (!periodEndYYYYMM) return apiEndStr;
  const endMonthMatch = String(periodEndYYYYMM)
    .trim()
    .match(/^(\d{4})-(\d{2})$/);
  if (!endMonthMatch) return apiEndStr;
  const year = Number(endMonthMatch[1]);
  const month = Number(endMonthMatch[2]);
  if (month < 1 || month > 12) return apiEndStr;
  const lastDay = new Date(year, month, 0).getDate();
  const endOfMonthIso = `${year}-${String(month).padStart(2, "0")}-${String(lastDay).padStart(2, "0")}`;
  const apiDateMatch = apiEndStr
    ? String(apiEndStr)
        .trim()
        .match(/^(\d{4}-\d{2}-\d{2})/)
    : null;
  if (!apiDateMatch || apiDateMatch[1] < endOfMonthIso) {
    return endOfMonthIso;
  }
  return apiEndStr;
}

// The calendar day of a date or a time, as it is written.
const isoDay = (value) =>
  String(value ?? "")
    .trim()
    .slice(0, 10);

// eslint-disable-next-line react-refresh/only-export-components
export function formatBillingPeriodRange(startStr, endStr) {
  const range = formatUtcRange(isoDay(startStr), isoDay(endStr));
  if (range) return range;
  if (startStr && endStr) return `${startStr} – ${endStr}`;
  return startStr || "";
}

function getPeriodCaption(rangeValue) {
  if (rangeValue === "current") return "this month";
  return `last ${rangeValue} months`;
}

/** "Oct – Dec 2026" for the months of a range. */
function formatMonthRange(period, periodEnd) {
  const start = parseIsoDateParts(`${period}-01`);
  const end = parseIsoDateParts(`${periodEnd}-01`);
  if (!start || !end) return "";
  return start.year === end.year
    ? `${start.month} – ${end.month} ${end.year}`
    : `${start.month} ${start.year} – ${end.month} ${end.year}`;
}

function getPeriodRange(rangeValue) {
  const now = new Date();
  const end = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}`;
  if (rangeValue === "current") return { period: end };
  const months = parseInt(rangeValue, 10);
  const start = new Date(now.getFullYear(), now.getMonth() - months + 1, 1);
  return {
    period: `${start.getFullYear()}-${String(start.getMonth() + 1).padStart(2, "0")}`,
    period_end: end,
  };
}

function getPeriodMonthCount(rangeValue) {
  if (rangeValue === "current") return 1;
  const months = parseInt(rangeValue, 10);
  return Number.isFinite(months) ? months : 1;
}

const USAGE_QUERY_KEYS = [
  ["v2-usage-overview"],
  ["v2-usage-time-series"],
  ["v2-workspace-breakdown"],
];

// ── Main Component ────────────────────────────────────────────────────────

UsageSummaryV2.propTypes = {
  credits: PropTypes.object,
};

export default function UsageSummaryV2({ credits = null }) {
  const theme = useTheme();
  const { user } = useSafeAuthContext();
  const queryClient = useQueryClient();
  const [timeRange, setTimeRange] = useState("current");
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [manualRefreshedAt, setManualRefreshedAt] = useState(null);
  const [announcedAt, setAnnouncedAt] = useState(null);
  const [rangeChanged, setRangeChanged] = useState(false);
  const [showUnused, setShowUnused] = useState(false);

  const periodParams = useMemo(() => getPeriodRange(timeRange), [timeRange]);
  const periodMonthCount = useMemo(
    () => getPeriodMonthCount(timeRange),
    [timeRange],
  );

  const handleRefresh = useCallback(async () => {
    setIsRefreshing(true);
    setAnnouncedAt(null);
    queryClient.invalidateQueries({ queryKey: ["v2-notifications"] });
    queryClient.invalidateQueries({ queryKey: runPolicyKey });
    const usageReads = onlineManager.isOnline()
      ? await Promise.allSettled(
          USAGE_QUERY_KEYS.map((queryKey) =>
            queryClient.invalidateQueries({ queryKey }, { throwOnError: true }),
          ),
        )
      : [{ status: "rejected" }];
    setIsRefreshing(false);
    if (usageReads.some((read) => read.status === "rejected")) {
      enqueueSnackbar("Couldn't refresh the usage data. Try again.", {
        variant: "error",
      });
      return;
    }
    const ts = Date.now();
    setManualRefreshedAt(ts);
    setAnnouncedAt(ts);
  }, [queryClient]);

  const {
    data: overview,
    isLoading,
    isFetching,
    isError,
    dataUpdatedAt,
    isPlaceholderData: loading,
    refetch: refetchOverview,
  } = useQuery({
    queryKey: ["v2-usage-overview", periodParams],
    queryFn: () =>
      axios.get(endpoints.settings.v2.usageOverview, {
        params: periodParams,
      }),
    select: readOverview,
    refetchInterval: 60000,
    placeholderData: keepPreviousData,
    meta: { errorHandled: true },
  });

  useEffect(() => {
    if (!rangeChanged || isFetching) return;
    setRangeChanged(false);
    if (!isError && dataUpdatedAt) setAnnouncedAt(dataUpdatedAt);
  }, [rangeChanged, isFetching, isError, dataUpdatedAt]);

  // Automatic 60s background refetches advance dataUpdatedAt directly;
  // only user-initiated refresh / range switches announce to screen readers.
  const refreshedAt =
    !loading && !rangeChanged && !isError
      ? Math.max(dataUpdatedAt || 0, manualRefreshedAt || 0) || null
      : null;
  const announceRefresh = Boolean(
    refreshedAt && announcedAt && Math.abs(refreshedAt - announcedAt) < 1000,
  );

  const { data: banners } = useQuery({
    queryKey: ["v2-notifications"],
    queryFn: () => axios.get(endpoints.settings.v2.notifications),
    select: (res) => res.data?.result?.banners || [],
  });

  const effectiveBillingPeriodEnd = useMemo(() => {
    if (!overview) return null;
    return resolveEffectiveBillingPeriodEnd(
      overview.billing_period_end,
      periodParams.period_end,
    );
  }, [overview, periodParams.period_end]);

  const isRange = periodMonthCount > 1;
  // An older server sends the start of the running month for a range too.
  const effectiveBillingPeriodStart = isRange
    ? `${periodParams.period}-01`
    : overview?.billing_period_start;

  const handleExportCSV = useCallback(() => {
    exportUsageCSV(overview?.dimensions, {
      period: overview?.period || periodParams.period,
      periodEnd: periodParams.period_end,
      periodMonthCount,
      billingPeriodStart: effectiveBillingPeriodStart,
      billingPeriodEnd: effectiveBillingPeriodEnd,
      totals:
        hasStatementTotals(overview) &&
        (!isRange || overview.is_multi_month_range === true)
          ? overview
          : null,
    });
  }, [
    overview,
    periodParams,
    periodMonthCount,
    isRange,
    effectiveBillingPeriodStart,
    effectiveBillingPeriodEnd,
  ]);

  // Derived values
  const planLabel = useMemo(() => {
    if (!overview || !overview.plan) return "—";
    if (overview.plan === "free") return "Free";
    if (overview.plan === "payg") return "Pay-as-you-go";
    if (
      overview.plan_display_name &&
      ["developer", "team", "business", "enterprise", "startup"].includes(
        String(overview.plan || "").toLowerCase(),
      )
    ) {
      return overview.plan_display_name;
    }
    if (overview.plan_display_name)
      return `Pay-as-you-go + ${overview.plan_display_name}`;
    return overview.plan || "—";
  }, [overview]);

  const billingPeriodEnded = useMemo(() => {
    if (!effectiveBillingPeriodEnd) return false;
    const match = String(effectiveBillingPeriodEnd)
      .trim()
      .match(/^(\d{4})-(\d{2})-(\d{2})/);
    const end = match
      ? new Date(
          Date.UTC(
            Number(match[1]),
            Number(match[2]) - 1,
            Number(match[3]),
            23,
            59,
            59,
            999,
          ),
        )
      : new Date(effectiveBillingPeriodEnd);
    return Number.isFinite(end.getTime()) && end.getTime() < Date.now();
  }, [effectiveBillingPeriodEnd]);

  const daysRemaining = useMemo(() => {
    const plan = String(overview?.plan || "").toLowerCase();
    if (!overview || plan === "free" || plan === "developer") return null;
    if (isRange || !effectiveBillingPeriodEnd || billingPeriodEnded) {
      return null;
    }
    const end = new Date(effectiveBillingPeriodEnd);
    if (!Number.isFinite(end.getTime())) return null;
    const now = new Date();
    return Math.max(0, Math.ceil((end - now) / (1000 * 60 * 60 * 24)));
  }, [overview, effectiveBillingPeriodEnd, billingPeriodEnded, isRange]);

  // A kept earlier plan shows its own few meters; the others are asked for.
  const keptPlanUnused =
    overview?.is_pricing_v2 === true
      ? (overview.dimensions ?? []).filter((dim) => !isShownOnKeptPlan(dim))
          .length
      : 0;
  const displayDimensions = useMemo(
    () =>
      foldSimulationDimensions(
        overview?.is_pricing_v2 === true && !showUnused
          ? overview.dimensions?.filter(isShownOnKeptPlan)
          : overview?.dimensions,
      ),
    [overview, showUnused],
  );

  // Without the server's own figure, a price is known only for a meter that went
  // above its allowance.
  const isSavingKnown = typeof overview?.free_tier_savings_usd === "number";
  const freeTierSavings = useMemo(() => {
    if (typeof overview?.free_tier_savings_usd === "number")
      return overview.free_tier_savings_usd;
    if (!overview?.dimensions) return 0;
    const sharedLeft = new Map();
    return inAllowanceOrder(overview.dimensions).reduce((sum, dim) => {
      const paidTierRate = getFirstPaidTierRate(dim.tier_breakdown);
      if (!paidTierRate) return sum;

      const allowance = getPeriodAllowance(
        dim.free_allowance,
        periodMonthCount,
      );
      const shared = sharedAllowanceFor(dim.key);
      const free = shared ? sharedLeft.get(shared.id) ?? allowance : allowance;
      // The tier rows of a meter do not say what others took of a shared allowance.
      const freeUsed =
        (shared ? undefined : getUsedParts(dim)?.free) ??
        Math.min(dim.current_usage || 0, free);
      if (shared) sharedLeft.set(shared.id, free - freeUsed);
      return freeUsed > 0 ? sum + freeUsed * paidTierRate : sum;
    }, 0);
  }, [overview, periodMonthCount]);

  // An older plan keeps its own few meters and their limits, one by one.
  const inFamilies = readsInFamilies(overview);
  const statement = useMemo(
    () => buildStatement(inFamilies ? overview?.dimensions : []),
    [inFamilies, overview?.dimensions],
  );
  const familyCounts = statementCounts(statement);
  const detailDimensions = inFamilies
    ? shownFamilies(statement, showUnused).flatMap((row) => row.meters)
    : displayDimensions;

  const activeDimensions = useMemo(
    () =>
      displayDimensions.filter(
        (d) =>
          (d.current_usage || 0) > 0 ||
          (d.estimated_cost || 0) > 0 ||
          Boolean(d.has_activity),
      ).length,
    [displayDimensions],
  );

  if (isLoading && !overview) {
    return (
      <Box>
        <Stack direction="row" justifyContent="space-between" mb={4}>
          <Box>
            <Skeleton variant="text" width={200} height={32} />
            <Skeleton variant="text" width={280} height={20} />
          </Box>
          <Box sx={{ textAlign: "right" }}>
            <Skeleton variant="text" width={80} height={56} />
            <Skeleton variant="text" width={120} height={20} />
          </Box>
        </Stack>
        <Stack direction="row" spacing={2} mb={4}>
          {[1, 2, 3].map((i) => (
            <Skeleton key={i} variant="rounded" height={90} sx={{ flex: 1 }} />
          ))}
        </Stack>
        {[1, 2, 3].map((i) => (
          <Skeleton key={i} variant="rounded" height={110} sx={{ mb: 2 }} />
        ))}
      </Box>
    );
  }

  const notices = (
    <>
      <PendingCancelNotice overview={overview} sx={{ mb: 2 }} />
      {banners?.map((banner) => (
        <Alert
          key={banner.id}
          severity={banner.type === "error" ? "error" : "warning"}
          sx={{ mb: 2 }}
          action={
            banner.action && (
              <Button size="small" color="inherit" href={banner.action.url}>
                {banner.action.label}
              </Button>
            )
          }
        >
          {banner.message}
        </Alert>
      ))}
    </>
  );

  // Amounts that could not be read must not show as $0 and "No usage data yet".
  if (!overview || overview.amounts_unavailable === true) {
    return (
      <Box>
        {notices}
        <LoadFailedState
          title="Usage couldn't be loaded"
          onRetry={refetchOverview}
          retrying={isFetching}
        />
      </Box>
    );
  }

  // Contract pricing is an organization billing-admin detail.  The overview
  // can explicitly redact it, and the member role is the fallback for older
  // replies that did not include `is_billing_admin`.
  const organizationRole = String(user?.organization_role || "").toLowerCase();
  const hasKnownOrganizationRole = organizationRole.length > 0;
  const isBillingAdmin =
    overview?.is_billing_admin === true ||
    ["owner", "admin", "billingadmin", "billing_admin"].includes(
      organizationRole,
    );
  const hideContractTotals =
    overview?.is_billing_admin === false ||
    overview?.contract_totals_redacted === true ||
    (Boolean(overview?.custom_contract) &&
      hasKnownOrganizationRole &&
      !isBillingAdmin);
  const displayOverview = hideContractTotals
    ? {
        ...overview,
        custom_contract: null,
        contract_fee_usd: 0,
        platform_fee: 0,
        plan_minimum_usd: 0,
        total_with_platform: overview.total_estimated_cost,
        projected_total_usd: overview.total_estimated_cost,
      }
    : overview;
  const fees = feeParts(displayOverview);
  const due = periodDue(displayOverview);
  // The plan, add-ons and credits are billed month by month. A server that has
  // not worked them out for each month of a range counts them once, so then only
  // the usage is shown.
  const isUsageOnly = isRange && overview.is_multi_month_range !== true;
  const rangeText = isRange
    ? formatMonthRange(periodParams.period, periodParams.period_end)
    : "";
  const heroAmount = isUsageOnly
    ? displayOverview.total_estimated_cost
    : due.total;
  const commitmentUsd = Number(displayOverview.plan_minimum_usd || 0);
  const planFeeUsd = due.isYearly ? 0 : fees.plan;
  // "How the total adds up" has the same lines.
  const showPlanAndAddonFeesRow =
    !isUsageOnly &&
    !(inFamilies && hasStatementTotals(displayOverview)) &&
    planFeeUsd + fees.addons + fees.contract > 0;

  return (
    <Box>
      {notices}
      <KeptDataNotMeasured months={overview.kept_data_not_measured} />

      {/* ── Hero Section ── */}
      <Stack
        direction="row"
        justifyContent="space-between"
        alignItems="flex-end"
        sx={{ mb: 4 }}
      >
        <Box>
          <Typography variant="h4" fontWeight={600}>
            Usage & Billing
          </Typography>
          <Stack direction="row" spacing={1.5} alignItems="center" mt={1}>
            <Chip
              label={planLabel}
              size="small"
              sx={{
                bgcolor: alpha(theme.palette.primary.main, 0.1),
                color: theme.palette.primary.main,
                border: "none",
              }}
            />
            {effectiveBillingPeriodStart && !billingPeriodEnded && (
              <Typography variant="body2" color="text.secondary">
                <LoadingValue loading={loading}>
                  {formatBillingPeriodRange(
                    effectiveBillingPeriodStart,
                    effectiveBillingPeriodEnd,
                  )}
                </LoadingValue>
              </Typography>
            )}
            {daysRemaining !== null && (
              <Chip
                label={
                  <LoadingValue
                    loading={loading}
                  >{`${daysRemaining} ${daysRemaining === 1 ? "day" : "days"} left`}</LoadingValue>
                }
                size="small"
                variant="outlined"
              />
            )}
          </Stack>
          <Stack
            direction="row"
            spacing={2}
            alignItems="center"
            mt={1}
            data-testid="usage-plan-and-credit-links"
          >
            <Link
              href={paths.dashboard.settings.pricing}
              variant="body2"
              underline="hover"
            >
              View plan &amp; rates
            </Link>
            <Link
              href={paths.dashboard.settings.billing}
              variant="body2"
              underline="hover"
            >
              {overview?.custom_contract
                ? "Contract & credit terms"
                : "Credits & billing terms"}
            </Link>
          </Stack>
        </Box>

        <Box sx={{ textAlign: "right" }}>
          <Typography variant="caption" color="text.secondary" fontWeight={500}>
            {isRange
              ? `${isUsageOnly ? "Usage charges" : "Total"}, ${rangeText}`
              : "Current period total"}
          </Typography>
          <Typography
            variant="h3"
            fontWeight={600}
            sx={{
              lineHeight: 1,
              mt: 0.5,
              color: "text.primary",
            }}
          >
            <LoadingValue loading={loading}>
              {heroAmount == null ? "—" : fMoney(heroAmount)}
            </LoadingValue>
          </Typography>
          {isRange && (
            <Typography
              variant="caption"
              color="text.secondary"
              display="block"
              mt={0.5}
              data-testid="usage-range-note"
            >
              {isUsageOnly
                ? "Before credits. Plan, add-ons and credits are billed month by month:"
                : "The sum of each month, with the credits used in it:"}{" "}
              <Link
                href={`${paths.dashboard.settings.billing}#billing-invoices`}
                underline="hover"
              >
                see your invoices
              </Link>
            </Typography>
          )}
          {!isRange && due.projected !== null && (
            <Typography
              variant="caption"
              color="text.secondary"
              display="block"
              mt={0.5}
              data-testid="usage-projected-total"
            >
              Projected{" "}
              <LoadingValue loading={loading}>
                {fMoney(due.projected)}
              </LoadingValue>
            </Typography>
          )}
          {!isRange && (
            <>
              {hideContractTotals ? (
                <Typography
                  variant="caption"
                  color="text.secondary"
                  display="block"
                  mt={0.5}
                  data-testid="contract-billing-admin-note"
                >
                  Contract billing totals visible to billing admins only
                </Typography>
              ) : (
                <ContractPriceNote
                  contract={overview.custom_contract}
                  mt={0.5}
                />
              )}
            </>
          )}
          {!isRange && due.isYearly && yearlyFeeText(displayOverview) && (
            <Typography
              variant="caption"
              color="text.secondary"
              display="block"
              mt={0.5}
              data-testid="usage-yearly-plan"
            >
              {yearlyFeeText(displayOverview)}
              {isYearlyFeePaid(displayOverview) && (
                <>
                  . It covers{" "}
                  <LoadingValue loading={loading}>
                    {fMoney(commitmentUsd)}
                  </LoadingValue>{" "}
                  of platform usage{" "}
                  {commitmentPeriod(displayOverview)?.during ?? "each month"}
                </>
              )}
            </Typography>
          )}
          {!isRange && planFeeUsd > 0 && (
            <Typography
              variant="caption"
              color="text.secondary"
              display="block"
              mt={0.5}
              data-testid="usage-platform-fee"
            >
              Includes{" "}
              <LoadingValue loading={loading}>
                {fMoney(planFeeUsd)}
              </LoadingValue>{" "}
              {commitmentUsd > 0
                ? `left of your ${commitmentName(displayOverview)}`
                : "platform fee"}
            </Typography>
          )}
          {!isRange && fees.addons > 0 && (
            <Typography
              variant="caption"
              color="text.secondary"
              display="block"
              mt={0.25}
              data-testid="usage-addon-fee"
            >
              Includes{" "}
              <LoadingValue loading={loading}>
                {fMoney(fees.addons)}
              </LoadingValue>{" "}
              add-on fees
            </Typography>
          )}
          {!isRange && (
            <>
              <MonthlyCreditsLeft
                credits={overview.scoped_credits}
                contract={overview.custom_contract}
              />
              <CreditBalance
                summary={credits}
                setAsideUsd={appliedCredits(overview).balance}
              />
            </>
          )}
        </Box>
      </Stack>

      {/* ── Time Range + Export ── */}
      <Stack
        direction="row"
        justifyContent="space-between"
        alignItems="center"
        flexWrap="wrap"
        rowGap={1}
        sx={{ mb: 3 }}
      >
        <ToggleButtonGroup
          value={timeRange}
          exclusive
          onChange={(_, val) => {
            if (!val) return;
            setTimeRange(val);
            setManualRefreshedAt(null);
            setAnnouncedAt(null);
            setRangeChanged(true);
          }}
          size="small"
        >
          {TIME_RANGES.map((tr) => (
            <ToggleButton key={tr.value} value={tr.value}>
              {tr.label}
            </ToggleButton>
          ))}
        </ToggleButtonGroup>
        <Stack direction="row" spacing={0.5} alignItems="center">
          <Box>
            {refreshedAt && (
              <UpdatedAgo at={refreshedAt} announce={announceRefresh} />
            )}
          </Box>
          {/* Stays mounted: a live region that appears with its text is not read. */}
          <Box role="status" sx={visuallyHidden}>
            {announceRefresh && !isRefreshing ? "Usage data updated" : ""}
          </Box>
          <Tooltip title="Refresh usage data" arrow>
            <IconButton
              size="small"
              aria-label="Refresh usage data"
              onClick={handleRefresh}
              disabled={isRefreshing}
            >
              <Iconify
                icon="solar:refresh-linear"
                width={18}
                sx={
                  isRefreshing
                    ? {
                        animation: "spin 1s linear infinite",
                        "@keyframes spin": {
                          "0%": { transform: "rotate(0deg)" },
                          "100%": { transform: "rotate(360deg)" },
                        },
                      }
                    : undefined
                }
              />
            </IconButton>
          </Tooltip>
          <Tooltip title="Export usage data as CSV" arrow>
            <span>
              <IconButton
                size="small"
                onClick={handleExportCSV}
                disabled={loading}
                aria-label="Export usage data as CSV"
              >
                <Iconify icon="solar:download-minimalistic-linear" width={18} />
              </IconButton>
            </span>
          </Tooltip>
        </Stack>
      </Stack>

      {/* ── Score Cards Row ── */}
      <MetricStrip
        sx={{ mb: 4 }}
        items={[
          {
            label: "Usage charges",
            value: (
              <LoadingValue loading={loading}>
                {fMoney(overview?.total_estimated_cost)}
              </LoadingValue>
            ),
            hint: `${getPeriodCaption(timeRange)}, before credits`,
            tooltip:
              "Metered usage only. Credits, your plan and add-ons are not in it.",
          },
          {
            label: "Free tier savings",
            // Can be computed here; fMoney rounds it to the cent ($0.30).
            value: (
              <LoadingValue loading={loading}>
                {fMoney(freeTierSavings)}
              </LoadingValue>
            ),
            hint: isSavingKnown
              ? "included with your plan"
              : "on usage above an allowance",
            tooltip: isSavingKnown
              ? "What the free part of your usage would have cost"
              : "What the free part of a meter would have cost. Counted once its use goes above the allowance.",
          },
          {
            label: "Active products",
            value: (
              <LoadingValue
                loading={loading}
              >{`${inFamilies ? familyCounts.usedFamilies : activeDimensions}`}</LoadingValue>
            ),
            hint: inFamilies
              ? `of ${familyCounts.allFamilies} billed families`
              : `of ${displayDimensions.length} available`,
            tooltip: `Products with usage ${getPeriodCaption(timeRange)}`,
          },
        ]}
      />

      {/* ── Products Section ── */}
      {!inFamilies && (
        <Stack
          direction="row"
          justifyContent="space-between"
          alignItems="center"
          mb={1.5}
        >
          <Typography variant="h6" fontWeight={600}>
            Products
          </Typography>
          <Stack direction="row" alignItems="center" spacing={2}>
            {keptPlanUnused > 0 && (
              <ShowUnusedSwitch
                count={keptPlanUnused}
                checked={showUnused}
                onChange={setShowUnused}
              />
            )}
            <GaugeLegend />
          </Stack>
        </Stack>
      )}

      <Stack spacing={2}>
        {inFamilies ? (
          <StatementFamilies
            overview={displayOverview}
            statement={statement}
            periodMonthCount={periodMonthCount}
            showUnused={showUnused}
            onShowUnusedChange={setShowUnused}
            loading={loading}
          />
        ) : (
          displayDimensions.map((dim) => (
            <DimensionCard
              key={dim.key}
              dim={dim}
              periodCaption={getPeriodCaption(timeRange)}
              periodMonthCount={periodMonthCount}
              loading={loading}
            />
          ))
        )}
        {showPlanAndAddonFeesRow && (
          <Section
            variant="panel"
            sx={{ p: 2.5 }}
            data-testid="usage-plan-and-addon-fees-row"
          >
            <Stack
              direction="row"
              alignItems="center"
              justifyContent="space-between"
              spacing={2}
            >
              <Box>
                <Typography variant="subtitle1" fontWeight={600}>
                  Plan &amp; add-on fees
                </Typography>
                <Typography variant="caption" color="text.secondary">
                  {[
                    fees.contract > 0
                      ? `Contract price ${fMoney(fees.contract)}`
                      : null,
                    planFeeUsd > 0
                      ? commitmentUsd > 0
                        ? `${fMoney(planFeeUsd)} left of your ${isRange ? `${fMoney(commitmentUsd)} monthly commitment` : commitmentName(displayOverview)}`
                        : `Platform fee ${fMoney(planFeeUsd)}`
                      : null,
                    fees.addons > 0
                      ? addonNames(overview) || `Add-ons ${fMoney(fees.addons)}`
                      : null,
                  ]
                    .filter(Boolean)
                    .join(" · ") || "Recurring plan and add-on charges"}
                </Typography>
              </Box>
              <Stack alignItems="flex-end" sx={{ textAlign: "right" }}>
                <Typography
                  variant="h6"
                  fontWeight={600}
                  sx={{ fontVariantNumeric: "tabular-nums" }}
                >
                  <LoadingValue loading={loading}>
                    {fMoney(planFeeUsd + fees.addons + fees.contract)}
                  </LoadingValue>
                </Typography>
                <Typography variant="caption" color="text.secondary">
                  {getPeriodCaption(timeRange)}
                </Typography>
              </Stack>
            </Stack>
          </Section>
        )}
        {inFamilies && (
          <>
            {!isUsageOnly && (
              <StatementTotals
                overview={displayOverview}
                months={rangeText || undefined}
                loading={loading}
              />
            )}
            <PrepaidUsagePanel
              wallet={credits}
              month={timeRange === "current" ? periodParams.period : null}
              meter={overview.dimensions?.find((dim) =>
                isPrepaidDimension(dim.key),
              )}
              showEmpty={showUnused}
              loading={loading}
            />
          </>
        )}
      </Stack>

      {/* Empty state */}
      {!inFamilies && displayDimensions.length === 0 && (
        <Section variant="panel" sx={{ p: 0 }}>
          <EmptyState
            icon="solar:pie-chart-2-linear"
            title="No usage data yet"
            description="Start using FutureAGI features and your usage will appear here."
            sx={{ pt: 6, pb: 6 }}
          />
        </Section>
      )}

      {/* ── Simulation Per-Run Credit Limit ── */}
      <SimulationRunLimitCard />

      {/* ── Dimension Detail (chart + workspace breakdown) ── */}
      {detailDimensions.length > 0 && (
        <DimensionDetail
          dimensions={detailDimensions}
          period={periodParams.period}
          periodEnd={periodParams.period_end}
          loading={loading}
        />
      )}
    </Box>
  );
}

const SELECTED_CHIP_SX = {
  bgcolor: "primary.main",
  color: "primary.contrastText",
  "&:hover, &.Mui-focusVisible": { bgcolor: "primary.dark" },
  "& .MuiChip-icon": { color: "inherit" },
};

// ── Dimension Detail (chart + workspace table) ────────────────────────────

DimensionDetail.propTypes = {
  dimensions: PropTypes.arrayOf(dimensionPropType).isRequired,
  period: PropTypes.string,
  periodEnd: PropTypes.string,
  loading: PropTypes.bool,
};

function DimensionDetail({ dimensions, period, periodEnd, loading }) {
  const theme = useTheme();
  // Historical periods remain available for totals, but do not offer the
  // carry-over meter as a chart dimension.
  const chartableDimensions = dimensions.filter(
    (dimension) => dimension?.key !== "earlier_plan_usage",
  );
  const [selectedDim, setSelectedDim] = useState(
    chartableDimensions[0]?.key || "",
  );
  const [selectedSourceKey, setSelectedSourceKey] = useState("");

  const selected =
    chartableDimensions.find((d) => d.key === selectedDim) ||
    chartableDimensions[0] ||
    null;
  if (!selected) return null;

  const sourceDims =
    Array.isArray(selected.source_dimensions) &&
    selected.source_dimensions.length > 1
      ? selected.source_dimensions
      : null;
  const activeSource = sourceDims
    ? sourceDims.find((d) => d.key === selectedSourceKey) ||
      sourceDims.find((d) => d.key === selected.source_key) ||
      sourceDims[0]
    : selected;
  const detailDimensionKey = activeSource.source_key || activeSource.key;
  const detailLabel = sourceDims
    ? `${selected.display_name} (${SIMULATION_SUBLABEL_BY_KEY[activeSource.key] || activeSource.display_name || activeSource.key})`
    : selected.display_name;

  return (
    <Box mt={5}>
      <Typography variant="h6" fontWeight={600} mb={2}>
        Usage details
      </Typography>

      {/* Dimension selector tabs */}
      <Stack
        direction="row"
        spacing={1}
        mb={sourceDims ? 1.5 : 3}
        flexWrap="wrap"
        useFlexGap
      >
        {chartableDimensions.map((dim) => {
          const dc = DIMENSION_CONFIG[dim.key] || {};
          const isActive = dim.key === selected.key;
          return (
            <Chip
              key={dim.key}
              data-testid={`dimension-chip-${dim.key}`}
              data-icon={dc.icon || "solar:pie-chart-2-linear"}
              icon={
                <Iconify
                  icon={dc.icon || "solar:pie-chart-2-linear"}
                  width={14}
                  sx={{
                    color: isActive ? "inherit" : dimensionColor(theme, dc),
                  }}
                />
              }
              label={dim.display_name}
              variant={isActive ? "filled" : "outlined"}
              onClick={() => {
                setSelectedDim(dim.key);
                setSelectedSourceKey(dim.source_key || "");
              }}
              size="small"
              aria-pressed={isActive}
              sx={isActive ? SELECTED_CHIP_SX : undefined}
            />
          );
        })}
      </Stack>

      {sourceDims && (
        <Stack
          direction="row"
          spacing={1}
          mb={3}
          flexWrap="wrap"
          useFlexGap
          data-testid="simulation-source-selector"
        >
          {sourceDims.map((src) => {
            const isSourceActive = src.key === activeSource.key;
            const subLabel =
              SIMULATION_SUBLABEL_BY_KEY[src.key] ||
              src.display_name ||
              src.key;
            return (
              <Chip
                key={src.key}
                label={subLabel}
                size="small"
                variant={isSourceActive ? "filled" : "outlined"}
                onClick={() => setSelectedSourceKey(src.key)}
                data-testid={`simulation-source-chip-${src.key}`}
                aria-pressed={isSourceActive}
                sx={isSourceActive ? SELECTED_CHIP_SX : undefined}
              />
            );
          })}
        </Stack>
      )}

      {/* Chart */}
      <Section variant="panel" sx={{ mb: 3 }}>
        <Stack
          direction="row"
          justifyContent="space-between"
          alignItems="center"
          mb={2}
        >
          <Typography variant="subtitle2" fontWeight={600}>
            {period && periodEnd ? "Usage over time" : "Daily usage"} —{" "}
            {detailLabel}
          </Typography>
          <Stack direction="row" spacing={1} alignItems="center">
            <Typography variant="caption" color="text.disabled">
              <LoadingValue loading={loading}>
                {fUsage(activeSource.current_usage, activeSource.display_unit)}
              </LoadingValue>{" "}
              total
            </Typography>
          </Stack>
        </Stack>
        <UsageChart
          dimension={detailDimensionKey}
          period={period}
          periodEnd={periodEnd}
          displayUnit={activeSource.display_unit}
        />
      </Section>

      {/* Workspace breakdown */}
      <Section variant="panel">
        <Typography variant="subtitle2" fontWeight={600} mb={2}>
          Usage by workspace — {detailLabel}
        </Typography>
        <WorkspaceBreakdown
          dimension={detailDimensionKey}
          period={period}
          periodEnd={periodEnd}
          displayUnit={activeSource.display_unit}
        />
      </Section>
    </Box>
  );
}
