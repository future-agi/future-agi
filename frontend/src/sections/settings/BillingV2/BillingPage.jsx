/**
 * Billing — "what will I pay, how do I pay, and where are my receipts?"
 *
 * On cloud, four sections, top to bottom:
 *  1. Plan & next invoice — the plan, its add-ons, one estimated total with a
 *     breakdown built only from the server's line items, and Change plan.
 *  2. Credits & spend limit — the AI Gateway credit balance (when the org has
 *     credits) beside the monthly hard cap, then a collapsed Advanced limits
 *     section: usage budgets, the per-run simulation limit, Gateway budgets.
 *  3. Payment method & billing details.
 *  4. History — Invoice history and, with credits, Credit activity.
 *
 * Every figure shown comes from the API. When a field is absent the page
 * says less; it never fills in a plan default, a sample amount or a date.
 *
 * Off cloud, the page is the AI Gateway credits alone; anyone with neither
 * cloud nor gateway credits goes to their profile.
 */

import EmptyState from "src/components/empty-state";
import PageHeader from "src/components/page-header";
import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import { Navigate } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Chip,
  Collapse,
  Divider,
  Drawer,
  IconButton,
  LinearProgress,
  Link,
  Skeleton,
  Stack,
  Tab,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tabs,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import LoadFailedState from "src/components/load-failed-state";
import { paths } from "src/routes/paths";
import axios, { endpoints } from "src/utils/axios";
import { formatExactMoney } from "src/sections/common/format/money";
import SimulationRunLimitCard from "src/sections/settings/UsageSummaryV2/SimulationRunLimitCard";
import BillingCard from "./BillingCard";
import BudgetManager from "./BudgetManager";
import CustomContractAndCreditsCard from "./CustomContractAndCreditsCard";
import DataRetentionSection from "./DataRetentionSection";
import PaymentMethods from "./PaymentMethods";
import SpendLimitPanel from "./SpendLimitPanel";
import GatewayCreditsSection from "./gateway-credits/GatewayCreditsSection";
import CreditActivity from "./gateway-credits/CreditActivity";
import { CREDITS_ANCHOR } from "./gateway-credits/links";
import { useCentralBilling } from "./useCentralBilling";
import { useCustomBillingSummary } from "./useCustomBillingSummary";
import { useRawBillingSettings } from "./useRawBillingSettings";
import { usePlansAndAddons } from "src/hooks/use-plans-and-addons";
import { PLAN_ALIAS_MAP } from "src/sections/settings/PricingV3/constants";
import { UNIFIED_PLANS } from "src/sections/settings/PricingV3/hostedSandboxPricing";
import { resolveSecurityPack } from "src/sections/settings/PricingV3/securityPack";

// Billing amounts always show cents ($128.40, never $128.4 or $50), with
// thousands grouped and every digit the API sends kept: a sub-cent rate
// stays exact. An absent amount reads "—", never $0.00.
const usd = (value) => formatExactMoney(value, { grouping: true });

const PRICING_URL = paths.dashboard.settings.pricing;
const USAGE_URL = paths.dashboard.settings.usageSummary;
const GATEWAY_BUDGETS_URL = paths.dashboard.gateway.budgets;

// Invoice plan names, written the way Settings > Usage names them.
const PLAN_NAMES = {
  developer: "Developer",
  free: "Developer",
  startup: "Startup Plan",
  team: "Team ($29/mo min)",
  business: "Business ($150/mo min)",
  business_security: "Business + Security Pack",
  enterprise: "Enterprise",
  payg: "Team ($29/mo min)",
  custom: "Custom",
};
const planName = (plan) => PLAN_NAMES[plan] || plan || "—";

// The plan's own name, without its price.
const PLAN_LABELS = {
  developer: "Developer",
  free: "Developer",
  startup: "Startup Plan",
  team: "Team",
  payg: "Team",
  business: "Business",
  business_security: "Business",
  enterprise: "Enterprise",
  custom: "Custom",
};

// List prices of the self-serve plans (Settings > Plans). Enterprise and
// custom plans are priced by contract, so no price is shown for them.
const PLAN_PRICES = {
  developer: "$0/mo",
  free: "$0/mo",
  team: "$29/mo",
  payg: "$29/mo",
  business: "$150/mo",
  business_security: "$150/mo",
};

// The plan price for the org's billing interval, quoted the way the Plans
// page quotes it: an annual org pays the yearly total, not the monthly list
// price. Falls back to the monthly price when the interval isn't known.
function planPriceLabel(plan, interval) {
  if (interval === "annual") {
    const total = UNIFIED_PLANS[PLAN_ALIAS_MAP[plan]]?.annualTotalUsd;
    if (total) return `$${total.toLocaleString("en-US")}/yr`;
  }
  return PLAN_PRICES[plan];
}

const STATUS_CONFIG = {
  paid: { color: "success", icon: "solar:check-circle-bold", label: "Paid" },
  draft: {
    color: "default",
    icon: "solar:clock-circle-linear",
    label: "Draft",
  },
  finalized: {
    color: "info",
    icon: "solar:clock-circle-linear",
    label: "Pending",
  },
  open: { color: "info", icon: "solar:clock-circle-linear", label: "Open" },
  failed: {
    color: "error",
    icon: "solar:danger-circle-linear",
    label: "Failed",
  },
  void: { color: "default", icon: "solar:danger-circle-linear", label: "Void" },
};

function StatusChip({ status }) {
  const config = STATUS_CONFIG[status] || STATUS_CONFIG.draft;
  return (
    <Chip
      icon={<Iconify icon={config.icon} width={16} />}
      label={config.label}
      size="small"
      color={config.color}
      variant="outlined"
    />
  );
}

StatusChip.propTypes = { status: PropTypes.string };

const MONTH_NAMES = [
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

// A calendar date sent as YYYY-MM-DD, written as "1 Dec 2026".
function calendarDay(value) {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value ?? "");
  const month = match && MONTH_NAMES[Number(match[2]) - 1];
  return month ? `${Number(match[3])} ${month} ${match[1]}` : null;
}

// The UTC calendar day (YYYY-MM-DD) of an instant the server sends, or null.
function utcDay(value) {
  const instant = new Date(value ?? "");
  return Number.isNaN(instant.getTime())
    ? null
    : instant.toISOString().slice(0, 10);
}

// This calendar month as Settings > Usage asks for it ("2026-12"), so both
// pages read (and share) the same usage overview.
function currentUsagePeriod() {
  const now = new Date();
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}`;
}

const pdfUrlOf = (inv) =>
  inv?.stripe_pdf_url || inv?.invoice_pdf || inv?.hosted_invoice_url || null;

const REMOVAL_ON_ISSUE_DATE =
  "If your change and this invoice fall at the same moment, the ending add-on may still be on this invoice.";

function SectionHeading({ id, children }) {
  return (
    <Typography id={id} component="h2" variant="subtitle1" fontWeight={600}>
      {children}
    </Typography>
  );
}

SectionHeading.propTypes = { id: PropTypes.string, children: PropTypes.node };

// ── 1. Plan & next invoice ─────────────────────────────────────────────────

// The add-ons positively known to be on. An empty list is never read as
// "none": the settings may simply not report add-ons. The Security Pack
// uses the same resolver as the Plans page, so the two never disagree.
function activeAddons(plan, settings, plansData) {
  const names = [];
  if (resolveSecurityPack({ plan, plansData, billingSettings: settings }))
    names.push("Security Pack");
  const pools = Number(
    settings?.addons?.warm_pools ??
      settings?.addons?.concurrency_burst_packs ??
      plansData?.warm_pools ??
      plansData?.burst_packs,
  );
  if (Number.isInteger(pools) && pools > 0)
    names.push(
      pools > 1 ? `Dedicated Warm Pool × ${pools}` : "Dedicated Warm Pool",
    );
  return names;
}

function finiteNonNegative(value) {
  if (value == null || value === "") return null;
  const n = Number(value);
  return Number.isFinite(n) && n >= 0 ? n : null;
}

function PlanAndInvoiceCard({ data, usageOverview }) {
  const headingId = useId();
  const breakdownId = useId();
  const [breakdownOpen, setBreakdownOpen] = useState(false);
  const { data: settings } = useRawBillingSettings();

  const plan = data?.plan;
  const isDeveloper = plan === "free" || plan === "developer";
  // Plans' reply gives the billing interval and the Security Pack. While it
  // loads, the price and add-ons wait rather than flash a monthly price or a
  // stale add-on that then changes.
  const { data: plansData, isLoading: plansLoading } = usePlansAndAddons(
    Boolean(plan) && !isDeveloper,
    { errorHandled: true },
  );
  const label = plan ? PLAN_LABELS[plan] || plan : null;
  const price = plansLoading
    ? null
    : planPriceLabel(plan, plansData?.billing_interval);
  const lineItems = Array.isArray(data?.line_items) ? data.line_items : [];

  const issued = calendarDay(data?.issue_date);
  const nothingToInvoice =
    issued !== null && lineItems.length === 0 && Number(data?.total) === 0;
  const removalOnIssueDate =
    issued !== null &&
    Boolean(data?.pending_cancel) &&
    (!data?.cancel_at || utcDay(data.cancel_at) === data.issue_date);

  let subline = data?.period || null;
  if (issued) {
    subline = nothingToInvoice
      ? "Nothing to invoice so far."
      : `Invoice date ${issued}`;
  }

  const cycleEnd = calendarDay(data?.current_period_end);
  const addons = isDeveloper ? [] : activeAddons(plan, settings, plansData);

  // Eligible usage vs plan minimum drawdown — strictly API-driven, never invented.
  const eligibleUsageUsd = finiteNonNegative(
    data?.eligible_usage_usd ?? usageOverview?.eligible_usage_usd,
  );
  const planMinimumUsd = finiteNonNegative(
    data?.plan_minimum_usd ?? usageOverview?.plan_minimum_usd,
  );
  const showMinimumDrawdown =
    !isDeveloper &&
    eligibleUsageUsd != null &&
    planMinimumUsd != null &&
    planMinimumUsd > 0;
  const drawdownPct = showMinimumDrawdown
    ? Math.min(100, (eligibleUsageUsd / planMinimumUsd) * 100)
    : 0;
  const remainingMinimumUsd = showMinimumDrawdown
    ? Math.max(0, planMinimumUsd - eligibleUsageUsd)
    : 0;
  const overageUsd = showMinimumDrawdown
    ? Math.max(0, eligibleUsageUsd - planMinimumUsd)
    : 0;

  let planDetail = null;
  if (!data || !plan) {
    planDetail = (
      <Typography variant="body2" color="text.secondary">
        Your plan details aren&apos;t available right now.
      </Typography>
    );
  } else if (isDeveloper) {
    planDetail = (
      <Typography variant="body2" color="text.secondary">
        You&apos;re on the Developer plan. No billing this period.
      </Typography>
    );
  }

  return (
    <BillingCard
      aria-labelledby={headingId}
      data-testid="plan-invoice-card"
    >
      <Typography
        id={headingId}
        component="h2"
        variant="overline"
        color="text.secondary"
        display="block"
        mb={1.5}
      >
        Plan &amp; next invoice
      </Typography>

      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: { xs: "1fr", md: "minmax(0, 1fr) auto" },
          gap: { xs: 2.5, md: 4 },
          alignItems: "start",
        }}
      >
        {/* The plan */}
        <Box minWidth={0}>
          {label && (
            <Stack
              direction="row"
              alignItems="baseline"
              spacing={1}
              flexWrap="wrap"
              useFlexGap
            >
              <Typography
                variant="h5"
                fontWeight={600}
                data-testid="plan-badge"
              >
                {label}
              </Typography>
              {price && (
                <Typography
                  variant="body1"
                  color="text.secondary"
                  sx={{ fontVariantNumeric: "tabular-nums" }}
                >
                  {price}
                </Typography>
              )}
            </Stack>
          )}
          {planDetail}
          {!isDeveloper && cycleEnd && (
            <Typography variant="body2" color="text.secondary" mt={0.5}>
              Current cycle ends {cycleEnd}
            </Typography>
          )}
          {data && plan && !isDeveloper && (
            <Typography
              variant="body2"
              color="text.secondary"
              mt={0.5}
              data-testid="plan-addons"
            >
              {plansLoading ? (
                <Skeleton variant="text" width={180} />
              ) : addons.length > 0 ? (
                <>
                  Add-ons: {addons.join(", ")}
                  {" · "}
                  <Link href={PRICING_URL} underline="hover">
                    Manage on Plans
                  </Link>
                </>
              ) : (
                <Link href={PRICING_URL} underline="hover">
                  Manage add-ons on Plans
                </Link>
              )}
            </Typography>
          )}
        </Box>

        {/* The one estimated total */}
        {data && plan && !isDeveloper && (
          <Box
            data-testid="next-invoice-estimate"
            sx={{ textAlign: { xs: "left", md: "right" }, minWidth: 0 }}
          >
            <Typography variant="caption" color="text.secondary">
              {issued ? "Next invoice (estimate)" : "Current period (estimate)"}
            </Typography>
            <Typography
              variant="h4"
              fontWeight={600}
              sx={{ fontVariantNumeric: "tabular-nums" }}
            >
              {usd(data.total)}
            </Typography>
            {subline && (
              <Typography variant="body2" color="text.secondary">
                {subline}
              </Typography>
            )}
            {removalOnIssueDate && (
              <Typography
                variant="caption"
                color="text.secondary"
                display="block"
                sx={{ maxWidth: 320, mt: 0.5, ml: { md: "auto" } }}
              >
                {REMOVAL_ON_ISSUE_DATE}
              </Typography>
            )}
          </Box>
        )}
      </Box>

      {showMinimumDrawdown && (
        <Box mt={2} data-testid="minimum-drawdown-bar">
          <Stack
            direction={{ xs: "column", sm: "row" }}
            justifyContent="space-between"
            alignItems={{ xs: "flex-start", sm: "baseline" }}
            spacing={0.5}
            mb={0.75}
          >
            <Typography
              variant="body2"
              sx={{ fontVariantNumeric: "tabular-nums" }}
            >
              <Box component="span" fontWeight={600}>
                {usd(eligibleUsageUsd)}
              </Box>{" "}
              of {usd(planMinimumUsd)} monthly minimum used
            </Typography>
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ fontVariantNumeric: "tabular-nums" }}
            >
              {overageUsd > 0
                ? `Minimum met · ${usd(overageUsd)} metered overage`
                : `100% credited · ${usd(remainingMinimumUsd)} remaining`}
            </Typography>
          </Stack>
          <LinearProgress
            variant="determinate"
            value={drawdownPct}
            color={overageUsd > 0 ? "success" : "primary"}
            aria-label="Eligible usage against monthly minimum"
            sx={{ height: 5, borderRadius: 999 }}
          />
        </Box>
      )}

      <Divider sx={{ my: 2.5 }} />

      <Stack
        direction={{ xs: "column", sm: "row" }}
        justifyContent="space-between"
        alignItems={{ xs: "flex-start", sm: "center" }}
        spacing={1.5}
      >
        <Box>
          {lineItems.length > 0 && (
            <Button
              variant="text"
              size="small"
              color="inherit"
              onClick={() => setBreakdownOpen((open) => !open)}
              aria-expanded={breakdownOpen}
              aria-controls={breakdownId}
              endIcon={
                <Iconify
                  icon={
                    breakdownOpen
                      ? "solar:alt-arrow-up-linear"
                      : "solar:alt-arrow-down-linear"
                  }
                  width={16}
                />
              }
              data-testid="see-breakdown-btn"
              sx={{ ml: -1 }}
            >
              {breakdownOpen ? "Hide breakdown" : "See breakdown"}
            </Button>
          )}
        </Box>
        <Stack direction="row" alignItems="center" spacing={2}>
          <Link
            href={USAGE_URL}
            underline="hover"
            variant="body2"
            data-testid="view-usage-btn"
          >
            View usage →
          </Link>
          <Button
            variant="contained"
            color="primary"
            size="small"
            href={PRICING_URL}
            data-testid="change-plan-btn"
          >
            Change plan
          </Button>
        </Stack>
      </Stack>
      {/* Breakdown: only the server's own line items. */}
      {lineItems.length > 0 && (
        <Collapse in={breakdownOpen} id={breakdownId}>
          <Box
            sx={{
              mt: 2,
              p: 2,
              borderRadius: 1.5,
              border: "1px solid",
              borderColor: "divider",
            }}
          >
            <Table size="small" aria-label="Next invoice breakdown">
              <TableBody>
                {lineItems.map((item, i) => (
                  <TableRow key={`${item.description}-${i}`}>
                    <TableCell sx={{ pl: 0 }}>
                      <Typography variant="body2">{item.description}</Typography>
                    </TableCell>
                    <TableCell
                      align="right"
                      sx={{ fontVariantNumeric: "tabular-nums", pr: 0 }}
                    >
                      <Typography
                        variant="body2"
                        fontWeight={500}
                        color={
                          Number(item.amount) < 0
                            ? "success.main"
                            : "text.primary"
                        }
                      >
                        {usd(item.amount)}
                      </Typography>
                    </TableCell>
                  </TableRow>
                ))}
                <TableRow>
                  <TableCell sx={{ pl: 0, borderBottom: 0 }}>
                    <Typography variant="subtitle2" fontWeight={600}>
                      Total
                    </Typography>
                  </TableCell>
                  <TableCell
                    align="right"
                    sx={{
                      fontVariantNumeric: "tabular-nums",
                      pr: 0,
                      borderBottom: 0,
                    }}
                  >
                    <Typography variant="subtitle2" fontWeight={600}>
                      {usd(data.total)}
                    </Typography>
                  </TableCell>
                </TableRow>
              </TableBody>
            </Table>
          </Box>
        </Collapse>
      )}

    </BillingCard>
  );
}

PlanAndInvoiceCard.propTypes = {
  data: PropTypes.shape({
    plan: PropTypes.string,
    period: PropTypes.string,
    current_period_end: PropTypes.string,
    issue_date: PropTypes.string,
    pending_cancel: PropTypes.bool,
    cancel_at: PropTypes.string,
    total: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
    eligible_usage_usd: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
    plan_minimum_usd: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
    line_items: PropTypes.arrayOf(
      PropTypes.shape({
        description: PropTypes.string,
        amount: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
      }),
    ),
  }),
  usageOverview: PropTypes.shape({
    eligible_usage_usd: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
    plan_minimum_usd: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  }),
};

// ── 2. Credits & spend limit ───────────────────────────────────────────────

// A total-spend pause budget that fired in this (UTC) billing period may be
// holding the whole organization's usage paused; BudgetManager says so on its
// row. Advanced limits then starts open so that notice is never hidden.
function mayHoldPause(budget) {
  return (
    budget?.is_active !== false &&
    budget?.scope === "total_spend" &&
    budget?.action === "pause" &&
    budget?.last_triggered_period === new Date().toISOString().slice(0, 7)
  );
}

function AdvancedLimits() {
  const regionId = useId();
  const [toggled, setToggled] = useState(null);
  const { data: budgets } = useQuery({
    queryKey: ["v2-budgets"],
    queryFn: () => axios.get(endpoints.settings.v2.budgets),
    select: (res) => res.data?.result?.budgets || [],
    enabled: Boolean(endpoints?.settings?.v2?.budgets),
  });
  const budgetCount = Array.isArray(budgets) ? budgets.length : 0;
  const pauseInForce = Array.isArray(budgets) && budgets.some(mayHoldPause);
  const open = toggled ?? pauseInForce;
  const setOpen = (update) => setToggled(update(open));

  return (
    <Box>
      <Stack
        direction={{ xs: "column", sm: "row" }}
        alignItems={{ xs: "flex-start", sm: "center" }}
        spacing={{ xs: 0, sm: 1.5 }}
      >
        <Button
          variant="text"
          color="inherit"
          size="small"
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
          aria-controls={regionId}
          startIcon={
            <Iconify
              icon={
                open ? "solar:alt-arrow-down-linear" : "solar:alt-arrow-right-linear"
              }
              width={16}
            />
          }
          data-testid="advanced-limits-toggle"
          sx={{ ml: -1 }}
        >
          Advanced limits
        </Button>
        <Typography variant="caption" color="text.secondary">
          Usage budgets, a per-run simulation limit and AI Gateway budgets
          {budgetCount > 0
            ? ` · ${budgetCount} usage budget${budgetCount === 1 ? "" : "s"} set`
            : ""}
          {pauseInForce ? " · a spend budget may be pausing usage" : ""}
        </Typography>
      </Stack>
      {/* Stays mounted while collapsed: budgets keep loading and their
          notices stay in the page. */}
      <Collapse in={open} id={regionId}>
        <Box pt={2.5}>
          <BudgetManager />
          <SimulationRunLimitCard />
          <Stack
            direction={{ xs: "column", sm: "row" }}
            alignItems={{ xs: "flex-start", sm: "center" }}
            spacing={1}
            mt={3}
          >
            <Typography variant="body2" color="text.secondary">
              Limits on AI Gateway keys, models and teams live in AI Gateway.
            </Typography>
            <Link href={GATEWAY_BUDGETS_URL} underline="hover" variant="body2">
              AI Gateway budgets →
            </Link>
          </Stack>
        </Box>
      </Collapse>
    </Box>
  );
}

function CreditsAndSpendCard({ creditsSection, spend }) {
  const headingId = useId();
  const withCredits = Boolean(creditsSection);

  return (
    <BillingCard
      aria-labelledby={headingId}
      data-testid="credits-spend-card"
    >
      <Box mb={2.5}>
        <SectionHeading id={headingId}>
          {withCredits ? "Credits & spend limit" : "Spend limit"}
        </SectionHeading>
      </Box>
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: {
            xs: "1fr",
            md: withCredits ? "minmax(0, 1fr) minmax(0, 1fr)" : "1fr",
          },
          gap: { xs: 3, md: 0 },
        }}
      >
        {withCredits && (
          <Box sx={{ pr: { md: 3 }, minWidth: 0 }}>{creditsSection}</Box>
        )}
        <Box
          sx={
            withCredits
              ? {
                  pl: { md: 3 },
                  pt: { xs: 3, md: 0 },
                  borderLeft: { md: "1px solid" },
                  borderTop: { xs: "1px solid", md: "none" },
                  borderColor: { xs: "divider", md: "divider" },
                  minWidth: 0,
                }
              : { minWidth: 0 }
          }
        >
          <SpendLimitPanel
            spend={spend}
            title={withCredits ? "Spend limit" : null}
          />
        </Box>
      </Box>
      <Divider sx={{ my: 2.5 }} />
      <AdvancedLimits />
    </BillingCard>
  );
}

CreditsAndSpendCard.propTypes = {
  creditsSection: PropTypes.node,
  spend: PropTypes.number,
};

// ── 4. History ─────────────────────────────────────────────────────────────

function InvoiceBreakdownDrawer({ invoice, onClose }) {
  const open = Boolean(invoice);
  const { data: detail, isFetching } = useQuery({
    queryKey: ["v2-invoice-detail", invoice?.id],
    queryFn: () => axios.get(endpoints.settings.v2.invoiceDetail(invoice.id)),
    select: (res) => res.data?.result,
    enabled: open,
  });
  const pdfUrl = pdfUrlOf(invoice);

  return (
    <Drawer
      anchor="right"
      open={open}
      onClose={onClose}
      PaperProps={{
        sx: {
          width: { xs: "100%", sm: 480 },
          p: 3,
          display: "flex",
          flexDirection: "column",
          gap: 2.5,
        },
      }}
    >
      {invoice && (
        <>
          <Stack
            direction="row"
            justifyContent="space-between"
            alignItems="flex-start"
            spacing={2}
          >
            <Box>
              <Typography variant="subtitle1" fontWeight={600}>
                Invoice breakdown
              </Typography>
              <Typography variant="caption" color="text.secondary">
                {invoice.invoice_number || invoice.number || invoice.id} ·{" "}
                {invoice.period_start} — {invoice.period_end}
              </Typography>
            </Box>
            <IconButton
              size="small"
              onClick={onClose}
              aria-label="Close invoice breakdown"
            >
              <Iconify icon="solar:close-circle-linear" width={22} />
            </IconButton>
          </Stack>

          <Stack
            direction="row"
            justifyContent="space-between"
            alignItems="center"
            sx={{
              p: 2,
              borderRadius: 2,
              border: "1px solid",
              borderColor: "divider",
            }}
          >
            <Box>
              <Typography
                variant="caption"
                color="text.secondary"
                data-testid="invoice-plan-name"
              >
                {planName(invoice.plan)}
              </Typography>
              <Typography
                variant="h5"
                fontWeight={600}
                sx={{ fontVariantNumeric: "tabular-nums" }}
              >
                {usd(invoice.total)}
              </Typography>
            </Box>
            <StatusChip status={invoice.status} />
          </Stack>

          <Box sx={{ flex: 1, overflowY: "auto" }}>
            {isFetching ? (
              <Skeleton variant="rounded" height={140} />
            ) : detail?.line_items?.length > 0 ? (
              <Table size="small">
                <TableHead>
                  <TableRow>
                    <TableCell sx={{ pl: 0 }}>Item</TableCell>
                    <TableCell align="right">Qty</TableCell>
                    <TableCell align="right" sx={{ pr: 0 }}>
                      Amount
                    </TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {detail.line_items.map((item, i) => (
                    <TableRow
                      key={`${item.line_type || "item"}-${item.dimension || ""}-${i}`}
                    >
                      <TableCell sx={{ pl: 0 }}>
                        <Typography variant="body2">
                          {item.description}
                        </Typography>
                        {item.unit_price ? (
                          <Typography variant="caption" color="text.secondary">
                            {usd(item.unit_price)}
                            {item.unit ? ` / ${item.unit}` : ""}
                          </Typography>
                        ) : null}
                      </TableCell>
                      <TableCell
                        align="right"
                        sx={{ fontVariantNumeric: "tabular-nums" }}
                      >
                        <Typography variant="caption">
                          {item.quantity
                            ? `${Number(item.quantity).toLocaleString()} ${item.unit || ""}`
                            : "—"}
                        </Typography>
                      </TableCell>
                      <TableCell
                        align="right"
                        sx={{ fontVariantNumeric: "tabular-nums", pr: 0 }}
                      >
                        <Typography
                          variant="body2"
                          fontWeight={500}
                          color={
                            item.amount < 0 ? "success.main" : "text.primary"
                          }
                        >
                          {usd(item.amount)}
                        </Typography>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            ) : (
              <Typography variant="body2" color="text.secondary">
                No line item details available.
              </Typography>
            )}
          </Box>

          <Stack direction="row" spacing={1} justifyContent="flex-end">
            {pdfUrl && (
              <Button
                variant="contained"
                size="small"
                href={pdfUrl}
                target="_blank"
                rel="noopener noreferrer"
                startIcon={
                  <Iconify icon="solar:download-minimalistic-linear" width={18} />
                }
              >
                Download PDF
              </Button>
            )}
            <Button variant="outlined" size="small" onClick={onClose}>
              Close
            </Button>
          </Stack>
        </>
      )}
    </Drawer>
  );
}

InvoiceBreakdownDrawer.propTypes = {
  invoice: PropTypes.object,
  onClose: PropTypes.func.isRequired,
};

function InvoiceRow({ inv, isLast, onOpen }) {
  const lastLine = isLast ? { borderBottom: 0 } : undefined;
  const pdfUrl = pdfUrlOf(inv);
  const invoiceNumber = inv.invoice_number || inv.number;
  const open = () => onOpen(inv);

  return (
    <TableRow
      hover
      tabIndex={0}
      onClick={open}
      onKeyDown={(e) => {
        if (e.target !== e.currentTarget) return;
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          open();
        }
      }}
      aria-label={`Open invoice ${invoiceNumber || `${inv.period_start} — ${inv.period_end}`}`}
      sx={{ cursor: "pointer" }}
    >
      <TableCell sx={lastLine}>
        <Typography variant="body2" sx={{ fontVariantNumeric: "tabular-nums" }}>
          {inv.period_start} — {inv.period_end}
        </Typography>
      </TableCell>
      <TableCell sx={{ fontVariantNumeric: "tabular-nums", ...lastLine }}>
        <Typography
          variant="body2"
          color={invoiceNumber ? "text.primary" : "text.secondary"}
        >
          {invoiceNumber || "—"}
        </Typography>
      </TableCell>
      <TableCell
        align="right"
        sx={{ fontVariantNumeric: "tabular-nums", ...lastLine }}
      >
        <Typography variant="body2" fontWeight={600}>
          {usd(inv.total)}
        </Typography>
      </TableCell>
      <TableCell sx={lastLine}>
        <StatusChip status={inv.status} />
      </TableCell>
      <TableCell align="right" sx={lastLine}>
        {pdfUrl ? (
          <IconButton
            size="small"
            href={pdfUrl}
            target="_blank"
            rel="noopener noreferrer"
            title="Download PDF"
            aria-label="Download invoice PDF"
            onClick={(e) => e.stopPropagation()}
            onKeyDown={(e) => e.stopPropagation()}
          >
            <Iconify icon="solar:download-minimalistic-linear" width={20} />
          </IconButton>
        ) : (
          <Typography variant="body2" color="text.secondary">
            —
          </Typography>
        )}
      </TableCell>
    </TableRow>
  );
}

InvoiceRow.propTypes = {
  inv: PropTypes.shape({
    id: PropTypes.string,
    invoice_number: PropTypes.string,
    number: PropTypes.string,
    period_start: PropTypes.string,
    period_end: PropTypes.string,
    plan: PropTypes.string,
    total: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
    status: PropTypes.string,
    stripe_pdf_url: PropTypes.string,
    invoice_pdf: PropTypes.string,
    hosted_invoice_url: PropTypes.string,
  }).isRequired,
  isLast: PropTypes.bool,
  onOpen: PropTypes.func.isRequired,
};

function InvoiceTable() {
  const [drawerInvoice, setDrawerInvoice] = useState(null);
  const {
    data: invoices,
    isLoading,
    isError,
    refetch,
    isRefetching,
  } = useQuery({
    queryKey: ["v2-invoices"],
    queryFn: () => axios.get(endpoints.settings.v2.invoices),
    select: (res) => res.data?.result?.invoices || [],
  });

  if (isLoading) return <Skeleton variant="rounded" height={160} />;

  if (isError && !invoices) {
    return (
      <LoadFailedState
        title="Invoices couldn't be loaded"
        onRetry={refetch}
        retrying={isRefetching}
      />
    );
  }

  if (!invoices || invoices.length === 0) {
    return (
      <EmptyState
        icon="solar:document-text-linear"
        title="No invoices"
        description="Issued invoices are listed here."
        sx={{ pt: 5, pb: 5 }}
      />
    );
  }

  return (
    <Box sx={{ overflowX: "auto" }}>
      <Table size="small" aria-label="Invoices">
        <TableHead>
          <TableRow>
            <TableCell>Date</TableCell>
            <TableCell>Invoice #</TableCell>
            <TableCell align="right">Amount</TableCell>
            <TableCell>Status</TableCell>
            <TableCell align="right">PDF</TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {invoices.map((inv, i) => (
            <InvoiceRow
              key={inv.id}
              inv={inv}
              isLast={i === invoices.length - 1}
              onOpen={setDrawerInvoice}
            />
          ))}
        </TableBody>
      </Table>
      <InvoiceBreakdownDrawer
        invoice={drawerInvoice}
        onClose={() => setDrawerInvoice(null)}
      />
    </Box>
  );
}

function HistoryCard({ withCreditActivity }) {
  const headingId = useId();
  const [tab, setTab] = useState("invoices");
  const current = withCreditActivity ? tab : "invoices";

  return (
    <BillingCard
      aria-labelledby={withCreditActivity ? undefined : headingId}
      aria-label={withCreditActivity ? "Billing history" : undefined}
      data-testid="billing-history-card"
      sx={withCreditActivity ? { pt: { xs: 1, sm: 1.5 } } : undefined}
    >
      {withCreditActivity ? (
        <Tabs
          value={current}
          onChange={(_, value) => setTab(value)}
          aria-label="Billing history"
          sx={{ mb: 2, borderBottom: 1, borderColor: "divider" }}
        >
          <Tab
            value="invoices"
            label="Invoice history"
            id="billing-history-tab-invoices"
            aria-controls="billing-history-panel-invoices"
          />
          <Tab
            value="credits"
            label="Credit activity"
            id="billing-history-tab-credits"
            aria-controls="billing-history-panel-credits"
          />
        </Tabs>
      ) : (
        <Box mb={2}>
          <SectionHeading id={headingId}>Invoice history</SectionHeading>
        </Box>
      )}

      {current === "invoices" && (
        <Box
          role={withCreditActivity ? "tabpanel" : undefined}
          id="billing-history-panel-invoices"
          aria-labelledby={
            withCreditActivity ? "billing-history-tab-invoices" : undefined
          }
        >
          <InvoiceTable />
        </Box>
      )}
      {current === "credits" && (
        <Box
          role="tabpanel"
          id="billing-history-panel-credits"
          aria-labelledby="billing-history-tab-credits"
        >
          <CreditActivity />
        </Box>
      )}
    </BillingCard>
  );
}

HistoryCard.propTypes = { withCreditActivity: PropTypes.bool };

// ── Main Page ──────────────────────────────────────────────────────────────

export default function BillingPageV2() {
  const {
    isCloud,
    creditsAvailable,
    platformWalletAvailable,
    creditsError,
    retryCredits,
    creditsRetrying,
    isLoading: accessLoading,
  } = useCentralBilling();
  const showCredits = Boolean(creditsAvailable || platformWalletAvailable);

  const {
    data: billingData,
    isLoading: platformLoading,
    isError,
    refetch,
    isRefetching,
  } = useQuery({
    queryKey: ["v2-billing-overview"],
    queryFn: () => axios.get(endpoints.settings.v2.billingOverview),
    select: (res) => res.data?.result,
    enabled: isCloud,
  });

  const { data: notifications } = useQuery({
    queryKey: ["v2-notifications"],
    queryFn: () => axios.get(endpoints.settings.v2.notifications),
    select: (res) => res.data?.result?.banners || [],
    enabled: isCloud,
  });

  const [dismissedBanners, setDismissedBanners] = useState(new Set());
  const isLoading = accessLoading || (isCloud && platformLoading);

  if (!isLoading && !isCloud && !creditsAvailable && !creditsError) {
    return <Navigate to="/dashboard/settings/profile-settings" replace />;
  }

  if (isLoading) {
    return (
      <Box>
        <Skeleton variant="text" width={200} height={36} />
        <Skeleton variant="rounded" height={200} sx={{ mt: 2 }} />
        <Skeleton variant="rounded" height={300} sx={{ mt: 3 }} />
      </Box>
    );
  }

  const header = (
    <PageHeader
      title="Billing"
      description={
        isCloud
          ? "Your plan and next invoice, credits and spend limit, payment details and invoices."
          : "Future AGI credits for the AI Gateway."
      }
      sx={{ mb: 3 }}
    />
  );

  // The credits error and the credits themselves are independent: during a
  // failed refetch with cached data both show, and the section (the page's
  // one checkout-return owner) stays mounted throughout.
  const creditsFragment = (variant) =>
    showCredits || creditsError ? (
      <>
        {creditsError && (
          <Box
            component="section"
            id={CREDITS_ANCHOR}
            aria-label="AI Gateway credits"
          >
            <LoadFailedState
              title="AI Gateway credits couldn't be loaded"
              detail="Your credit balance and history are not shown until the summary loads."
              onRetry={retryCredits}
              retrying={creditsRetrying}
            />
          </Box>
        )}
        {showCredits && <GatewayCreditsSection variant={variant} />}
      </>
    ) : null;

  if (isCloud && isError && !billingData) {
    const credits = creditsFragment("full");
    return (
      <Box>
        {header}
        <LoadFailedState
          title="Billing couldn't be loaded"
          detail="Your plan, next invoice and invoice history are not shown until billing loads."
          onRetry={refetch}
          retrying={isRefetching}
        />
        {credits && <Box mt={4}>{credits}</Box>}
      </Box>
    );
  }

  return (
    <Box>
      {header}

      {!isCloud && (
        <Box sx={{ pb: 10, pr: { xs: 0, lg: 10 } }}>
          {creditsFragment("full")}
        </Box>
      )}

      {isCloud && (
        <PlatformBilling
          billingData={billingData}
          notifications={notifications}
          dismissedBanners={dismissedBanners}
          setDismissedBanners={setDismissedBanners}
          creditsSection={creditsFragment("summary")}
          creditsAvailable={showCredits}
        />
      )}
    </Box>
  );
}

// The cloud platform billing: the four sections.
function PlatformBilling({
  billingData,
  notifications,
  dismissedBanners,
  setDismissedBanners,
  creditsSection,
  creditsAvailable,
}) {
  // This cycle's spend, the same figure Settings > Usage shows. Only drawn
  // against the cap when the server sends it.
  const usageUrl = endpoints?.settings?.v2?.usageOverview;
  const period = currentUsagePeriod();
  const { data: usageOverview } = useQuery({
    queryKey: ["v2-usage-overview", { period }],
    queryFn: () => axios.get(usageUrl, { params: { period } }),
    select: (res) => res.data?.result,
    enabled: Boolean(usageUrl),
    meta: { errorHandled: true },
  });
  const spendRaw = usageOverview?.total_with_platform;
  const spendNum =
    spendRaw == null || spendRaw === "" ? null : Number(spendRaw);
  const spend = Number.isFinite(spendNum) ? spendNum : null;

  const { data: customBilling } = useCustomBillingSummary(
    !billingData?.custom_contract && !billingData?.scoped_credits,
  );
  const customContract =
    billingData?.custom_contract ?? customBilling?.custom_contract ?? null;
  const scopedCredits =
    billingData?.scoped_credits ?? customBilling?.scoped_credits ?? null;

  const banners = (notifications || []).filter(
    (b) => !dismissedBanners.has(b.id),
  );

  return (
    <Stack spacing={3} sx={{ pb: 10, pr: { xs: 0, lg: 10 } }}>
      {banners.length > 0 && (
        <Stack spacing={1}>
          {banners.map((banner) => (
            <Alert
              key={banner.id}
              severity={banner.type === "error" ? "error" : "warning"}
              onClose={
                banner.dismissible
                  ? () =>
                      setDismissedBanners(
                        (prev) => new Set([...prev, banner.id]),
                      )
                  : undefined
              }
              action={
                banner.action?.url ? (
                  <Button color="inherit" size="small" href={banner.action.url}>
                    {banner.action.label || "View"}
                  </Button>
                ) : undefined
              }
            >
              {banner.message}
            </Alert>
          ))}
        </Stack>
      )}

      {billingData?.pending_cancel && (
        <Alert severity="warning">
          You&apos;ve requested to cancel your add-on. Your plan will become
          inactive
          {billingData.cancel_at
            ? ` on ${new Date(billingData.cancel_at).toLocaleDateString()}`
            : " at the end of the current billing cycle"}
          .
        </Alert>
      )}

      {/* 0. Custom contract, Mercury bank transfer & category-scoped monthly credits */}
      <CustomContractAndCreditsCard
        customContract={customContract}
        scopedCredits={scopedCredits}
      />

      {/* 1. Plan & next invoice */}
      <PlanAndInvoiceCard data={billingData} usageOverview={usageOverview} />

      {/* 2. Credits & spend limit */}
      <CreditsAndSpendCard creditsSection={creditsSection} spend={spend} />

      {/* 3. Data retention & log storage */}
      <DataRetentionSection plan={billingData?.plan} />

      {/* 4. Payment method & billing details */}
      <PaymentMethods showBillingProfile />

      {/* 5. Invoice history & credit activity */}
      <HistoryCard withCreditActivity={Boolean(creditsAvailable)} />
    </Stack>
  );
}

PlatformBilling.propTypes = {
  billingData: PropTypes.object,
  notifications: PropTypes.array,
  dismissedBanners: PropTypes.instanceOf(Set).isRequired,
  setDismissedBanners: PropTypes.func.isRequired,
  creditsSection: PropTypes.node,
  creditsAvailable: PropTypes.bool,
};
