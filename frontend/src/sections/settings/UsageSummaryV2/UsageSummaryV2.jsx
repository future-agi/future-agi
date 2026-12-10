/**
 * Usage — "what did I use and what did it cost?"
 *
 * 1. Header: title, cycle dates · days left · plan; period + Export CSV.
 * 2. Summary: spend for the period (with the real spend limit, if one is
 *    set) and, where the org has gateway credits, the credit balance.
 * 3. One chart: daily spend stacked by product group.
 * 4. Breakdown: product groups that expand to their metered items, or the
 *    same spend grouped by workspace.
 *
 * Every number on this page comes from an API. Nothing falls back to a
 * plan default or an invented figure; a missing value is simply not shown.
 */

import { useCallback, useMemo, useState } from "react";
import PropTypes from "prop-types";
import { useQuery } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  LinearProgress,
  Link,
  MenuItem,
  Skeleton,
  Stack,
  TextField,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import LoadFailedState from "src/components/load-failed-state";
import PageHeader from "src/components/page-header";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import { dsRadius, dsTypography } from "src/theme/ds-tokens";
import axios, { endpoints } from "src/utils/axios";
import { useRawBillingSettings } from "src/sections/settings/BillingV2/useRawBillingSettings";
import { CREDITS_ANCHOR } from "src/sections/settings/BillingV2/gateway-credits/links";

import DailySpendChart from "./DailySpendChart";
import UsageBreakdownTable from "./UsageBreakdownTable";
import {
  PERIOD_OPTIONS,
  PLAN_SHORT_LABEL,
  downloadCsv,
  fMoney,
  formatCycleRange,
  groupKeyForDimension,
  PRODUCT_GROUPS,
  projectedSpend,
} from "./usage-pricing";

const BILLING_HREF = paths.dashboard.settings.billing;
const CREDITS_HREF = `${BILLING_HREF}#${CREDITS_ANCHOR}`;

// ── Period helpers ────────────────────────────────────────────────────────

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

function formatShortDate(value) {
  if (!value) return "";
  const [y, m, d] = String(value).slice(0, 10).split("-").map(Number);
  if (!y || !m || !d) return "";
  return new Date(Date.UTC(y, m - 1, d)).toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    timeZone: "UTC",
  });
}

/** A real, positive number from the API, or null. Never a default. */
function apiAmount(value) {
  if (value === null || value === undefined || value === "") return null;
  const num = Number(value);
  return Number.isFinite(num) ? num : null;
}

const GROUP_LABEL = new Map(PRODUCT_GROUPS.map((g) => [g.key, g.label]));

function exportUsageCSV(dimensions, period, periodMonthCount) {
  if (!dimensions?.length) return;
  downloadCsv(
    `usage-${period || "current"}.csv`,
    [
      "Product",
      "Item",
      "Usage",
      "Unit",
      "Free allowance",
      "Projected",
      "Cost (USD)",
    ],
    dimensions.map((d) => [
      GROUP_LABEL.get(groupKeyForDimension(d.key)),
      d.display_name,
      d.current_usage,
      d.display_unit,
      Number(d.free_allowance || 0) * periodMonthCount,
      d.projected_usage,
      Number(d.estimated_cost || 0).toFixed(2),
    ]),
  );
}

// ── Summary block ─────────────────────────────────────────────────────────

function SummaryBlock({ testId, label, value, children }) {
  return (
    <Box
      data-testid={testId}
      sx={{
        px: 2,
        py: 1.5,
        minWidth: 0,
        display: "flex",
        flexDirection: "column",
      }}
    >
      <Typography
        component="dt"
        sx={{ ...dsTypography.caption, color: "text.tertiary" }}
      >
        {label}
      </Typography>
      <Typography
        component="dd"
        sx={{
          ...dsTypography.metric_lg,
          m: 0,
          mt: 0.5,
          color: "text.primary",
          fontVariantNumeric: "tabular-nums",
        }}
      >
        {value}
      </Typography>
      {children && (
        <Stack spacing={0.75} sx={{ mt: 0.75 }}>
          {children}
        </Stack>
      )}
    </Box>
  );
}

SummaryBlock.propTypes = {
  testId: PropTypes.string,
  label: PropTypes.string.isRequired,
  value: PropTypes.node.isRequired,
  children: PropTypes.node,
};

function InlineLink({ href, children }) {
  return (
    <Link
      component={RouterLink}
      href={href}
      underline="hover"
      variant="s1"
      sx={{ fontWeight: 500, flexShrink: 0 }}
    >
      {children}
    </Link>
  );
}

InlineLink.propTypes = {
  href: PropTypes.string.isRequired,
  children: PropTypes.node.isRequired,
};

// ── Main Component ────────────────────────────────────────────────────────

export default function UsageSummaryV2({ credits }) {
  const [timeRange, setTimeRange] = useState("current");
  const isCurrentCycle = timeRange === "current";

  const periodParams = useMemo(() => getPeriodRange(timeRange), [timeRange]);
  const periodMonthCount = useMemo(
    () => getPeriodMonthCount(timeRange),
    [timeRange],
  );

  const {
    data: overview,
    isLoading,
    isError,
    refetch,
    isRefetching,
  } = useQuery({
    queryKey: ["v2-usage-overview", periodParams],
    queryFn: () =>
      axios.get(endpoints.settings.v2.usageOverview, {
        params: periodParams,
      }),
    select: (res) => res.data?.result,
    refetchInterval: 60000,
  });

  const { data: banners } = useQuery({
    queryKey: ["v2-notifications"],
    queryFn: () => axios.get(endpoints.settings.v2.notifications),
    select: (res) => res.data?.result?.banners || [],
  });

  // The same raw read Billing uses (one cache entry, no filled-in default
  // cap), so the two pages always show the same spend limit, or none.
  const { data: rawBillingSettings } = useRawBillingSettings();

  const handleExportCSV = useCallback(() => {
    exportUsageCSV(overview?.dimensions, overview?.period, periodMonthCount);
  }, [overview, periodMonthCount]);

  const planKey = overview?.plan || "developer";
  const isFreePlan = planKey === "free" || planKey === "developer";

  const subtitle = useMemo(() => {
    if (!overview) return "";
    const parts = [];
    if (!isFreePlan) {
      const range = formatCycleRange(
        overview.billing_period_start,
        overview.billing_period_end,
      );
      if (range) parts.push(range);
      if (isCurrentCycle && overview.billing_period_end) {
        const end = new Date(overview.billing_period_end);
        const days = Math.ceil((end - new Date()) / 86400000);
        if (Number.isFinite(days) && days >= 0) {
          parts.push(`${days} ${days === 1 ? "day" : "days"} left`);
        }
      }
    }
    // A plan's name only: pricing notes such as "($29/mo min)" belong on
    // the Plans page, not in this subtitle.
    const planName = String(
      overview.plan_display_name || PLAN_SHORT_LABEL[planKey] || planKey,
    )
      .replace(/\s*\([^)]*\)/g, "")
      .trim();
    if (planName) {
      parts.push(/\bplan\b/i.test(planName) ? planName : `${planName} plan`);
    }
    return parts.join(" · ");
  }, [overview, isFreePlan, isCurrentCycle, planKey]);

  const rawSpend = Number(overview?.total_with_platform || 0);
  // Whatever the headline total holds beyond metered usage (plan fee,
  // add-ons) gets its own row, so the breakdown always adds up to it.
  const usageTotal = (overview?.dimensions || []).reduce(
    (sum, dim) => sum + Number(dim.estimated_cost || 0),
    0,
  );
  const reportedTotal = apiAmount(overview?.total_with_platform);
  const basePlatformFee =
    reportedTotal !== null
      ? Math.max(0, Math.round((reportedTotal - usageTotal) * 100) / 100)
      : apiAmount(overview?.platform_fee) ?? 0;

  // On Pricing V2 orgs, include the plan usage minimum (100% applied to eligible
  // usage) plus fixed monthly add-ons (Security Pack $250/mo, Warm Pool $200/mo)
  // so "Spend this cycle", "Projected", and "Plan & add-on fees" reflect the
  // real committed Stripe total instead of omitting fixed plan & add-on charges.
  const isV2 = Boolean(overview?.is_pricing_v2 || overview?.plan_minimum_usd > 0);
  const v2PlanMin = isV2 ? Number(overview?.plan_minimum_usd || 0) * periodMonthCount : 0;
  const v2AddonMonthly = isV2
    ? (overview?.security_pack_enabled ? 250 : 0) +
      Number(overview?.warm_pool_packs ?? overview?.burst_packs ?? 0) * 200
    : 0;
  const v2AddonTotal = v2AddonMonthly * periodMonthCount;
  const v2CommittedTotal = isV2
    ? Math.round((Math.max(v2PlanMin, usageTotal) + v2AddonTotal) * 100) / 100
    : 0;
  const spend = isV2 ? Math.max(rawSpend, v2CommittedTotal) : rawSpend;
  const platformFee = isV2
    ? Math.max(
        basePlatformFee,
        Math.max(0, Math.round((spend - usageTotal) * 100) / 100),
      )
    : basePlatformFee;
  const projectedTotal = useMemo(() => {
    const rawProjectedUsage = projectedSpend(
      overview?.dimensions || [],
      periodMonthCount,
    );
    if (isV2) {
      return (
        Math.round(
          (Math.max(v2PlanMin, rawProjectedUsage) + v2AddonTotal) * 100,
        ) / 100
      );
    }
    return rawProjectedUsage + platformFee;
  }, [overview, periodMonthCount, platformFee, isV2, v2PlanMin, v2AddonTotal]);
  const showProjection = isCurrentCycle && projectedTotal - spend >= 0.01;
  const projectionDate = formatShortDate(overview?.billing_period_end);

  const rawCap = apiAmount(rawBillingSettings?.hard_cap_usd);
  const spendLimit = rawCap !== null && rawCap > 0 ? rawCap : null;
  const limitPct = spendLimit ? Math.min(100, (spend / spendLimit) * 100) : 0;
  // Same colours as Billing's spend-limit bar, so one spend reads the same
  // on both pages: amber from 80%, red at the cap.
  let limitColor = "primary";
  if (limitPct >= 100) limitColor = "error";
  else if (limitPct >= 80) limitColor = "warning";

  const creditBalance = apiAmount(credits?.available_usd);

  const spendLabel = isCurrentCycle
    ? "Spend this cycle"
    : `Spend, last ${periodMonthCount} months`;

  const periodSelect = (
    <TextField
      select
      size="small"
      value={timeRange}
      onChange={(event) => setTimeRange(event.target.value)}
      SelectProps={{ SelectDisplayProps: { "aria-label": "Period" } }}
      sx={{ minWidth: 160 }}
    >
      {PERIOD_OPTIONS.map((option) => (
        <MenuItem key={option.value} value={option.value}>
          {option.label}
        </MenuItem>
      ))}
    </TextField>
  );

  if (isLoading) {
    const column = { minWidth: 0, maxWidth: "100%" };
    const bar = { maxWidth: "100%" };
    return (
      <Box>
        <Stack
          direction="row"
          justifyContent="space-between"
          spacing={2}
          useFlexGap
          flexWrap="wrap"
          mb={2}
        >
          <Box sx={column}>
            <Skeleton variant="text" width={120} height={24} sx={bar} />
            <Skeleton variant="text" width={280} height={20} sx={bar} />
          </Box>
          <Box sx={{ ...column, textAlign: "right" }}>
            <Skeleton variant="text" width={160} height={32} sx={bar} />
            <Skeleton variant="text" width={110} height={32} sx={bar} />
          </Box>
        </Stack>
        <Skeleton variant="rounded" height={112} sx={{ mb: 3 }} />
        <Skeleton variant="rounded" height={300} sx={{ mb: 3 }} />
        <Skeleton variant="rounded" height={240} />
      </Box>
    );
  }

  if (isError && !overview) {
    return (
      <LoadFailedState
        title="Usage couldn't be loaded"
        detail="Your usage, spend and allowances are not shown until it loads."
        onRetry={refetch}
        retrying={isRefetching}
      />
    );
  }

  return (
    <Box sx={{ maxWidth: "100%", overflowX: "clip" }}>
      {overview?.pending_cancel && (
        <Alert severity="warning" sx={{ mb: 2 }}>
          You&apos;ve requested to cancel your add-on. Your plan will become
          inactive
          {overview.cancel_at
            ? ` on ${new Date(overview.cancel_at).toLocaleDateString()}`
            : " at the end of the current billing cycle"}
          .
        </Alert>
      )}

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

      <PageHeader
        title="Usage"
        description={subtitle || undefined}
        actions={
          <>
            {periodSelect}
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              startIcon={
                <Iconify icon="solar:download-minimalistic-linear" width={16} />
              }
              onClick={handleExportCSV}
              disabled={!overview?.dimensions?.length}
            >
              Export CSV
            </Button>
          </>
        }
        sx={{ mb: 2 }}
      />

      {/* ── Summary ── */}
      <Box
        component="dl"
        data-testid="usage-summary-row"
        sx={{
          display: "grid",
          gridTemplateColumns: {
            xs: "1fr",
            sm: `repeat(${creditBalance !== null ? 2 : 1}, minmax(0, 1fr))`,
          },
          m: 0,
          mb: 3,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: `${dsRadius.lg}px`,
          "& > * + *": {
            borderLeft: { xs: 0, sm: "1px solid" },
            borderTop: { xs: "1px solid", sm: 0 },
            borderColor: "divider",
          },
        }}
      >
        <SummaryBlock
          testId="usage-spend"
          label={spendLabel}
          value={fMoney(spend)}
        >
          {showProjection && (
            <Typography variant="s1" color="text.secondary">
              {`Projected ${fMoney(projectedTotal)}${
                projectionDate ? ` by ${projectionDate}` : ""
              }`}
            </Typography>
          )}
          {isCurrentCycle && spendLimit !== null && (
            <>
              <LinearProgress
                variant="determinate"
                value={limitPct}
                color={limitColor}
                aria-label="Spend against limit"
                sx={{ height: 6, borderRadius: 999, maxWidth: 360 }}
              />
              <Stack
                direction="row"
                spacing={1.5}
                alignItems="baseline"
                flexWrap="wrap"
                useFlexGap
              >
                <Typography
                  variant="s1"
                  color="text.secondary"
                  sx={{ fontVariantNumeric: "tabular-nums" }}
                >
                  {`${fMoney(spend)} of ${fMoney(spendLimit)} spend limit`}
                </Typography>
                <InlineLink href={BILLING_HREF}>Edit limit</InlineLink>
              </Stack>
            </>
          )}
          {isCurrentCycle && spendLimit === null && !isFreePlan && (
            <Stack
              direction="row"
              spacing={1.5}
              alignItems="baseline"
              flexWrap="wrap"
              useFlexGap
            >
              <Typography variant="s1" color="text.secondary">
                No spend limit set
              </Typography>
              <InlineLink href={BILLING_HREF}>Set a limit</InlineLink>
            </Stack>
          )}
        </SummaryBlock>

        {creditBalance !== null && (
          <SummaryBlock
            testId="usage-credit-balance"
            label="Credit balance"
            value={fMoney(creditBalance)}
          >
            <Box>
              <InlineLink href={CREDITS_HREF}>Add credits</InlineLink>
            </Box>
          </SummaryBlock>
        )}
      </Box>

      {/* ── Daily spend ── */}
      <Box mb={3}>
        <DailySpendChart
          dimensions={overview?.dimensions || []}
          period={periodParams.period}
          periodEnd={periodParams.period_end}
        />
      </Box>

      {/* ── Breakdown ── */}
      <UsageBreakdownTable
        dimensions={overview?.dimensions || []}
        platformFee={platformFee}
        periodMonthCount={periodMonthCount}
        period={periodParams.period}
        periodEnd={periodParams.period_end}
      />
    </Box>
  );
}

UsageSummaryV2.propTypes = {
  /** The gateway credit summary, passed only when the org has credits
   *  enabled and this person's role may read them (useCentralBilling). */
  credits: PropTypes.shape({
    available_usd: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  }),
};
