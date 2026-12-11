/**
 * Settings › Plans
 *
 * Answers one question: "which plan should I be on?"
 *
 * - Calm header: "Plans", an honest subtitle built only from API fields, and a
 *   Monthly | Annual toggle.
 * - Four plan cards: price, one plain sentence, four bullets, one button.
 * - Add-ons (Security Pack, Dedicated Warm Pool) sit under the plan cards.
 * - Every plan change that can charge money goes through a confirmation step
 *   before any request is sent.
 * - "Compare plans" (collapsed) lists only what differs between plans; full
 *   metered rates live in the "All usage rates" drawer.
 */

import React, { useState, useCallback, useEffect, useMemo } from "react";
import PropTypes from "prop-types";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  Accordion,
  AccordionDetails,
  AccordionSummary,
  Alert,
  Box,
  Button,
  Chip,
  DialogContent,
  Divider,
  Drawer,
  IconButton,
  Link,
  Paper,
  Skeleton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import PageHeader from "src/components/page-header";
import Section from "src/components/section";
import Iconify from "src/components/iconify";
import LoadFailedState from "src/components/load-failed-state";
import CustomDialog from "src/sections/develop-detail/Common/CustomDialog/CustomDialog";
import ConfirmDowngrade from "src/pages/dashboard/settings/ConfirmDowngrade";
import {
  usePlansAndAddons,
  PLANS_QUERY_KEY,
} from "src/hooks/use-plans-and-addons";
import {
  CUSTOM_BILLING_QUERY_KEY,
  useCustomBillingSummary,
} from "src/sections/settings/BillingV2/useCustomBillingSummary";
import { enqueueSnackbar } from "notistack";
import axios, { endpoints } from "src/utils/axios";
import { BILLING_SETTINGS_QUERY_KEY } from "src/hooks/use-billing-settings";
import { formatExactMoney } from "src/sections/common/format/money";
import { paths } from "src/routes/paths";
import { canonicalEntries } from "src/utils/utils";

import HostedSandboxesPricingSection from "./HostedSandboxesPricingSection";
import {
  LEGACY_PLAN_MAP,
  PLAN_ALIAS_MAP,
  PLAN_RANK,
  UNIFIED_COMPARISON_GROUPS,
} from "./constants";
import {
  UNIFIED_PLANS,
  UNIFIED_PLAN_LIST,
  resolveCatalogPlans,
} from "./hostedSandboxPricing";
import { resolveSecurityPack } from "./securityPack";
import AddOnsSection, { AddOnDialog } from "./AddOnsSection";
import CustomContractAndCreditsCard from "src/sections/settings/BillingV2/CustomContractAndCreditsCard";
import { useRawBillingSettings } from "src/sections/settings/BillingV2/useRawBillingSettings";

const TABULAR = { fontVariantNumeric: "tabular-nums" };

const PAGE_TITLE = "Plans";
const SALES_HREF =
  "mailto:sales@futureagi.com?subject=Future%20AGI%20Enterprise%20Plan";

// ── Formatting helpers ─────────────────────────────────────────────────────

function formatCompact(n) {
  if (n == null) return "—";
  if (n >= 1_000_000_000) return `${+(n / 1_000_000_000).toPrecision(3)}B`;
  if (n >= 1_000_000) return `${+(n / 1_000_000).toPrecision(3)}M`;
  if (n >= 10_000) return `${+(n / 1_000).toPrecision(3)}K`;
  return n.toLocaleString();
}

function fPlanPrice(value) {
  return formatExactMoney(value, {
    grouping: true,
    minimumFractionDigits: 2,
    missing: value == null ? "" : "—",
  });
}

function fUsd(value) {
  return `$${Number(value).toLocaleString("en-US")}`;
}

// Formats an API date ("2027-01-01" or an ISO timestamp) as "Jan 1, 2027".
// Read in UTC so a date-only value never shifts a day in western timezones.
// Returns null for anything unparseable — the page never invents a date.
function formatApiDate(value) {
  if (!value || typeof value !== "string") return null;
  const date = new Date(
    /^\d{4}-\d{2}-\d{2}$/.test(value) ? `${value}T00:00:00Z` : value,
  );
  if (Number.isNaN(date.getTime())) return null;
  return date.toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
    timeZone: "UTC",
  });
}

// Price shown on a card / in the confirm dialog for the chosen interval.
// Annual copy is derived from the amount actually billed for the year.
function planPriceView(plan, annual) {
  if (plan.key === "developer") {
    return {
      amount: "Free",
      suffix: "",
      caption: "",
      summary: plan.cardSummary,
    };
  }
  if (plan.key === "enterprise") {
    return {
      amount: "Custom",
      suffix: "",
      caption: "",
      summary: plan.cardSummary,
    };
  }
  if (annual) {
    return {
      amount: fUsd(plan.annualMonthlyEquivUsd),
      suffix: "/mo",
      caption: `${fUsd(plan.annualTotalUsd)}/yr, billed annually`,
      summary: `Includes ${fUsd(plan.annualTotalUsd)} of usage a year. Unlimited members.`,
    };
  }
  return {
    amount: fUsd(plan.monthlyMinUsd),
    suffix: "/mo",
    caption: "Billed monthly",
    summary: plan.cardSummary,
  };
}

// ── Plan Card ──────────────────────────────────────────────────────────────

function PlanCard({
  plan,
  annual,
  isCurrent,
  currentRank,
  onSelectPlan,
  intervalDiffers,
}) {
  const rank = PLAN_RANK[plan.key] ?? 0;
  const isEnterprise = plan.key === "enterprise";
  const isRecommended = plan.key === "team";
  const isUpgrade = plan.key !== "developer" && rank > currentRank;
  const price = planPriceView(plan, annual);

  return (
    <Section
      variant="panel"
      data-testid={`unified-plan-card-${plan.key}`}
      sx={{
        p: 0,
        position: "relative",
        display: "flex",
        flexDirection: "column",
        height: "100%",
        borderRadius: "8px",
        borderColor: isCurrent ? "primary.main" : "divider",
        borderWidth: 1,
        transition: "border-color 150ms ease",
        "& > :last-child": {
          p: 2.5,
          flexGrow: 1,
          display: "flex",
          flexDirection: "column",
        },
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        spacing={1}
        mb={1.5}
        sx={{ minHeight: 24 }}
      >
        <Typography variant="subtitle1" fontWeight={600}>
          {plan.name}
        </Typography>
        {isRecommended && !isCurrent && (
          <Chip
            label="Most popular"
            size="small"
            variant="outlined"
            color="primary"
          />
        )}
      </Stack>

      <Stack direction="row" alignItems="baseline" spacing={0.5}>
        <Typography
          component="p"
          sx={{
            ...TABULAR,
            fontSize: 24,
            lineHeight: 1.15,
            fontWeight: 600,
            letterSpacing: -0.4,
          }}
        >
          {price.amount}
        </Typography>
        {price.suffix && (
          <Typography variant="body2" color="text.secondary">
            {price.suffix}
          </Typography>
        )}
      </Stack>
      <Typography
        variant="caption"
        color="text.secondary"
        sx={{ ...TABULAR, display: "block", minHeight: 18, mb: 1 }}
      >
        {price.caption}
      </Typography>

      <Typography
        variant="body2"
        color="text.primary"
        sx={{ minHeight: 40, mb: 2 }}
      >
        {price.summary}
      </Typography>

      <Divider sx={{ mb: 2 }} />

      <Box
        component="ul"
        sx={{
          m: 0,
          mb: 2.5,
          p: 0,
          flexGrow: 1,
          listStyle: "none",
          display: "flex",
          flexDirection: "column",
          gap: 1,
        }}
      >
        {plan.cardFeatures.map((item) => (
          <Box
            key={item}
            component="li"
            sx={{ display: "flex", alignItems: "flex-start", gap: 1 }}
          >
            <Iconify
              icon="solar:check-circle-linear"
              width={16}
              sx={{ color: "text.secondary", flexShrink: 0, mt: "2px" }}
            />
            <Typography variant="body2" color="text.secondary">
              {item}
            </Typography>
          </Box>
        ))}
      </Box>

      <Box sx={{ mt: "auto" }}>
        {isCurrent && intervalDiffers ? (
          <Button
            variant="outlined"
            size="small"
            fullWidth
            onClick={() => onSelectPlan(plan.key)}
          >
            {annual ? "Switch to annual billing" : "Switch to monthly billing"}
          </Button>
        ) : isCurrent ? (
          <Button variant="outlined" size="small" fullWidth disabled>
            Current plan
          </Button>
        ) : isEnterprise ? (
          <Button variant="outlined" size="small" fullWidth href={SALES_HREF}>
            Contact sales
          </Button>
        ) : (
          <Button
            variant={isRecommended && isUpgrade ? "contained" : "outlined"}
            size="small"
            fullWidth
            onClick={() => onSelectPlan(plan.key)}
          >
            {isUpgrade ? `Upgrade to ${plan.name}` : `Switch to ${plan.name}`}
          </Button>
        )}
      </Box>
    </Section>
  );
}

PlanCard.propTypes = {
  plan: PropTypes.object.isRequired,
  annual: PropTypes.bool,
  isCurrent: PropTypes.bool,
  currentRank: PropTypes.number,
  onSelectPlan: PropTypes.func.isRequired,
  intervalDiffers: PropTypes.bool,
};

// ── Compare plans matrix ───────────────────────────────────────────────────

// Rows whose value is the same on every plan don't help anyone choose.
const DIFFERING_GROUPS = UNIFIED_COMPARISON_GROUPS.map((group) => ({
  name: group.name,
  rows: group.rows.filter((row) => new Set(row.values).size > 1),
})).filter((group) => group.rows.length > 0);

function ComparePlansMatrix() {
  return (
    <TableContainer
      component={Paper}
      variant="outlined"
      sx={{
        overflowX: "auto",
        borderRadius: "10px",
        "& td, & th": { borderBottomStyle: "solid" },
      }}
    >
      <Table size="small" sx={{ minWidth: 640 }}>
        <TableHead>
          <TableRow>
            <TableCell sx={{ minWidth: 210 }}>Feature</TableCell>
            {UNIFIED_PLAN_LIST.map((p) => (
              <TableCell key={p.key} align="center" sx={{ minWidth: 120 }}>
                {p.name}
              </TableCell>
            ))}
          </TableRow>
        </TableHead>
        <TableBody>
          {DIFFERING_GROUPS.map((group) => (
            <React.Fragment key={group.name}>
              <TableRow>
                <TableCell
                  colSpan={5}
                  sx={{
                    bgcolor: "action.hover",
                    fontWeight: 600,
                    fontSize: "0.75rem",
                    py: 1,
                  }}
                >
                  {group.name}
                </TableCell>
              </TableRow>
              {group.rows.map((row) => (
                <TableRow key={row.label} data-testid="compare-plans-row">
                  <TableCell sx={{ fontSize: "0.813rem", fontWeight: 500 }}>
                    {row.label}
                    {row.label === "Trace history" && (
                      <Link
                        href={paths.dashboard.settings.billing}
                        underline="hover"
                        variant="caption"
                        display="block"
                        sx={{ fontWeight: 400, mt: 0.25 }}
                      >
                        Change retention in Billing →
                      </Link>
                    )}
                  </TableCell>
                  {row.values.map((val, idx) => (
                    <TableCell
                      key={`${row.label}-${idx}`}
                      align="center"
                      sx={TABULAR}
                    >
                      <Typography variant="body2" color="text.secondary">
                        {val}
                      </Typography>
                    </TableCell>
                  ))}
                </TableRow>
              ))}
            </React.Fragment>
          ))}
        </TableBody>
      </Table>
    </TableContainer>
  );
}

// ── Metered allowances (inside the "All usage rates" drawer) ───────────────

const DIVIDER_LEFT = { borderLeft: "1px solid", borderLeftColor: "divider" };

function MeteredAllowancesTable({ pricing }) {
  return (
    <Box data-testid="metered-allowances">
      <Typography variant="subtitle2" fontWeight={600} mb={0.5}>
        Metered allowances
      </Typography>
      <Typography
        variant="caption"
        color="text.secondary"
        display="block"
        mb={1.5}
      >
        Usage first draws down what your plan includes, then bills at these
        rates.
      </Typography>
      <TableContainer
        component={Paper}
        variant="outlined"
        sx={{
          overflowX: "auto",
          borderRadius: "10px",
          "& td, & th": { borderBottomStyle: "solid" },
        }}
      >
        <Table size="small" sx={{ minWidth: 520 }}>
          <TableHead>
            <TableRow>
              <TableCell sx={{ width: 220 }}>Meter</TableCell>
              <TableCell sx={DIVIDER_LEFT}>Usage range</TableCell>
              <TableCell sx={DIVIDER_LEFT}>Price per unit</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {canonicalEntries(pricing).map(([dimKey, dim]) => {
              const isSingleTier = dim.tiers.length === 1;
              return dim.tiers.map((tier, i) => (
                <TableRow key={`${dimKey}-${i}`}>
                  {i === 0 ? (
                    <TableCell
                      rowSpan={dim.tiers.length}
                      sx={{
                        fontWeight: 600,
                        verticalAlign: "top",
                        borderRight: "1px solid",
                        borderRightColor: "divider",
                      }}
                    >
                      {dim.display_name}
                    </TableCell>
                  ) : null}
                  <TableCell sx={DIVIDER_LEFT}>
                    {isSingleTier
                      ? "Flat rate"
                      : tier.price_per_unit === 0
                        ? `First ${formatCompact(tier.up_to || 0)} ${dim.display_unit} (free)`
                        : tier.up_to
                          ? `${formatCompact(dim.tiers[i - 1]?.up_to || 0)} – ${formatCompact(tier.up_to)} ${dim.display_unit}`
                          : `${formatCompact(dim.tiers[i - 1]?.up_to || 0)}+ ${dim.display_unit}`}
                  </TableCell>
                  <TableCell sx={{ ...DIVIDER_LEFT, ...TABULAR }}>
                    {tier.price_per_unit === 0 ? (
                      <Chip
                        label="Free"
                        size="small"
                        color="success"
                        variant="outlined"
                      />
                    ) : (
                      <Stack
                        direction="row"
                        alignItems="baseline"
                        spacing={0.5}
                      >
                        <Typography variant="body2" fontWeight={500}>
                          {fPlanPrice(tier.price_per_unit)}
                        </Typography>
                        <Typography variant="caption" color="text.secondary">
                          per {dim.display_unit}
                        </Typography>
                      </Stack>
                    )}
                  </TableCell>
                </TableRow>
              ));
            })}
          </TableBody>
        </Table>
      </TableContainer>
    </Box>
  );
}

MeteredAllowancesTable.propTypes = {
  pricing: PropTypes.object.isRequired,
};

function UsageRatesDrawer({ open, onClose, pricing }) {
  const hasPricing = pricing && Object.keys(pricing).length > 0;
  return (
    <Drawer
      anchor="right"
      open={open}
      onClose={onClose}
      PaperProps={{
        "data-testid": "usage-rates-drawer",
        "aria-labelledby": "usage-rates-title",
        sx: { width: { xs: "100%", sm: 640, md: 760 }, maxWidth: "100%" },
      }}
    >
      <Stack
        direction="row"
        alignItems="flex-start"
        justifyContent="space-between"
        spacing={2}
        sx={{
          px: 3,
          py: 2.25,
          borderBottom: "1px solid",
          borderColor: "divider",
          position: "sticky",
          top: 0,
          zIndex: 1,
          bgcolor: "background.paper",
        }}
      >
        <Box>
          <Typography
            id="usage-rates-title"
            component="h2"
            variant="subtitle1"
            fontWeight={600}
          >
            Usage rates
          </Typography>
          <Typography variant="body2" color="text.secondary">
            What usage costs once your plan&apos;s included usage is used up.
          </Typography>
        </Box>
        <IconButton aria-label="Close usage rates" onClick={onClose} edge="end">
          <Iconify icon="solar:close-linear" width={20} />
        </IconButton>
      </Stack>
      <Stack spacing={3} sx={{ p: 3 }}>
        <HostedSandboxesPricingSection />
        {hasPricing && <MeteredAllowancesTable pricing={pricing} />}
      </Stack>
    </Drawer>
  );
}

UsageRatesDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  pricing: PropTypes.object,
};

// ── Plan change confirmation ───────────────────────────────────────────────

function PlanChangeDialog({
  target,
  annual,
  plansByKey = UNIFIED_PLANS,
  currentPlanName,
  isUpgrade,
  hasSecurityPack,
  loading,
  onClose,
  onConfirm,
}) {
  const plan = target ? plansByKey[target] || UNIFIED_PLANS[target] : null;
  const price = plan ? planPriceView(plan, annual) : null;
  const verb = isUpgrade ? "Upgrade" : "Switch";
  const samePlan = Boolean(plan) && currentPlanName === plan.name;
  const intervalWord = annual ? "annual" : "monthly";
  const losesSecurityPack =
    hasSecurityPack && target !== "business" && target !== "enterprise";

  return (
    <CustomDialog
      open={Boolean(plan)}
      onClose={onClose}
      title={
        !plan
          ? ""
          : samePlan
            ? `Switch ${plan.name} to ${intervalWord} billing?`
            : `${verb} to ${plan.name}?`
      }
      actionButton={isUpgrade ? "Confirm upgrade" : "Confirm switch"}
      onClickAction={onConfirm}
      loading={loading}
      preTitleIcon="solar:card-linear"
    >
      {plan && (
        <DialogContent sx={{ px: 0 }} data-testid="plan-change-dialog">
          <Box
            sx={{
              p: 2,
              mb: 2,
              borderRadius: "10px",
              border: "1px solid",
              borderColor: "divider",
            }}
          >
            {currentPlanName && (
              <Typography variant="caption" color="text.secondary">
                {samePlan
                  ? `${plan.name} · ${annual ? "monthly → annual" : "annual → monthly"} billing`
                  : `${currentPlanName} → ${plan.name}`}
              </Typography>
            )}
            <Stack direction="row" alignItems="baseline" spacing={0.5}>
              <Typography sx={{ ...TABULAR, fontSize: 20, fontWeight: 600 }}>
                {price.amount}
              </Typography>
              <Typography variant="body2" color="text.secondary">
                {price.suffix}
              </Typography>
            </Stack>
            <Typography
              variant="caption"
              color="text.secondary"
              display="block"
              sx={TABULAR}
            >
              {price.caption}
            </Typography>
            <Typography variant="body2" mt={1}>
              {price.summary}
            </Typography>
          </Box>
          <Typography variant="body2" color="text.secondary">
            If a card is on file, your plan changes as soon as you confirm. If
            not, you&apos;ll add one in secure checkout first.
          </Typography>
          {losesSecurityPack && (
            <Typography variant="body2" color="text.secondary" mt={1}>
              The Security Pack add-on is only available on Business.
            </Typography>
          )}
        </DialogContent>
      )}
    </CustomDialog>
  );
}

PlanChangeDialog.propTypes = {
  target: PropTypes.string,
  annual: PropTypes.bool,
  plansByKey: PropTypes.object,
  currentPlanName: PropTypes.string,
  isUpgrade: PropTypes.bool,
  hasSecurityPack: PropTypes.bool,
  loading: PropTypes.bool,
  onClose: PropTypes.func.isRequired,
  onConfirm: PropTypes.func.isRequired,
};

// ── Header subtitle (API data only) ────────────────────────────────────────

function PlanSubtitle({
  data,
  hasSecurityPack,
  plansByKey = UNIFIED_PLANS,
  customContract,
}) {
  const rawPlan = data?.current_plan;
  if (!rawPlan) return null;

  const v2Key = PLAN_ALIAS_MAP[rawPlan];
  const legacyPlan = LEGACY_PLAN_MAP[rawPlan];
  let planName = null;
  if (v2Key) {
    planName = (plansByKey[v2Key] || UNIFIED_PLANS[v2Key]).name;
  } else if (legacyPlan) {
    planName = legacyPlan.name;
  } else if (customContract?.plan_display_name) {
    planName = customContract.plan_display_name;
  } else if (data?.plan_display_name) {
    planName = data.plan_display_name;
  } else {
    planName = String(rawPlan);
  }

  const endsOn =
    data?.pending_cancel === true ? formatApiDate(data?.cancel_at) : null;
  const contractEnds =
    endsOn || customContract?.expired === true || customContract?.status === "expired"
      ? null
      : formatApiDate(data?.customDetails?.contract_end_date);

  return (
    <Box component="span" data-testid="plan-subtitle">
      You&apos;re on{" "}
      <Box component="strong" sx={{ color: "text.primary", fontWeight: 600 }}>
        {planName}
      </Box>
      {hasSecurityPack && " with Security Pack"}
      {data?.billing_interval === "annual" && " · billed annually"}
      {endsOn && ` · ends ${endsOn}`}
      {contractEnds && ` · contract ends ${contractEnds}`}
    </Box>
  );
}

PlanSubtitle.propTypes = {
  data: PropTypes.object,
  hasSecurityPack: PropTypes.bool,
  plansByKey: PropTypes.object,
  customContract: PropTypes.object,
};

// ── Legacy plan notice (shown only for legacy PAYG / Boost / Scale orgs) ──

function LegacyPlanBanner({
  legacyPlan,
  pendingCancel,
  cancelAt,
  onMigrate,
  onCancelLegacy,
  onReinstateLegacy,
  onDowngradeDeveloper,
  reinstating,
}) {
  const endsOn = pendingCancel === true ? formatApiDate(cancelAt) : null;
  return (
    <Section
      variant="panel"
      data-testid="legacy-plan-banner"
      sx={{
        mb: 3,
        p: 2.5,
        borderRadius: "10px",
        border: "1px solid",
        borderColor: "divider",
      }}
    >
      <Stack
        direction={{ xs: "column", md: "row" }}
        alignItems={{ xs: "flex-start", md: "center" }}
        justifyContent="space-between"
        spacing={2}
      >
        <Box sx={{ minWidth: 0 }}>
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            flexWrap="wrap"
            useFlexGap
            mb={0.5}
          >
            <Typography variant="subtitle2" fontWeight={600}>
              {legacyPlan.name}
            </Typography>
            <Chip
              size="small"
              variant="outlined"
              color={pendingCancel ? "warning" : "default"}
              label={
                endsOn
                  ? `Cancels ${endsOn}`
                  : pendingCancel
                    ? "Cancellation scheduled"
                    : "Legacy plan"
              }
            />
          </Stack>
          <Typography variant="body2" color="text.secondary">
            {legacyPlan.description}
          </Typography>
        </Box>

        <Stack
          direction="row"
          spacing={1}
          flexWrap="wrap"
          useFlexGap
          sx={{ flexShrink: 0 }}
        >
          <Button
            size="small"
            variant="contained"
            onClick={() => onMigrate("team")}
          >
            Migrate to Team
          </Button>
          <Button
            size="small"
            variant="outlined"
            onClick={() => onMigrate("business")}
          >
            Migrate to Business
          </Button>
          {legacyPlan.hasAddonCancel ? (
            pendingCancel ? (
              <Button
                size="small"
                variant="text"
                disabled={reinstating}
                onClick={onReinstateLegacy}
              >
                Keep legacy plan
              </Button>
            ) : (
              <Button
                size="small"
                color="error"
                variant="text"
                onClick={onCancelLegacy}
              >
                Cancel legacy plan
              </Button>
            )
          ) : (
            <Button
              size="small"
              color="error"
              variant="text"
              onClick={onDowngradeDeveloper}
            >
              Downgrade to Developer
            </Button>
          )}
        </Stack>
      </Stack>
    </Section>
  );
}

LegacyPlanBanner.propTypes = {
  legacyPlan: PropTypes.shape({
    key: PropTypes.string.isRequired,
    name: PropTypes.string.isRequired,
    description: PropTypes.string.isRequired,
    hasAddonCancel: PropTypes.bool.isRequired,
  }).isRequired,
  pendingCancel: PropTypes.bool,
  cancelAt: PropTypes.string,
  onMigrate: PropTypes.func.isRequired,
  onCancelLegacy: PropTypes.func.isRequired,
  onReinstateLegacy: PropTypes.func.isRequired,
  onDowngradeDeveloper: PropTypes.func.isRequired,
  reinstating: PropTypes.bool,
};

// ── Main page ──────────────────────────────────────────────────────────────

export default function PricingPage() {
  const [annual, setAnnual] = useState(false);
  const [annualTouched, setAnnualTouched] = useState(false);
  const [addonRequest, setAddonRequest] = useState(null);
  const [planTarget, setPlanTarget] = useState(null);
  const [downgradeOpen, setDowngradeOpen] = useState(false);
  const [legacyCancelOpen, setLegacyCancelOpen] = useState(false);
  const [ratesOpen, setRatesOpen] = useState(false);
  const [confirmingUpgrade, setConfirmingUpgrade] = useState(false);
  const queryClient = useQueryClient();

  // Everything a plan or add-on change moves: Plans, Billing's plan card and
  // estimate, the billing settings (add-ons, hard cap) and Usage's plan line.
  const refreshBilling = useCallback(() => {
    queryClient.invalidateQueries({ queryKey: PLANS_QUERY_KEY });
    queryClient.invalidateQueries({ queryKey: BILLING_SETTINGS_QUERY_KEY });
    queryClient.invalidateQueries({ queryKey: CUSTOM_BILLING_QUERY_KEY });
    queryClient.invalidateQueries({ queryKey: ["v2-billing-overview"] });
    queryClient.invalidateQueries({ queryKey: ["v2-usage-overview"] });
  }, [queryClient]);

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const upgrade = params.get("upgrade");
    const sessionId = params.get("session_id");

    if (upgrade === "success" && sessionId) {
      let cancelled = false;
      let timerId = null;
      const MAX_CONFLICT_RETRIES = 6;
      const RETRY_DELAYS_MS = [1500, 2000, 2500, 3000, 3500, 4000];

      const finishConfirmed = () => {
        if (cancelled) return;
        setConfirmingUpgrade(false);
        enqueueSnackbar("Plan updated successfully!", { variant: "success" });
        refreshBilling();
        window.history.replaceState({}, "", window.location.pathname);
      };

      const checkWebhookActivated = async () => {
        try {
          const res = await axios.get(endpoints.settings.v2.plansAndAddons);
          const current = res?.data?.result?.current_plan || res?.data?.current_plan;
          if (current && current !== "developer") {
            return true;
          }
        } catch {
          // Ignore polling read error and fall back to PUT retry.
        }
        return false;
      };

      const confirmCheckout = async (attempt = 0) => {
        if (cancelled) return;
        try {
          const res = await axios.put(endpoints.settings.v2.upgradeToPayg, {
            session_id: sessionId,
          });
          if (cancelled) return;
          if (res?.status === 202) {
            setConfirmingUpgrade(true);
            if (attempt < MAX_CONFLICT_RETRIES) {
              const delay =
                RETRY_DELAYS_MS[Math.min(attempt, RETRY_DELAYS_MS.length - 1)];
              timerId = window.setTimeout(async () => {
                if (cancelled) return;
                if (await checkWebhookActivated()) {
                  finishConfirmed();
                  return;
                }
                confirmCheckout(attempt + 1);
              }, delay);
              return;
            }
          }
          finishConfirmed();
        } catch (err) {
          if (cancelled) return;
          const status = err?.statusCode ?? err?.response?.status ?? null;
          const code = err?.code ?? err?.response?.data?.code ?? null;
          const isLockConflict = status === 409 || code === "conflict";
          if (isLockConflict) {
            setConfirmingUpgrade(true);
            refreshBilling();
            if (await checkWebhookActivated()) {
              finishConfirmed();
              return;
            }
            if (attempt < MAX_CONFLICT_RETRIES) {
              const delay =
                RETRY_DELAYS_MS[Math.min(attempt, RETRY_DELAYS_MS.length - 1)];
              timerId = window.setTimeout(() => {
                if (!cancelled) confirmCheckout(attempt + 1);
              }, delay);
              return;
            }
            // Exhausted retries while webhook held lock; refresh state and inform user calmly.
            setConfirmingUpgrade(false);
            refreshBilling();
            enqueueSnackbar(
              "Payment received — your plan is activating. Refresh shortly if it has not updated yet.",
              { variant: "info" },
            );
            window.history.replaceState({}, "", window.location.pathname);
            return;
          }
          setConfirmingUpgrade(false);
          enqueueSnackbar(
            err?.result ||
              err?.response?.data?.result ||
              "Failed to confirm upgrade",
            { variant: "error" },
          );
        }
      };

      confirmCheckout(0);
      return () => {
        cancelled = true;
        if (timerId !== null) window.clearTimeout(timerId);
      };
    }
    if (upgrade === "cancelled") {
      enqueueSnackbar("Upgrade cancelled", { variant: "info" });
      window.history.replaceState({}, "", window.location.pathname);
    }
    return undefined;
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  // Read only for the Security Pack fallback (see resolveSecurityPack), so
  // Plans and Billing name the same add-on state.
  const { data: rawBillingSettings } = useRawBillingSettings();
  const { data, isLoading, isError, refetch, isRefetching } = usePlansAndAddons(
    true,
    { errorHandled: true },
  );
  const { data: customBilling } = useCustomBillingSummary(
    !data?.custom_contract && !data?.scoped_credits,
  );

  const upgradeMutation = useMutation({
    mutationFn: async ({ planKey, interval }) => {
      const res = await axios.post(endpoints.settings.v2.upgradeToPayg, {
        plan: planKey,
        billing_interval: interval,
      });
      const checkoutUrl = res.data?.result?.checkout_url;
      if (checkoutUrl) {
        window.location.href = checkoutUrl;
        return { redirected: true, planKey };
      }
      return { redirected: false, planKey };
    },
    onSuccess: ({ redirected, planKey }) => {
      if (redirected) return;
      setPlanTarget(null);
      refreshBilling();
      enqueueSnackbar(
        `Switched to ${UNIFIED_PLANS[planKey]?.name || planKey} plan`,
        { variant: "success" },
      );
    },
    onError: (err) => {
      setPlanTarget(null);
      enqueueSnackbar(
        err?.response?.data?.result || err?.message || "Plan update failed",
        { variant: "error" },
      );
    },
  });

  const addonMutation = useMutation({
    mutationFn: ({ addon, action }) =>
      axios.post(
        action === "add"
          ? endpoints.settings.v2.addAddon
          : endpoints.settings.v2.removeAddon,
        addon === "security_pack"
          ? { plan: "security_pack" }
          : { addon, quantity: 1 },
      ),
    onSuccess: (_, { addon, action }) => {
      const name =
        addon === "security_pack" ? "Security Pack" : "Dedicated Warm Pool";
      enqueueSnackbar(action === "add" ? `${name} added` : `${name} removed`, {
        variant: "success",
      });
      refreshBilling();
      setAddonRequest(null);
    },
    onError: (err, { addon }) => {
      const name =
        addon === "security_pack" ? "Security Pack" : "Dedicated Warm Pool";
      const reason = err?.response?.data?.result ?? err?.result;
      enqueueSnackbar(
        typeof reason === "string" ? reason : `Failed to update ${name}`,
        { variant: "error" },
      );
      setAddonRequest(null);
    },
  });

  const legacyCancelMutation = useMutation({
    mutationFn: () => axios.post(endpoints.settings.v2.removeAddon, {}),
    onSuccess: () => {
      enqueueSnackbar("Legacy plan scheduled for cancellation at period end", {
        variant: "success",
      });
      refreshBilling();
      setLegacyCancelOpen(false);
    },
    onError: (err) => {
      const reason = err?.response?.data?.result ?? err?.result;
      enqueueSnackbar(
        typeof reason === "string" ? reason : "Failed to cancel legacy plan",
        { variant: "error" },
      );
      setLegacyCancelOpen(false);
    },
  });

  const legacyReinstateMutation = useMutation({
    mutationFn: () => axios.put(endpoints.settings.v2.reinstateAddon, {}),
    onSuccess: () => {
      enqueueSnackbar("Legacy plan cancellation reversed", {
        variant: "success",
      });
      refreshBilling();
    },
    onError: (err) => {
      const reason = err?.response?.data?.result ?? err?.result;
      enqueueSnackbar(
        typeof reason === "string"
          ? reason
          : "Failed to reinstate legacy plan",
        { variant: "error" },
      );
    },
  });

  const downgradeMutation = useMutation({
    mutationFn: () => axios.post(endpoints.settings.v2.downgradeToFree, {}),
    onSuccess: () => {
      enqueueSnackbar("Switched to Developer plan", { variant: "success" });
      refreshBilling();
    },
    onError: (err) =>
      enqueueSnackbar(err?.response?.data?.result || "Downgrade failed", {
        variant: "error",
      }),
  });

  // Every paid plan change opens a confirmation first; nothing is sent until
  // the user confirms in the dialog.
  const handleSelectPlan = useCallback((planKey) => {
    if (planKey === "developer") {
      setDowngradeOpen(true);
    } else {
      setPlanTarget(planKey);
    }
  }, []);

  const { plansByKey, planList } = useMemo(
    () => resolveCatalogPlans(data?.pricing_v2),
    [data?.pricing_v2],
  );

  if (isLoading) {
    return (
      <Box>
        <PageHeader title={PAGE_TITLE} sx={{ mb: 3 }} />
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: {
              xs: "1fr",
              sm: "repeat(2, 1fr)",
              lg: "repeat(4, 1fr)",
            },
            gap: 2,
          }}
        >
          {[1, 2, 3, 4].map((i) => (
            <Skeleton
              key={i}
              variant="rounded"
              height={380}
              sx={{ borderRadius: "12px" }}
            />
          ))}
        </Box>
      </Box>
    );
  }

  if (isError && !data) {
    return (
      <Box>
        <PageHeader title={PAGE_TITLE} sx={{ mb: 3 }} />
        <LoadFailedState
          title="Plans couldn't be loaded"
          detail="Your current plan and available tiers are not shown until they load."
          onRetry={refetch}
          retrying={isRefetching}
        />
      </Box>
    );
  }

  const rawCustomContract =
    data?.custom_contract ?? customBilling?.custom_contract ?? null;
  const customContract =
    rawCustomContract &&
    rawCustomContract.expired !== true &&
    rawCustomContract.status !== "expired"
      ? rawCustomContract
      : null;
  const scopedCredits =
    data?.scoped_credits ?? customBilling?.scoped_credits ?? null;
  const rawCurrentPlan = data?.current_plan || null;
  const legacyPlan = rawCurrentPlan
    ? LEGACY_PLAN_MAP[rawCurrentPlan] || null
    : null;
  const normalizedPlan = rawCurrentPlan
    ? PLAN_ALIAS_MAP[rawCurrentPlan] || null
    : null;
  const isCustomOrStartupPlan = Boolean(
    customContract && !normalizedPlan,
  );
  const currentRank = normalizedPlan ? (PLAN_RANK[normalizedPlan] ?? -1) : -1;
  const currentPlanLabel =
    legacyPlan?.name ||
    (normalizedPlan
      ? (plansByKey[normalizedPlan] || UNIFIED_PLANS[normalizedPlan]).name
      : customContract?.plan_display_name || data?.plan_display_name || "");
  const hasSecurityPack = resolveSecurityPack({
    plan: data?.current_plan,
    plansData: data,
    billingSettings: rawBillingSettings,
  });
  const planChangeLocked =
    customContract?.allow_plan_change === true
      ? false
      : (data?.planChangeLocked ?? data?.plan_change_locked ?? false);
  const allowSelfServeAddons =
    customContract?.allow_self_serve_addons === true || !planChangeLocked;
  const planChangeLockedReason =
    data?.planChangeLockedReason ?? data?.plan_change_locked_reason ?? "";

  const warmPoolsRaw = Number(
    data?.warm_pools ??
      data?.burst_packs ??
      rawBillingSettings?.addons?.warm_pools ??
      rawBillingSettings?.addons?.concurrency_burst_packs,
  );
  const warmPools =
    Number.isInteger(warmPoolsRaw) && warmPoolsRaw > 0 ? warmPoolsRaw : 0;
  const storedAnnual = data?.billing_interval === "annual";
  // Until the user touches the toggle it shows the org's own interval.
  const showAnnual = annualTouched ? annual : storedAnnual;

  return (
    <Box sx={{ minWidth: 0 }}>
      <PageHeader
        title={PAGE_TITLE}
        description={
          <PlanSubtitle
            data={data}
            hasSecurityPack={hasSecurityPack}
            plansByKey={plansByKey}
            customContract={customContract}
          />
        }
        actions={
          planChangeLocked ? null : (
            <ToggleButtonGroup
              exclusive
              size="small"
              value={showAnnual ? "annual" : "monthly"}
              onChange={(_, value) => {
                if (value !== null) {
                  setAnnual(value === "annual");
                  setAnnualTouched(true);
                }
              }}
              aria-label="Billing interval"
              data-testid="billing-interval-toggle"
            >
              <ToggleButton value="monthly">Monthly</ToggleButton>
              <ToggleButton value="annual">
                Annual
                <Box
                  component="span"
                  sx={{
                    ml: 0.75,
                    color: "success.main",
                    fontSize: "0.75rem",
                    fontWeight: 600,
                  }}
                >
                  Save 10%
                </Box>
              </ToggleButton>
            </ToggleButtonGroup>
          )
        }
        sx={{ mb: 3 }}
      />

      <CustomContractAndCreditsCard
        customContract={customContract}
        scopedCredits={scopedCredits}
        compact
      />

      {confirmingUpgrade && (
        <Alert
          severity="info"
          data-testid="pricing-confirming-upgrade-banner"
          sx={{ mb: 2 }}
        >
          Payment received — activating your plan…
        </Alert>
      )}

      {legacyPlan && !planChangeLocked && (
        <LegacyPlanBanner
          legacyPlan={legacyPlan}
          pendingCancel={data?.pending_cancel}
          cancelAt={data?.cancel_at}
          onMigrate={handleSelectPlan}
          onCancelLegacy={() => setLegacyCancelOpen(true)}
          onReinstateLegacy={() => legacyReinstateMutation.mutate()}
          onDowngradeDeveloper={() => setDowngradeOpen(true)}
          reinstating={legacyReinstateMutation.isPending}
        />
      )}

      {planChangeLocked && (
        <Stack spacing={3}>
          {planChangeLockedReason && (
            <Alert severity="info">{planChangeLockedReason}</Alert>
          )}
          {allowSelfServeAddons && (
            <AddOnsSection
              plan={normalizedPlan}
              securityPackActive={hasSecurityPack}
              warmPools={warmPools}
              pricingV2={data?.pricing_v2}
              onRequest={setAddonRequest}
            />
          )}
        </Stack>
      )}

      {!planChangeLocked && (
        <Stack spacing={3}>
          <Box
            data-testid="unified-plan-ladder"
            sx={{
              display: "grid",
              gridTemplateColumns: {
                xs: "minmax(0, 1fr)",
                sm: "repeat(2, minmax(0, 1fr))",
                lg: "repeat(4, minmax(0, 1fr))",
              },
              gap: 2,
              alignItems: "stretch",
            }}
          >
            {planList.map((plan) => (
              <PlanCard
                key={plan.key}
                plan={plan}
                annual={showAnnual}
                isCurrent={
                  !isCustomOrStartupPlan &&
                  Boolean(normalizedPlan) &&
                  normalizedPlan === plan.key
                }
                intervalDiffers={
                  !isCustomOrStartupPlan &&
                  Boolean(normalizedPlan) &&
                  normalizedPlan === plan.key &&
                  plan.key !== "developer" &&
                  plan.key !== "enterprise" &&
                  showAnnual !== storedAnnual
                }
                currentRank={currentRank}
                onSelectPlan={handleSelectPlan}
              />
            ))}
          </Box>

          <AddOnsSection
            plan={normalizedPlan}
            securityPackActive={hasSecurityPack}
            warmPools={warmPools}
            pricingV2={data?.pricing_v2}
            onRequest={setAddonRequest}
          />

          <Accordion
            disableGutters
            elevation={0}
            data-testid="compare-plans-accordion"
            sx={{
              border: "1px solid",
              borderColor: "divider",
              borderRadius: "12px !important",
              bgcolor: "background.paper",
              "&:before": { display: "none" },
              overflow: "hidden",
            }}
          >
            <AccordionSummary
              expandIcon={
                <Iconify icon="solar:alt-arrow-down-linear" width={18} />
              }
              sx={{ px: { xs: 2, sm: 2.5 } }}
            >
              <Typography variant="subtitle2" fontWeight={600}>
                Compare plans
              </Typography>
            </AccordionSummary>
            <AccordionDetails sx={{ px: { xs: 2, sm: 2.5 }, pt: 0, pb: 2.5 }}>
              <ComparePlansMatrix />
            </AccordionDetails>
          </Accordion>

          <Stack
            direction={{ xs: "column", sm: "row" }}
            alignItems={{ xs: "flex-start", sm: "center" }}
            justifyContent="space-between"
            spacing={1}
          >
            <Typography variant="body2" color="text.secondary">
              Usage beyond what your plan includes is billed at list rates.
            </Typography>
            <Button
              size="small"
              variant="text"
              data-testid="all-usage-rates-link"
              endIcon={<Iconify icon="solar:arrow-right-linear" width={16} />}
              onClick={() => setRatesOpen(true)}
              sx={{ flexShrink: 0 }}
            >
              All usage rates
            </Button>
          </Stack>
        </Stack>
      )}

      <UsageRatesDrawer
        open={ratesOpen}
        onClose={() => setRatesOpen(false)}
        pricing={data?.pricing}
      />

      <PlanChangeDialog
        target={planTarget}
        annual={showAnnual}
        plansByKey={plansByKey}
        currentPlanName={currentPlanLabel}
        isUpgrade={planTarget !== "developer" && (PLAN_RANK[planTarget] ?? 0) > currentRank}
        hasSecurityPack={hasSecurityPack}
        // Stay busy while the browser navigates to checkout so a second
        // click can't open a second checkout session.
        loading={
          upgradeMutation.isPending || Boolean(upgradeMutation.data?.redirected)
        }
        onClose={() => setPlanTarget(null)}
        onConfirm={() =>
          upgradeMutation.mutate({
            planKey: planTarget,
            interval: showAnnual ? "annual" : "monthly",
          })
        }
      />

      <AddOnDialog
        request={addonRequest}
        plan={normalizedPlan}
        warmPools={warmPools}
        pricingV2={data?.pricing_v2}
        loading={addonMutation.isPending}
        onClose={() => setAddonRequest(null)}
        onConfirm={() => addonRequest && addonMutation.mutate(addonRequest)}
      />

      {legacyPlan && (
        <CustomDialog
          open={legacyCancelOpen}
          onClose={() => setLegacyCancelOpen(false)}
          title={`Cancel ${legacyPlan.name}?`}
          actionButton="Confirm cancellation"
          color="error"
          onClickAction={() => legacyCancelMutation.mutate()}
          loading={legacyCancelMutation.isPending}
          preTitleIcon="solar:danger-triangle-linear"
        >
          <DialogContent sx={{ px: 0 }} data-testid="legacy-cancel-dialog">
            <Typography variant="body2" color="text.secondary">
              Your {legacyPlan.name} add-on will stay active through the end of
              your current billing period and will not renew. You can migrate to
              Team or Business at any time.
            </Typography>
          </DialogContent>
        </CustomDialog>
      )}

      <ConfirmDowngrade
        open={downgradeOpen}
        onClose={() => setDowngradeOpen(false)}
        onConfirm={() => {
          downgradeMutation.mutate();
          setDowngradeOpen(false);
        }}
        isLoading={downgradeMutation.isPending}
      />
    </Box>
  );
}
