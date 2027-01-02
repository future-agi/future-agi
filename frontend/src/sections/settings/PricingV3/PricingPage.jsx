/**
 * Plans & Pricing V3 — 2 tiers + add-ons (Phase 7b)
 *
 * Customer-facing positioning:
 * - 2 tiers: Free / Pay-as-you-go
 * - 3 add-ons: Boost ($250), Scale ($750), Enterprise ($2K)
 * - Feature comparison matrix
 * - Usage-based pricing tiers
 * - Live cost calculator
 */

import LoadFailedState from "src/components/load-failed-state";
import PageHeader from "src/components/page-header";
import React, { useState, useCallback, useEffect, useRef } from "react";
import PropTypes from "prop-types";
import { ErrorBoundary } from "react-error-boundary";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  usePlansAndAddons,
  PLANS_QUERY_KEY,
} from "src/hooks/use-plans-and-addons";
import {
  Box,
  Typography,
  Stack,
  Paper,
  Alert,
  Button,
  Chip,
  Divider,
  IconButton,
  Switch,
  FormControlLabel,
  Skeleton,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  alpha,
  DialogContent,
  List,
  ListItem,
  ListItemIcon,
  ListItemText,
  Link,
} from "@mui/material";
import Section from "src/components/section";
import SideDrawer from "src/components/side-drawer";
import Iconify from "src/components/iconify";
import ConfirmDowngrade from "src/pages/dashboard/settings/ConfirmDowngrade";
import InvoiceDetailsHint from "./InvoiceDetailsHint";

import { enqueueSnackbar } from "notistack";
import axios, { endpoints } from "src/utils/axios";
import { fCurrency } from "src/utils/format-number";
import { formatUsdCents } from "src/sections/common/format/money";
import lazyWithRetry from "src/utils/lazyWithRetry";
import { canonicalEntries } from "src/utils/utils";
import CustomContractAndCreditsCard from "src/sections/settings/BillingV2/CustomContractAndCreditsCard";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { useCustomBillingSummary } from "src/sections/settings/BillingV2/useCustomBillingSummary";
import { getBillingV2Endpoint } from "src/sections/settings/BillingV2/retentionConstants";
import PendingCancelNotice from "src/sections/settings/BillingV2/PendingCancelNotice";
import BankPaymentNotice from "./BankPaymentNotice";
import {
  endBankPayment,
  forgetBankPayment,
  useBankPayment,
  waitForTheBank,
} from "./bankPayment";
import CardProblemNotice from "./CardProblemNotice";
import LatePaymentNotice from "./LatePaymentNotice";
import SalesPlanCard from "./SalesPlanCard";
import PlanDialog from "./PlanDialog";
import PlanSetupNotice from "./PlanSetupNotice";
import {
  announceChangedSpendLimit,
  announceNewSpendLimit,
  limitAfterAddon,
} from "./newSpendLimit";
import {
  LATE_AFTER_MS,
  forgetOpenCharge,
  forgetPurchase,
  hasOpenCharge,
  isBoughtPlan,
  isPlanUnread,
  isPurchaseOver,
  isPurchaseOvertaken,
  noteOpenCharge,
  readPurchase,
  savePurchase,
  usePurchaseClock,
} from "./planPurchase";
import {
  ENTERPRISE_SALES_URL,
  findCatalogPlan,
  isSalesOnlyPlan,
} from "./salesPlan";
import ExactChargeSummary from "./ExactChargeSummary";
import {
  OUTCOME_UNKNOWN,
  agreedCharge,
  isRefusal,
  refusalReason,
  useExactCharge,
} from "./exactCharge";
import {
  FEATURE_LABELS,
  ADDON_ICONS,
  ADDON_DESCRIPTIONS,
  PLATFORM_RATE_CARD_ROWS,
  getFeatureGroups,
  getV2FeatureGroups,
  V2_INCLUDED_ALL_PLANS_SUMMARY,
  PLAN_ALIAS_MAP,
  SKIP_FEATURE_PREFIXES,
  ADDON_UNAVAILABLE_REASON,
  addonUnavailableReason,
  isAddonPurchaseEnabled,
  isWarmPoolAddonKey,
} from "./constants";
import { isTeamPack, planNames } from "./packs";
import {
  LEGACY_ADDON_KEYS,
  billingDay,
  downgradeNotice,
  errorReason,
  otherChanges,
  shownPreview,
} from "./planChange";
import {
  annualPlanSavings,
  annualSavingsLabel,
  catalogPlansByKey,
  joinWithAnd,
  resolveOneTimeCreditTerms,
  resolvePlanIntervalQuote,
  securityPackFeatureLabels,
  securityPackKeeps,
} from "./pricingV2Catalog";
import SecurityPackContents from "./SecurityPackContents";
import SecurityPackEnds from "./SecurityPackEnds";
import SingleSignOnNotice from "./SingleSignOnNotice";
import {
  CREDIT_BILLED_DIMENSIONS,
  buildUsageRateTable,
} from "./usageRates";
import { COMPUTE_DIMENSIONS } from "./sandboxCompute";
import { billingUnit, isDollarUnit } from "../billingUnits";
import YearlyChangeDialog from "./YearlyChangeDialog";
import { isPaidByTheYear, yearlyChangeOffer } from "./yearlyChange";

// Shortens a number only when no digit is lost: the price step at 10,240 GB
// must not read 10.2K.
function shortened(n, size, suffix) {
  const short = +(n / size).toPrecision(3);
  return short === n / size ? `${short}${suffix}` : n.toLocaleString();
}

function formatCompact(n) {
  if (n == null) return "—";
  if (n >= 1_000_000_000) return shortened(n, 1_000_000_000, "B");
  if (n >= 1_000_000) return shortened(n, 1_000_000, "M");
  if (n >= 10_000) return shortened(n, 1_000, "K");
  return n.toLocaleString();
}

// What one price buys. The V2 plans send unit keys ("vcpu_hour"); usage that is
// itself metered in dollars (key "usd") is priced per dollar of it.
function priceUnit(displayUnit) {
  return isDollarUnit(displayUnit)
    ? "$1 of usage"
    : billingUnit(displayUnit, 1);
}

// Storage is metered on the data ingested each month, so its rate reads per GB/mo.
function rateUnit(dimKey, pricing) {
  const unit = priceUnit(pricing.display_unit) || dimKey;
  return dimKey === "storage" ? `${unit}/mo` : unit;
}

// Stored gateway logs cost what the chosen storage mode costs. The price list
// carries one mode's price only, so the catalog's price of every mode goes in.
function shownPricing(data) {
  const { gateway_logs_gb: logs, ...rest } = data?.pricing || {};
  const modes = data?.pricing_v2?.gateway_log_storage_modes;
  if (!logs || !Array.isArray(modes)) return data?.pricing;
  // Developer cannot turn on a paid storage mode.
  if (data.plan_v2 === "developer") return rest;
  if (logs.mode_rates?.length > 0) return data.pricing;
  return {
    ...rest,
    gateway_logs_gb: {
      ...logs,
      mode_rates: modes.map(({ key, usd_per_gb }) => ({
        mode: key,
        usd_per_gb,
      })),
    },
  };
}

// A contract's price steps start at their own number and end at none or the next.
function contractTierRange({ start, end }, unit) {
  const [from, to] = [start, end].map((step) => Number(step) || 0);
  const name = billingUnit(unit);
  const amount = `${(to || from).toLocaleString("en-US")}${name && ` ${name}`}`;
  if (to > 0) return `${from.toLocaleString("en-US")} – ${amount}`;
  return from > 0 ? `Above ${amount}` : "All usage";
}

// A feature that is sent both as a yes and as a number is named once, by its number.
const isNotNamedTwice = ([key, value], _index, rows) =>
  typeof value === "number" ||
  !rows.some(
    ([other, count]) =>
      typeof count === "number" &&
      FEATURE_LABELS[other] === FEATURE_LABELS[key],
  );

// The older price lists sell AI credits for a cent each: there a credit is not $1.
const hasCentCredits = (pricing) =>
  pricing?.ai_credits?.tiers?.some(
    ({ price_per_unit: price }) => price > 0 && price < 1,
  ) === true;

function storageBillingNote(storage) {
  const included = storage?.tiers?.find(
    (tier) => tier.price_per_unit === 0 && tier.up_to,
  );
  const paid = storage?.tiers?.find((tier) => tier.price_per_unit > 0);
  if (!included || !paid) return null;
  const unit = storage.display_unit || "GB";
  return `Storage is billed monthly on the data ingested. The first ${formatCompact(included.up_to)} ${unit} each month are included; above that, tiered rates start at ${fCurrency(paid.price_per_unit, true)} per ${unit}.`;
}

// ── Pricing V2 catalog helpers ─────────────────────────────────────────────

// One part of what is charged today, under the sum. Named to the cent, as on the
// invoice.
function ChargePart({ label, amount }) {
  return (
    <Stack direction="row" justifyContent="space-between" mt={0.5}>
      <Typography variant="caption" color="text.secondary">
        {label}
      </Typography>
      <Typography
        variant="caption"
        color="text.secondary"
        sx={{ fontVariantNumeric: "tabular-nums" }}
      >
        {amount}
      </Typography>
    </Stack>
  );
}

ChargePart.propTypes = { label: PropTypes.string, amount: PropTypes.string };

// For a window without an amount. A saved payment method is charged at once;
// only without one does Stripe's page open first.
const CHARGED_ON_CONFIRM =
  "The exact amount cannot be shown here right now. Your saved payment method is charged as soon as you confirm.";
const CHARGED_ON_CONFIRM_IF_SAVED =
  "The exact amount cannot be shown here right now. If you have a saved payment method, it is charged as soon as you confirm. If not, Stripe shows the amount before you pay.";

// The server names no exact amount for the pool: this is how it is charged.
const poolCharge = (monthlyUsd) =>
  `You are charged now for the rest of the current billing period: a part of ${fCurrency(monthlyUsd)}. After that you pay ${fCurrency(monthlyUsd)} every month (list price, before discounts, credit and tax). ${CHARGED_ON_CONFIRM}`;

const PLAN_UNKNOWN =
  "It is not known whether your plan was changed. Please check your plan here before you choose it again.";

// The answer "unchanged" to a purchase that this person did not make before.
const PLAN_IS_THERE =
  "Your company already has this plan. You were not charged.";
// The same answer when an earlier step of this person can have been charged.
const PLAN_IS_ON = "Your company has this plan now.";

const V2_PLAN_KEYS = ["developer", "team", "business", "enterprise"];
const V2_ADDON_KEYS = ["security_pack", "sandbox_burst"];
const ADDON_CHARGE_ID = "addon-exact-charge";

// The Dedicated Warm Pool is sold by the pack, and the page offers the first
// pack or none. `expected_current` lets the server refuse when somebody else has
// bought packs meanwhile, so that they are neither charged twice nor given back.
const addAddonRequest = (key) =>
  isWarmPoolAddonKey(key)
    ? { addon: key, quantity: 1, expected_current: 0 }
    : { plan: key };
const removeAddonRequest = (key) =>
  isWarmPoolAddonKey(key) ? { addon: key, target: 0 } : { plan: key };

// The bank wants the customer to confirm the payment, so nothing has changed
// yet. The page says so and offers the way there, or passes on the server's
// message when there is none. True when the reply was such a request.
function handlePaymentConfirmation(result, what) {
  if (result?.requires_action !== true) return false;
  const confirmUrl = result.checkout_url || result.hosted_invoice_url;
  noteOpenCharge();
  if (confirmUrl) {
    waitForTheBank(confirmUrl, what);
  } else {
    enqueueSnackbar(
      result.message || "Your bank needs you to confirm this payment.",
      { variant: "warning" },
    );
  }
  return true;
}

// What a person reads after a yes to the Security Pack. The amount is the one that
// they agreed to: the server charges exactly that, or nothing. When the plan had
// the pack already, an earlier yes can have been charged, so no amount is named.
function sayPackIsThere(action, name, agreed) {
  if (action === "unchanged" || action === "included") {
    enqueueSnackbar(`Your plan already has the ${name}.`, { variant: "info" });
    return;
  }
  const cents = action === "added" ? agreed?.agreed_amount_cents : undefined;
  const charged =
    cents === undefined
      ? ""
      : ` Charged today: ${formatUsdCents(Math.max(cents, 0) / 100)}.`;
  enqueueSnackbar(`${name} added.${charged}`, { variant: "success" });
}

const capitalize = (text) => text.charAt(0).toUpperCase() + text.slice(1);

// Bullets for the V2 add-on cards (the legacy ADDON_DESCRIPTIONS cover only
// Boost / Scale / Enterprise).
function v2AddonBullets(addon, pricingV2) {
  if (addon?.key === "security_pack") {
    return securityPackFeatureLabels(addon, pricingV2).map(capitalize);
  }
  if (addon?.key === "sandbox_burst") {
    const perPack =
      addon?.features?.warm_pool_microvms_per_pack ??
      pricingV2?.warm_pool_microvms_per_pack ??
      pricingV2?.burst_pack_sandboxes;
    return perPack ? [`Reserves ${perPack} always-warm microVMs per pack`] : [];
  }
  return [];
}

// Constants imported from ./constants.js

// ── Tier Card (Free / PAYG) ────────────────────────────────────────────────

function freeTierCopy(signupCreditEligible, pricingV2) {
  if (signupCreditEligible === false) {
    return "Get started with core observability, evaluations, and dashboards. Usage capped at free tier limits. One-time sign-up credits are for a new customer's first organization only.";
  }
  const terms = resolveOneTimeCreditTerms(pricingV2);
  return `Get started with $${terms.signupUsd} sign-up + $${terms.cardVerifiedUsd} card-verification credits across ${terms.productScopeLabel} in one credit wallet. ${terms.expiryLabel} Usage capped at free tier limits.`;
}

function TierCard({
  tier,
  pricingV2,
  isCurrent,
  isOlderPlan = false,
  onUpgrade,
  isWaiting = false,
  signupCreditEligible = true,
}) {
  const isFree = tier.key === "free" || tier.key === "developer";
  const teamQuote = resolvePlanIntervalQuote(catalogPlansByKey(pricingV2).team);

  return (
    <Section
      variant="panel"
      sx={{
        p: 3,
        flex: 1,
        position: "relative",
        borderColor: isCurrent ? "text.primary" : "divider",
      }}
    >
      {isCurrent && (
        <Chip
          label="Current"
          size="small"
          color="primary"
          sx={{ position: "absolute", top: 12, right: 12 }}
        />
      )}

      <Typography variant="h6" fontWeight={600} mb={0.5}>
        {tier.display_name}
      </Typography>

      <Typography variant="body2" color="text.secondary" mb={2}>
        {isFree
          ? freeTierCopy(signupCreditEligible, pricingV2)
          : "Everything in Free, with no usage caps. Pay only for what you use beyond the free allowance."}
      </Typography>

      {!isCurrent && isFree && (
        <Button
          variant="outlined"
          fullWidth
          disabled={isWaiting}
          onClick={() => onUpgrade(tier.key)}
        >
          Switch to Developer
        </Button>
      )}
      {!isCurrent && !isFree && (
        <Button
          variant="contained"
          fullWidth
          disabled={isWaiting}
          onClick={() => onUpgrade(tier.key)}
        >
          {teamQuote.monthlyMinUsd > 0 && !isOlderPlan
            ? "Upgrade to Team"
            : "Upgrade to PAYG"}
        </Button>
      )}
      {isCurrent && (
        <Button variant="outlined" fullWidth disabled>
          Current plan
        </Button>
      )}
    </Section>
  );
}

TierCard.propTypes = {
  tier: PropTypes.shape({
    key: PropTypes.string,
    display_name: PropTypes.string,
  }).isRequired,
  isCurrent: PropTypes.bool,
  isOlderPlan: PropTypes.bool,
  onUpgrade: PropTypes.func.isRequired,
  isWaiting: PropTypes.bool,
  pricingV2: PropTypes.object,
  signupCreditEligible: PropTypes.bool,
};

// ── V2 Plan Card (Developer / Team / Business / Enterprise) ────────────────

function V2PlanPrice({ amount, suffix, note }) {
  return (
    <Box mb={1.5}>
      <Stack direction="row" alignItems="baseline" spacing={0.5}>
        <Typography variant="h5" fontWeight={600}>
          {amount}
        </Typography>
        {suffix && (
          <Typography variant="caption" color="text.secondary">
            {suffix}
          </Typography>
        )}
      </Stack>
      {note && (
        <Typography variant="caption" color="text.secondary" display="block">
          {note}
        </Typography>
      )}
    </Box>
  );
}

V2PlanPrice.propTypes = {
  amount: PropTypes.string.isRequired,
  suffix: PropTypes.string,
  note: PropTypes.string,
};

// The self-serve Developer / Team / Business ladder, priced from the
// pricing_v2 catalog entry for the plan (falling back to the tier's own fee).
// A contract plan (Enterprise) renders SalesPlanCard instead.
function V2PlanCard({
  tier,
  plan,
  pricingV2,
  isCurrent,
  yearlyChange = null,
  onPayYearly,
  isAnnual,
  currentRank,
  onUpgrade,
  isWaiting = false,
  signupCreditEligible = true,
  keepsSpendLimit = false,
}) {
  const name = plan?.display_name || tier.display_name || tier.key;
  const isDeveloper = tier.key === "developer";
  const quote = resolvePlanIntervalQuote(
    plan,
    isAnnual ? "annual" : "monthly",
    {
      fallbackMonthlyUsd: tier.platform_fee_monthly,
    },
  );
  const rank = Number(plan?.rank);
  const isLower =
    Number.isFinite(rank) && Number.isFinite(currentRank) && rank < currentRank;

  let price;
  if (isDeveloper) {
    price = <V2PlanPrice amount={fCurrency(0)} suffix="/mo" />;
  } else if (quote.isAnnual) {
    price = (
      <V2PlanPrice
        amount={fCurrency(quote.effectiveMonthlyMinUsd)}
        suffix="/mo minimum"
        note={`Billed yearly: ${fCurrency(quote.annualTotalUsd)}/yr`}
      />
    );
  } else if (quote.effectiveMonthlyMinUsd > 0) {
    price = (
      <V2PlanPrice
        amount={fCurrency(quote.effectiveMonthlyMinUsd)}
        suffix="/mo minimum"
      />
    );
  } else {
    price = null;
  }

  let body;
  if (isDeveloper) {
    body = freeTierCopy(signupCreditEligible, pricingV2);
  } else {
    const values = v2PlanValues({ ...(tier || {}), ...(plan || {}) });
    const highlights = [];
    if (typeof values.workspaces === "number") {
      highlights.push(
        values.workspaces === -1
          ? "Unlimited workspaces"
          : `${values.workspaces.toLocaleString("en-US")} workspace${values.workspaces === 1 ? "" : "s"}`,
      );
    }
    if (typeof values.sandbox_concurrency === "number") {
      highlights.push(
        values.sandbox_concurrency === -1
          ? "Unlimited concurrent sandboxes"
          : `${values.sandbox_concurrency.toLocaleString("en-US")} concurrent sandboxes`,
      );
    }
    if (typeof values.retention_included_days === "number") {
      highlights.push(`${values.retention_included_days}-day retention`);
    }
    const highlightsSentence =
      highlights.length > 0 ? `${highlights.join(", ")}. ` : "";
    const minimumSummary = quote.isAnnual
      ? `The ${fCurrency(quote.effectiveMonthlyMinUsd)}/mo annual minimum (${fCurrency(quote.annualTotalUsd)}/yr) counts 100% toward eligible usage.`
      : quote.effectiveMonthlyMinUsd > 0
        ? `The ${fCurrency(quote.effectiveMonthlyMinUsd)}/mo minimum counts 100% toward eligible usage.`
        : "The minimum counts 100% toward eligible usage.";
    let capText = "";
    if (keepsSpendLimit) {
      // The server sets no default in the month of a move from Pay-as-you-go.
      capText =
        " Your monthly spend limit on the Billing page stays as it is; none is set for you.";
    } else if (quote.defaultHardCapUsd > 0) {
      capText = ` Default spend cap ${fCurrency(quote.defaultHardCapUsd)}/mo, editable.`;
    }
    body = `${highlightsSentence}${minimumSummary}${capText}`;
  }

  let action;
  if (isCurrent) {
    action = (
      <>
        {yearlyChange?.canChange ? (
          <Button
            variant="outlined"
            fullWidth
            onClick={() => onPayYearly({ planKey: tier.key, planName: name })}
          >
            Change to yearly payment
          </Button>
        ) : (
          <Button variant="outlined" fullWidth disabled>
            Current plan
          </Button>
        )}
        {yearlyChange && (
          <Typography
            variant="caption"
            color="text.secondary"
            component="p"
            mt={1}
          >
            {yearlyChange.note}
          </Typography>
        )}
      </>
    );
  } else if (isDeveloper || isLower) {
    action = (
      <Button
        variant="outlined"
        fullWidth
        disabled={isWaiting}
        onClick={() => onUpgrade(tier.key, { isLower })}
      >
        Switch to {name}
      </Button>
    );
  } else {
    action = (
      <Button
        variant="contained"
        fullWidth
        disabled={isWaiting}
        onClick={() => onUpgrade(tier.key)}
      >
        Upgrade to {name}
      </Button>
    );
  }

  return (
    <Section
      variant="panel"
      data-testid={`v2-plan-card-${tier.key}`}
      sx={{
        p: 3,
        flex: 1,
        position: "relative",
        display: "flex",
        flexDirection: "column",
        borderColor: isCurrent ? "text.primary" : "divider",
      }}
    >
      {isCurrent && (
        <Chip
          label="Current"
          size="small"
          color="primary"
          sx={{ position: "absolute", top: 12, right: 12 }}
        />
      )}
      <Typography variant="h6" fontWeight={600} mb={0.5}>
        {name}
      </Typography>
      {price}
      <Typography
        variant="body2"
        color="text.secondary"
        mb={2}
        sx={{ flexGrow: 1 }}
      >
        {body}
      </Typography>
      {action}
    </Section>
  );
}

V2PlanCard.propTypes = {
  tier: PropTypes.shape({
    key: PropTypes.string,
    display_name: PropTypes.string,
    platform_fee_monthly: PropTypes.number,
  }).isRequired,
  plan: PropTypes.object,
  pricingV2: PropTypes.object,
  isCurrent: PropTypes.bool,
  yearlyChange: PropTypes.shape({
    canChange: PropTypes.bool,
    note: PropTypes.string,
  }),
  onPayYearly: PropTypes.func,
  isAnnual: PropTypes.bool,
  currentRank: PropTypes.number,
  onUpgrade: PropTypes.func.isRequired,
  isWaiting: PropTypes.bool,
  signupCreditEligible: PropTypes.bool,
  keepsSpendLimit: PropTypes.bool,
};

// ── Add-on Card (Boost / Scale / Enterprise) ───────────────────────────────

// Loaded only when our team has set up a pack.
const PackCards = lazyWithRetry(() => import("./PackCards"));

const PACKS_NOT_LOADED = (
  <Alert severity="warning" sx={{ mb: 4 }}>
    More packs could not be loaded. Load the page again to see them.
  </Alert>
);

const ADDON_ADMIN_ONLY =
  "Only an organization Owner or Admin can add or remove an add-on.";
const ADDON_PLAN_IS_ENDING =
  "Your plan is set to end. Keep your plan first to add this.";

const ADDON_ELIGIBLE_PLANS = [
  "payg",
  "boost",
  "scale",
  "enterprise",
  "team",
  "business",
];

function AddonCard({
  addon,
  plans,
  pricingV2,
  isCurrent,
  isIncluded,
  currentPlan,
  planKey,
  pendingCancel,
  endsWithPlan = false,
  isPlanEnding = false,
  canEdit = true,
  cancelAt,
  isWaiting = false,
  onAdd,
  onRemove,
  onReinstate,
}) {
  const cancelDay = billingDay(cancelAt);
  const iconName = ADDON_ICONS[addon.key] || "solar:star-bold";
  // Add-ons have one monthly price (ee bills them monthly whatever the plan's
  // interval), so the card always shows that price.
  const monthlyFee = addon.platform_fee_monthly;
  const bullets =
    ADDON_DESCRIPTIONS[addon.key] || v2AddonBullets(addon, pricingV2);
  // The plans that ee sells this add-on on; the older add-ons name none.
  const eligiblePlans = addon.features?.eligible_plans?.length
    ? addon.features.eligible_plans
    : null;
  const resolvedPlan =
    PLAN_ALIAS_MAP[planKey || currentPlan] || planKey || currentPlan;
  const canPurchase = eligiblePlans
    ? eligiblePlans.includes(resolvedPlan)
    : ADDON_ELIGIBLE_PLANS.includes(currentPlan);
  const purchaseEnabled = isAddonPurchaseEnabled(addon);
  let blockedReason = null;
  if (!purchaseEnabled) {
    blockedReason = canPurchase
      ? addonUnavailableReason(addon.key)
      : ADDON_UNAVAILABLE_REASON;
  } else if (currentPlan === "custom") {
    blockedReason = "Custom plans manage add-ons separately — contact support.";
  } else if (!canPurchase) {
    blockedReason = eligiblePlans
      ? `Available on ${planNames(eligiblePlans, plans)}.`
      : "Upgrade your plan to enable add-ons.";
  } else if (!canEdit) {
    blockedReason = ADDON_ADMIN_ONLY;
  } else if (isPlanEnding) {
    blockedReason = ADDON_PLAN_IS_ENDING;
  }

  return (
    <Section
      variant="panel"
      data-testid={`addon-card-${addon.key}`}
      sx={{
        p: 2.5,
        flex: 1,
        minHeight: 280,
        position: "relative",
        display: "flex",
        flexDirection: "column",
        borderColor: isCurrent ? "text.primary" : "divider",
      }}
    >
      {isCurrent && (
        <Chip
          label={
            endsWithPlan
              ? "Ends with your plan"
              : pendingCancel
                ? "Cancelling"
                : "Active"
          }
          size="small"
          color={pendingCancel ? "warning" : "primary"}
          sx={{
            position: "absolute",
            top: 12,
            right: 12,
          }}
        />
      )}

      <Stack direction="row" alignItems="center" spacing={1.5} mb={1.5}>
        <Box
          sx={{
            width: 40,
            height: 40,
            borderRadius: 1,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            bgcolor: "action.hover",
          }}
        >
          <Iconify icon={iconName} width={18} sx={{ color: "primary.main" }} />
        </Box>
        <Box>
          <Typography variant="subtitle1" fontWeight={600}>
            {addon.display_name}
          </Typography>
          <Stack direction="row" alignItems="baseline" spacing={0.5}>
            <Typography variant="h5" fontWeight={600}>
              {fCurrency(monthlyFee)}
            </Typography>
            <Typography variant="caption" color="text.secondary">
              {addon.key === "sandbox_burst" ? "/mo per pack" : "/mo"}
            </Typography>
          </Stack>
        </Box>
      </Stack>

      {bullets.length > 0 && (
        <Box
          component="ul"
          sx={{
            m: 0,
            mb: 1.5,
            pl: 2.5,
            flexGrow: 1,
            listStyle: "disc",
            textAlign: "left",
            "& li::marker": { fontSize: "1.2em" },
          }}
        >
          {bullets.map((item) => (
            <Typography
              key={item}
              component="li"
              variant="body2"
              color="text.secondary"
              sx={{ py: 0.3, lineHeight: 1.8 }}
            >
              {item}
            </Typography>
          ))}
        </Box>
      )}

      <Box sx={{ mt: "auto" }}>
        {isCurrent ? (
          pendingCancel && !endsWithPlan ? (
            <Stack spacing={1}>
              <Typography variant="caption" color="warning.main">
                {cancelDay
                  ? `Inactive on ${cancelDay}`
                  : "Scheduled to cancel at period end"}
              </Typography>
              <Button
                variant="outlined"
                color="primary"
                size="small"
                fullWidth
                disabled={!canEdit || isWaiting}
                onClick={() => onReinstate(addon.key)}
              >
                Reinstate add-on
              </Button>
            </Stack>
          ) : (
            <Button
              variant="outlined"
              color="error"
              size="small"
              fullWidth
              disabled={!canEdit || isWaiting}
              onClick={() => onRemove(addon.key)}
            >
              Remove add-on
            </Button>
          )
        ) : isIncluded && purchaseEnabled ? (
          <Button variant="outlined" size="small" fullWidth disabled>
            Included in your plan
          </Button>
        ) : blockedReason ? (
          <Stack spacing={1}>
            <Button
              variant="contained"
              color="primary"
              size="small"
              fullWidth
              disabled
            >
              {purchaseEnabled
                ? `Add ${addon.display_name}`
                : "Temporarily unavailable"}
            </Button>
            <Typography
              variant="caption"
              color="text.secondary"
              data-testid={`addon-unavailable-${addon.key}`}
            >
              {blockedReason}
            </Typography>
          </Stack>
        ) : (
          <Button
            variant="contained"
            color="primary"
            size="small"
            fullWidth
            disabled={isWaiting}
            onClick={() => onAdd(addon.key)}
          >
            Add {addon.display_name}
          </Button>
        )}
        {isCurrent && !canEdit && (
          <Typography variant="caption" color="text.secondary">
            {ADDON_ADMIN_ONLY}
          </Typography>
        )}
      </Box>
    </Section>
  );
}

AddonCard.propTypes = {
  addon: PropTypes.shape({
    key: PropTypes.string,
    display_name: PropTypes.string,
    platform_fee_monthly: PropTypes.number,
    features: PropTypes.object,
  }).isRequired,
  plans: PropTypes.array,
  pricingV2: PropTypes.object,
  isCurrent: PropTypes.bool,
  isIncluded: PropTypes.bool,
  currentPlan: PropTypes.string,
  planKey: PropTypes.string,
  pendingCancel: PropTypes.bool,
  endsWithPlan: PropTypes.bool,
  isPlanEnding: PropTypes.bool,
  canEdit: PropTypes.bool,
  cancelAt: PropTypes.string,
  isWaiting: PropTypes.bool,
  onAdd: PropTypes.func.isRequired,
  onRemove: PropTypes.func.isRequired,
  onReinstate: PropTypes.func.isRequired,
};

// ── Boolean Feature List (shared by add/remove dialogs) ───────────────────

// FEATURE_LABELS imported from ./constants

function BooleanFeatureList({ features, isRemove }) {
  // Show boolean features that are true + numeric features that are > 0
  const seenLabels = new Set();
  const displayFeatures = canonicalEntries(features)
    .filter(([key, v]) => {
      if (SKIP_FEATURE_PREFIXES.some((p) => key.startsWith(p))) return false;
      if (typeof v === "boolean") return v === true && FEATURE_LABELS[key];
      if (typeof v === "number") return v > 0 && FEATURE_LABELS[key];
      return false;
    })
    .map(([key, v]) => ({
      key,
      label: FEATURE_LABELS[key] || key,
      value:
        typeof v === "number"
          ? v === -1
            ? "Unlimited"
            : formatCompact(v)
          : null,
    }))
    .filter(({ label }) => {
      if (seenLabels.has(label)) return false;
      seenLabels.add(label);
      return true;
    });

  if (!displayFeatures.length) return null;

  const midpoint = Math.ceil(displayFeatures.length / 2);
  const leftCol = displayFeatures.slice(0, midpoint);
  const rightCol = displayFeatures.slice(midpoint);

  const renderCol = (items) => (
    <List dense disablePadding sx={{ flex: 1 }}>
      {items.map(({ key, label, value }) => (
        <ListItem key={key} disableGutters sx={{ py: 0.25 }}>
          <ListItemIcon sx={{ minWidth: 28 }}>
            <Iconify
              icon={isRemove ? "solar:close-linear" : "solar:check-linear"}
              width={14}
              sx={{ color: isRemove ? "error.main" : "success.main" }}
            />
          </ListItemIcon>
          <ListItemText
            primary={value ? `${label} (${value})` : label}
            primaryTypographyProps={{ variant: "body2" }}
          />
        </ListItem>
      ))}
    </List>
  );

  return (
    <>
      <Typography variant="body2" color="text.secondary" mb={1.5}>
        {isRemove
          ? "You\u2019ll lose access to these features at the end of your billing period:"
          : "You\u2019ll get access to these features:"}
      </Typography>
      <Stack direction="row" spacing={1}>
        {renderCol(leftCol)}
        {rightCol.length > 0 && renderCol(rightCol)}
      </Stack>
    </>
  );
}

BooleanFeatureList.propTypes = {
  features: PropTypes.object,
  isRemove: PropTypes.bool,
};

// ── Feature Matrix ─────────────────────────────────────────────────────────

// FEATURE_GROUPS built from constants.js via getFeatureGroups(formatCompact)
const FEATURE_GROUPS = getFeatureGroups(formatCompact);
const V2_FEATURE_GROUPS = getV2FeatureGroups();

function formatNumericEntitlement(val) {
  if (val == null) return "—";
  if (val === -1) return "Unlimited";
  if (val === 0) return "—";
  return formatCompact(val);
}

const V2_MATRIX_PLAN_ORDER = ["developer", "team", "business", "enterprise"];
const V2_EXCLUSIVE_PLAN_KEYS = ["developer", "team", "business"];
const LEGACY_MATRIX_PLAN_ORDER = [
  "free",
  "payg",
  "boost",
  "scale",
  "enterprise",
];
const LEGACY_MATRIX_PLAN_LABELS = {
  free: "Free",
  payg: "PAYG",
  boost: "+Boost",
  scale: "+Scale",
  enterprise: "+Enterprise",
};
const V2_MATRIX_PLAN_LABELS = {
  developer: "Developer",
  team: "Team",
  business: "Business",
  enterprise: "Enterprise",
};

function hasV2MatrixPlans(plansData) {
  return V2_EXCLUSIVE_PLAN_KEYS.some((key) => Boolean(plansData?.[key]));
}

// One V2 plan's comparison values: the plans reply's `features` over the
// pricing_v2 catalog entry's top-level limits.
function v2PlanValues(plan) {
  const features =
    plan?.features &&
    typeof plan.features === "object" &&
    !Array.isArray(plan.features)
      ? plan.features
      : {};
  const retention =
    plan?.retention && typeof plan.retention === "object" ? plan.retention : {};
  return {
    ...(plan || {}),
    ...features,
    retention_included_days:
      features.retention_included_days ??
      retention.included_days ??
      plan?.retention_included_days,
    retention_contract: retention.contract === true,
  };
}

// Plans that get the Security Pack as an add-on, and plans that include it.
function securityPackPlans(pricingV2) {
  const addon = Array.isArray(pricingV2?.addons)
    ? pricingV2.addons.find((a) => a?.key === "security_pack")
    : null;
  return {
    eligible: Array.isArray(addon?.eligible_plans)
      ? addon.eligible_plans
      : ["business"],
    included: Array.isArray(addon?.included_plans)
      ? addon.included_plans
      : ["enterprise"],
  };
}

// eslint-disable-next-line react-refresh/only-export-components
export function resolveMatrixPlans(plansData, { isAnnual = false } = {}) {
  const hasV2 = hasV2MatrixPlans(plansData);
  if (hasV2) {
    const keys = V2_MATRIX_PLAN_ORDER.filter((key) =>
      Boolean(plansData?.[key]),
    );
    return keys.map((key) => {
      const cfg = plansData[key] || {};
      const name = cfg.display_name || V2_MATRIX_PLAN_LABELS[key] || key;
      // Use the same single interval quote as the plan cards above.
      const quote = resolvePlanIntervalQuote(
        cfg,
        isAnnual ? "annual" : "monthly",
        {
          fallbackMonthlyUsd: cfg.platform_fee_monthly,
        },
      );
      let priceHint = "";
      if (key === "developer") {
        priceHint = " ($0/mo)";
      } else if (quote.isAnnual && quote.effectiveMonthlyMinUsd > 0) {
        priceHint = ` (${fCurrency(quote.effectiveMonthlyMinUsd)}/mo · ${fCurrency(quote.annualTotalUsd)}/yr)`;
      } else if (quote.effectiveMonthlyMinUsd > 0) {
        priceHint = ` (${fCurrency(quote.effectiveMonthlyMinUsd)}/mo)`;
      }
      return { key, label: `${name}${priceHint}` };
    });
  }
  return LEGACY_MATRIX_PLAN_ORDER.map((key) => ({
    key,
    label: LEGACY_MATRIX_PLAN_LABELS[key] || key,
  }));
}

const STATIC_RATE_ROW_DIMENSION_COVERAGE = {
  ...COMPUTE_DIMENSIONS,
  ai_gateway_direct: ["model_passthrough_usd"],
  evals: ["eval_code_checks", "eval_judge_runs"],
};

// eslint-disable-next-line react-refresh/only-export-components
export function formatCatalogUnitPrice(price) {
  const num = Number(price);
  if (!Number.isFinite(num)) return "$0.00";
  if (num === 0) return "$0.00";
  const abs = Math.abs(num);
  // Below $1, keep four significant digits so sub-cent and per-token rates
  // are exact: $0.075 stays $0.075 (not $0.08) and $0.00000025 stays
  // $0.00000025 (not $0.00).
  const places = Math.min(20, Math.ceil(-Math.log10(abs)) + 3);
  const fixed =
    abs >= 1 ? num.toFixed(2) : num.toFixed(places).replace(/0+$/, "");
  const parts = fixed.split(".");
  if (parts.length === 1) {
    return `$${parts[0]}.00`;
  }
  const decimals = parts[1].length < 2 ? parts[1].padEnd(2, "0") : parts[1];
  return `$${parts[0]}.${decimals}`;
}

// What a dollar of direct model use costs, from the price list.
const gatewayFactor = (pricing) =>
  Number(pricing?.model_passthrough_usd?.tiers?.[0]?.price_per_unit) || 1;

const gatewayMarkup = (pricing) =>
  `${((gatewayFactor(pricing) - 1) * 100).toLocaleString("en-US", {
    minimumFractionDigits: 1,
    maximumFractionDigits: 2,
  })}% markup`;

// eslint-disable-next-line react-refresh/only-export-components
export function buildPlatformSummaryRateRows(
  pricing,
  { isOlderPlan = false } = {},
) {
  if (isOlderPlan) return [];
  if (!pricing || typeof pricing !== "object") {
    return PLATFORM_RATE_CARD_ROWS;
  }
  const firstPaid = (key) => {
    const tiers = Array.isArray(pricing?.[key]?.tiers)
      ? pricing[key].tiers
      : [];
    const paid = tiers.find((t) => Number(t?.price_per_unit || 0) > 0);
    if (!paid) return null;
    const price = Number(paid.price_per_unit);
    if (
      key.startsWith("sandbox_") &&
      price < 0.01 &&
      Number(price.toFixed(4)) === price
    ) {
      return `$${price.toFixed(4)}`;
    }
    return formatCatalogUnitPrice(price);
  };
  const computeRate = ([cpu, ram]) => {
    const vcpuRate = firstPaid(cpu);
    const ramRate = firstPaid(ram);
    return [
      vcpuRate && `${vcpuRate}/vCPU-hr`,
      ramRate && `${ramRate}/GiB-hr`,
    ]
      .filter(Boolean)
      .join(" + ");
  };
  const computeCombo = computeRate(COMPUTE_DIMENSIONS.sandbox_standard);
  const callScoringRate = firstPaid("real_call_scoring_minutes");

  return PLATFORM_RATE_CARD_ROWS.map((row) => {
    if (COMPUTE_DIMENSIONS[row.key]) {
      const rate = computeRate(COMPUTE_DIMENSIONS[row.key]);
      return rate ? { ...row, rate } : row;
    }
    if (row.key === "rl_environments" && computeCombo) {
      return {
        ...row,
        rule: `Active sandbox time (${computeCombo}) + model credits + Evals${
          callScoringRate ? ` · real-call scoring ${callScoringRate}/min` : ""
        }`,
      };
    }
    if (row.key === "ai_gateway_direct") {
      const factor = gatewayFactor(pricing).toLocaleString("en-US", {
        minimumFractionDigits: 1,
        maximumFractionDigits: 4,
      });
      return { ...row, rate: `${gatewayMarkup(pricing)} (${factor}×)` };
    }
    return row;
  });
}

const isSeatMeter = ({ key, name }) =>
  key.toLowerCase().includes("seat") || name.toLowerCase().includes("seat fee");

/**
 * The meters of the "All usage rates" drawer, each with a row for every tier:
 * those of buildUsageRateTable, then the summary rows that no meter covers.
 */
// eslint-disable-next-line react-refresh/only-export-components
export function buildCatalogUsageRateRows(
  pricing,
  { isOlderPlan = false, plan } = {},
) {
  const meters = buildUsageRateTable(pricing, { plan }).meters.filter(
    (meter) => !isSeatMeter(meter) && meter.rows.some((row) => !row.isFree),
  );
  const meterKeys = new Set(meters.map(({ key }) => key.toLowerCase()));
  const meterNames = new Set(meters.map(({ name }) => name.toLowerCase()));
  const summaryRows = isOlderPlan
    ? []
    : buildPlatformSummaryRateRows(pricing, { isOlderPlan });
  const supplement = summaryRows
    .filter(
      (row) =>
        !meterNames.has(row.surface.toLowerCase()) &&
        !(STATIC_RATE_ROW_DIMENSION_COVERAGE[row.key] || []).some((key) =>
          meterKeys.has(key),
        ),
    )
    .map((row) => ({
      key: row.key,
      name: row.surface,
      rows: [{ range: `${row.allowance} · ${row.rule}`, price: row.rate }],
    }));
  return [...meters, ...supplement];
}

/** Every tier of each meter: its range beside its price. */
function UsageRateTable({ meters, ...other }) {
  return (
    <TableContainer
      component={Paper}
      variant="outlined"
      sx={{
        borderRadius: 2,
        "& td, & th": { borderBottomStyle: "solid" },
      }}
      {...other}
    >
      <Table size="small">
        <TableHead>
          <TableRow sx={{ "& th": { py: 2 } }}>
            <TableCell
              sx={{ fontWeight: 600, width: 200, fontSize: "1rem" }}
            >
              Dimension
            </TableCell>
            <TableCell
              sx={{
                fontWeight: 600,
                fontSize: "1rem",
                borderLeft: "1px solid",
                borderLeftColor: "divider",
              }}
            >
              Tier Range
            </TableCell>
            <TableCell
              sx={{
                fontWeight: 600,
                fontSize: "1rem",
                borderLeft: "1px solid",
                borderLeftColor: "divider",
              }}
            >
              Price per Unit
            </TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {meters.map((meter) =>
            meter.rows.map((row, i) => (
              <TableRow key={`${meter.key}-${row.range}`}>
                {i === 0 ? (
                  <TableCell
                    rowSpan={meter.rows.length}
                    sx={{
                      fontWeight: 600,
                      verticalAlign: "top",
                      borderRight: "1px solid",
                      borderRightColor: "divider",
                    }}
                  >
                    {meter.name}
                  </TableCell>
                ) : null}
                <TableCell
                  sx={{
                    borderLeft: "1px solid",
                    borderLeftColor: "divider",
                  }}
                >
                  {row.range}
                </TableCell>
                <TableCell
                  sx={{
                    borderLeft: "1px solid",
                    borderLeftColor: "divider",
                  }}
                >
                  {row.isFree ? (
                    <Chip
                      label="Free"
                      size="small"
                      color="success"
                      variant="outlined"
                    />
                  ) : (
                    <Typography
                      variant="body2"
                      fontWeight={500}
                      sx={{ fontVariantNumeric: "tabular-nums" }}
                    >
                      {row.price}
                    </Typography>
                  )}
                </TableCell>
              </TableRow>
            )),
          )}
        </TableBody>
      </Table>
    </TableContainer>
  );
}

UsageRateTable.propTypes = {
  meters: PropTypes.arrayOf(
    PropTypes.shape({
      key: PropTypes.string.isRequired,
      name: PropTypes.string.isRequired,
      rows: PropTypes.arrayOf(PropTypes.object).isRequired,
    }),
  ).isRequired,
};

function FeatureMatrix({ plansData, pricingV2, isAnnual = false }) {
  const planColumns = resolveMatrixPlans(plansData, { isAnnual });
  const plans = planColumns.map((col) => col.key);
  const planLabels = Object.fromEntries(
    planColumns.map((col) => [col.key, col.label]),
  );
  const isV2 = hasV2MatrixPlans(plansData);
  const featureGroups = isV2 ? V2_FEATURE_GROUPS : FEATURE_GROUPS;
  const securityPack = securityPackPlans(pricingV2);

  return (
    <TableContainer
      component={Paper}
      variant="outlined"
      sx={{ borderRadius: 2, "& td, & th": { borderBottomStyle: "solid" } }}
    >
      <Table size="small">
        <TableHead>
          <TableRow sx={{ bgcolor: "background.neutral" }}>
            <TableCell
              sx={{ fontWeight: 600, minWidth: 200, py: 2, fontSize: "1rem" }}
            >
              Feature
            </TableCell>
            {plans.map((p) => (
              <TableCell
                key={p}
                align="center"
                sx={{ fontWeight: 600, minWidth: 100, py: 2, fontSize: "1rem" }}
              >
                {planLabels[p]}
              </TableCell>
            ))}
          </TableRow>
        </TableHead>
        <TableBody>
          {featureGroups.map((group) => {
            const visibleFeatures = group.features.filter((feat) => {
              if (!feat.optional) return true;
              if (feat.type === "v2") {
                return plans.some(
                  (p) =>
                    typeof v2PlanValues(plansData?.[p])[feat.key] === "number",
                );
              }
              return plans.some(
                (p) => plansData?.[p]?.features?.[feat.key] != null,
              );
            });
            if (visibleFeatures.length === 0) return null;
            return (
            <React.Fragment key={group.name}>
              <TableRow>
                <TableCell
                  colSpan={plans.length + 1}
                  sx={{
                    bgcolor: "action.hover",
                    fontWeight: 600,
                    fontSize: "0.75rem",
                    textTransform: "none",
                    letterSpacing: 0.5,
                    py: 1,
                  }}
                >
                  {group.name}
                </TableCell>
              </TableRow>
              {visibleFeatures.map((feat) => (
                <TableRow key={feat.key || feat.label} hover>
                  <TableCell sx={{ fontSize: "0.813rem" }}>
                    {feat.label}
                  </TableCell>
                  {plans.map((p) => {
                    const planFeatures = plansData?.[p]?.features || {};
                    const val = planFeatures[feat.key];

                    if (feat.allPlans) {
                      return (
                        <TableCell key={p} align="center">
                          <Iconify
                            icon="solar:check-linear"
                            width={18}
                            sx={{ color: "success.main" }}
                          />
                        </TableCell>
                      );
                    }

                    if (feat.type === "v2") {
                      const values = v2PlanValues(plansData?.[p]);
                      const v2Val = values[feat.key];
                      return (
                        <TableCell key={p} align="center">
                          <Typography variant="body2">
                            {typeof v2Val === "number"
                              ? feat.format(v2Val, values)
                              : "—"}
                          </Typography>
                        </TableCell>
                      );
                    }

                    if (feat.type === "securityPack") {
                      const has =
                        val === true || securityPack.included.includes(p);
                      if (!has && securityPack.eligible.includes(p)) {
                        return (
                          <TableCell key={p} align="center">
                            <Typography
                              variant="caption"
                              color="text.secondary"
                            >
                              Security Pack
                            </Typography>
                          </TableCell>
                        );
                      }
                      return (
                        <TableCell key={p} align="center">
                          {has ? (
                            <Iconify
                              icon="solar:check-linear"
                              width={18}
                              sx={{ color: "success.main" }}
                            />
                          ) : (
                            <Iconify
                              icon="solar:close-linear"
                              width={14}
                              sx={{ color: "error.main", opacity: 0.7 }}
                            />
                          )}
                        </TableCell>
                      );
                    }

                    if (feat.type === "bool") {
                      return (
                        <TableCell key={p} align="center">
                          {val ? (
                            <Iconify
                              icon="solar:check-linear"
                              width={18}
                              sx={{ color: "success.main" }}
                            />
                          ) : (
                            <Iconify
                              icon="solar:close-linear"
                              width={14}
                              sx={{ color: "error.main", opacity: 0.7 }}
                            />
                          )}
                        </TableCell>
                      );
                    }

                    if (feat.type === "numeric") {
                      return (
                        <TableCell key={p} align="center">
                          <Typography variant="body2">
                            {formatNumericEntitlement(val)}
                          </Typography>
                        </TableCell>
                      );
                    }

                    if (feat.type === "custom" && feat.format) {
                      return (
                        <TableCell key={p} align="center">
                          <Typography variant="body2">
                            {val != null ? feat.format(val) : "—"}
                          </Typography>
                        </TableCell>
                      );
                    }

                    return (
                      <TableCell key={p} align="center">
                        <Typography variant="caption">—</Typography>
                      </TableCell>
                    );
                  })}
                </TableRow>
              ))}
            </React.Fragment>
            );
          })}
        </TableBody>
      </Table>
    </TableContainer>
  );
}

FeatureMatrix.propTypes = {
  plansData: PropTypes.object,
  pricingV2: PropTypes.object,
  isAnnual: PropTypes.bool,
};

// ── Main Page ──────────────────────────────────────────────────────────────

// `interval` is the one whose amount the window shows; the switch behind it can
// still move when the plan is read again.
const NO_PLAN_CHANGE = {
  open: false,
  plan: null,
  interval: null,
  isLower: false,
};

export default function PricingPage() {
  // null until the person, or a purchase that is still going on, has chosen.
  const [chosenAnnual, setChosenAnnual] = useState(null);
  const [addonDialog, setAddonDialog] = useState({
    open: false,
    plan: null,
    action: null,
  });
  const [upgradeDialog, setUpgradeDialog] = useState(NO_PLAN_CHANGE);
  // The current plan while its change to yearly payment is being confirmed.
  const [yearlyDialog, setYearlyDialog] = useState(null);
  const [ratesDrawerOpen, setRatesDrawerOpen] = useState(false);
  const [previewState, setPreviewState] = useState({
    loading: false,
    data: null,
    error: null,
    unavailable: false,
  });
  // After the card page: the purchase whose plan the page still waits for.
  const [purchase, setPurchase] = useState(null);
  const wasPlanShown = useRef(false);
  const isPurchaseDone = useRef(false);
  const look = useRef({ id: 0, timer: null });

  // One look at the plans at a time: the next one, an answer, another change of
  // plan or leaving the page ends the last.
  const stopLooking = () => {
    look.current.id += 1;
    clearTimeout(look.current.timer);
  };
  const stopWaiting = () => {
    forgetPurchase();
    setPurchase(null);
  };
  const endPurchase = () => {
    isPurchaseDone.current = true;
    stopLooking();
    stopWaiting();
    // Loaded again, the return address would confirm this purchase once more.
    if (new URLSearchParams(window.location.search).has("session_id")) {
      window.history.replaceState({}, "", window.location.pathname);
    }
  };
  // The plan is changed, and the page still shows the one from before.
  const [isReadingNewPlan, setIsReadingNewPlan] = useState(false);
  const isPurchaseLate = usePurchaseClock(purchase?.since, stopWaiting);
  const changeInterval = (isNowAnnual) => {
    // The last choice counts, not the one of a card page that was left. While a
    // plan is set up, the purchase keeps its own period to know the plan by.
    const kept = readPurchase();
    if (kept?.since) savePurchase({ ...kept, isSwitchedTo: isNowAnnual });
    else forgetPurchase();
    setChosenAnnual(isNowAnnual);
  };

  // The answer to a later change names its limit itself, so the second look for
  // the limit of the purchase ends.
  const announceLimitOf = (result) => {
    if (!purchase) stopLooking();
    announceNewSpendLimit(result, data?.hard_cap_usd);
  };

  // The server decides; while the role is not known, nothing is switched off.
  const role = useSafeAuthContext().user?.organization_role;
  const canEditAddons = !role || ["Owner", "Admin"].includes(role);

  const [downgradeOpen, setDowngradeOpen] = useState(false);
  const [cardProblem, setCardProblem] = useState(null);

  // 402: the card was declined or there is none, so the customer needs another
  // one. True when it was that.
  const showChangeError = (err, fallback) => {
    const reason = errorReason(err, fallback);
    const needsCard = err?.statusCode === 402;
    if (needsCard) setCardProblem(reason);
    else enqueueSnackbar(reason, { variant: "error" });
    return needsCard;
  };
  // Counts the previews asked for. A slower answer for a plan opened earlier
  // must not price the plan that is confirmed now.
  const previewRequest = useRef(0);
  // That count when the downgrade window was closed.
  const downgradeClosedAt = useRef(0);

  const fetchPlanPreview = useCallback(async (targetPlan, interval) => {
    const previewEndpoint = getBillingV2Endpoint("planPreview");
    previewRequest.current += 1;
    const request = previewRequest.current;
    setPreviewState({
      loading: true,
      data: null,
      error: null,
      unavailable: false,
    });
    try {
      const res = await axios.post(previewEndpoint, {
        plan: targetPlan,
        billing_interval: interval,
      });
      if (request !== previewRequest.current) return;
      setPreviewState({
        loading: false,
        data: res?.data?.result ?? null,
        error: null,
        unavailable: false,
      });
    } catch (err) {
      if (request !== previewRequest.current) return;
      const status = err?.statusCode ?? err?.response?.status ?? err?.status;
      if (status === 404 || status === 501) {
        setPreviewState({
          loading: false,
          data: null,
          error: null,
          unavailable: true,
        });
        return;
      }
      setPreviewState({
        loading: false,
        data: null,
        error: errorReason(err, "Could not calculate proration preview."),
        unavailable: false,
      });
    }
  }, []);
  const queryClient = useQueryClient();

  // Handle Stripe Checkout redirect (upgrade=success&session_id=...)
  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const upgrade = params.get("upgrade");
    const sessionId = params.get("session_id");
    let cancelled = false;

    const kept = readPurchase();
    // The page was left or loaded again while the plan was being set up.
    const isResumed = !upgrade && Boolean(kept?.since);

    let bought = kept;
    const waitForPlan = (next) => {
      bought = next;
      // Too long ago, or the page that is open now has seen the end of it.
      const { isSwitchedTo } = readPurchase() ?? {};
      if (isPurchaseOver(bought) || (cancelled && !readPurchase())) return;
      savePurchase({ ...bought, isSwitchedTo });
      if (cancelled) return;
      wasPlanShown.current = false;
      setPurchase(bought);
    };

    // The server sets the default limit a moment after it has changed the plan.
    const SPEND_LIMIT_DELAY_MS = 5000;
    const announceSpendLimit = (isSecondLook = false) => {
      const plans = queryClient.getQueryData(PLANS_QUERY_KEY)?.data?.result;
      const isSaid = announceChangedSpendLimit(
        bought?.cap,
        plans?.hard_cap_usd,
      );
      if (isSaid || isSecondLook || bought?.cap === undefined) return;
      stopLooking();
      const { id } = look.current;
      look.current.timer = setTimeout(async () => {
        await queryClient.invalidateQueries({ queryKey: PLANS_QUERY_KEY });
        if (id === look.current.id) announceSpendLimit(true);
      }, SPEND_LIMIT_DELAY_MS);
    };

    const MAX_PENDING_POLL_ATTEMPTS = 15;
    const PENDING_POLL_INTERVAL_MS = 2000;
    const LATE_POLL_INTERVAL_MS = 15_000;

    const lookForPlanIn = (delay, attempt = 0) => {
      stopLooking();
      const { id } = look.current;
      look.current.timer = setTimeout(() => lookForPlan(id, attempt), delay);
    };
    const lookForPlan = async (id, attempt) => {
      // The answer can reach the page that was left, which keeps what it says.
      const stored = isResumed ? readPurchase() : bought;
      // Without a return the card page is still open, and nothing is set up.
      const known = stored?.since ? stored : null;
      if (isResumed && known) {
        bought = known;
        setPurchase(known);
      }
      // The purchase failed after all, or is too long ago.
      const isOver = !known || isPurchaseOver(known);
      if (isOver && !wasPlanShown.current) {
        stopWaiting();
        return;
      }
      try {
        const pollRes = await axios.get(endpoints.settings.v2.plansAndAddons, {
          timeout: LATE_POLL_INTERVAL_MS,
        });
        if (id !== look.current.id) return;
        const planData = pollRes?.data?.result ?? pollRes?.data;
        const isBought = isBoughtPlan(bought, planData);
        // Bought and changed again since: the page only shows the plan of now.
        const isChangedSince =
          isPurchaseOvertaken(bought, planData) ||
          (bought.isDone && planData && !isPlanUnread(planData));
        if (isBought || isChangedSince) {
          endPurchase();
          // The query keeps the whole reply; its reader selects data.result.
          queryClient.setQueryData(PLANS_QUERY_KEY, pollRes);
          queryClient.invalidateQueries({ queryKey: PLANS_QUERY_KEY });
          queryClient.invalidateQueries({ queryKey: ["v2-billing-overview"] });
          queryClient.invalidateQueries({ queryKey: ["v2-usage-overview"] });
          if (!isBought) return;
          // Without a known plan, a paid one at once is the plan from before.
          if (bought.plan || (attempt > 0 && !wasPlanShown.current)) {
            enqueueSnackbar("Plan upgraded successfully!", {
              variant: "success",
            });
          }
          announceSpendLimit();
          return;
        }
        // The page has shown the bought plan, and it was changed since.
        if (wasPlanShown.current) return;
        // The person can have set an own limit while the page was left.
        const latest = isResumed && attempt === 0 ? readPurchase() : null;
        if (latest && planData?.hard_cap_usd !== undefined) {
          savePurchase({ ...latest, cap: planData.hard_cap_usd });
        }
      } catch {
        // Keep polling while Stripe webhook finalizes activation
      }
      if (id !== look.current.id) return;
      lookForPlanIn(
        attempt + 1 < MAX_PENDING_POLL_ATTEMPTS
          ? PENDING_POLL_INTERVAL_MS
          : LATE_POLL_INTERVAL_MS,
        attempt + 1,
      );
    };

    // Also after going back from the card page or the bank.
    if (kept?.interval || kept?.isSwitchedTo !== undefined) {
      setChosenAnnual(kept.isSwitchedTo ?? kept.interval === "annual");
    }
    if (upgrade === "success" && sessionId) {
      let isStillPending = false;
      let isAtTheBank = false;
      let isLimitSaid = false;
      waitForPlan({
        ...kept,
        session: sessionId,
        since: kept?.session === sessionId ? kept.since : Date.now(),
      });
      // The plan can be there although the answer is late or got lost.
      lookForPlanIn(
        bought.since + LATE_AFTER_MS - Date.now(),
        MAX_PENDING_POLL_ATTEMPTS,
      );
      // The payment provider's notice does the rest. It can end with a question
      // of the bank or a refused card, which only a second try tells; the server
      // refuses one while it is still at work.
      const waitOn = (message) => {
        isStillPending = true;
        if (message) enqueueSnackbar(message, { variant: "info" });
        queryClient.invalidateQueries({ queryKey: PLANS_QUERY_KEY });
        queryClient.invalidateQueries({ queryKey: ["v2-billing-overview"] });
        lookForPlanIn(PENDING_POLL_INTERVAL_MS);
      };
      axios
        .put(endpoints.settings.v2.upgradeToPayg, { session_id: sessionId })
        .then((res) => {
          // The page has found the plan by itself.
          if (isPurchaseDone.current) return;
          stopLooking();
          const result = res?.data?.result;
          const isPending = res?.status === 202 || result?.status === "pending";
          // The bank asks the customer first: no plan comes by itself, so the
          // way to the bank must stay open, also when this page was left.
          if (result?.requires_action === true) {
            isAtTheBank = true;
            setPurchase(null);
            const isKept = Boolean(readPurchase());
            // Only the billing period that was chosen, as before the card page.
            if (isKept) savePurchase({ ...bought, since: undefined });
            if (!cancelled || isKept) handlePaymentConfirmation(result, bought);
          } else {
            waitForPlan({
              ...bought,
              ...(V2_PLAN_KEYS.includes(result?.plan) && { plan: result.plan }),
              canChooseAgain: isPending,
              isDone: !isPending,
            });
          }
          if (cancelled || isAtTheBank) return;
          if (isPending) {
            waitOn(
              result?.message ||
                "Plan upgrade is activating — refreshing your plan status.",
            );
            return;
          }
          endBankPayment(result);
          if (
            result?.checkout_ended ||
            result?.plan === "free" ||
            result?.plan === "developer"
          ) {
            stopWaiting();
          } else {
            // "unchanged" is the answer to a buyer whose plan was switched on
            // before the page asked, and to one whose colleague had bought it.
            // The reply does not say which, so nothing is said about a charge.
            enqueueSnackbar(
              result?.action === "unchanged"
                ? PLAN_IS_ON
                : "Plan upgraded successfully!",
              { variant: "success" },
            );
            isLimitSaid = announceNewSpendLimit(result, bought.cap);
          }
          queryClient.invalidateQueries({ queryKey: PLANS_QUERY_KEY });
          queryClient.invalidateQueries({ queryKey: ["v2-billing-overview"] });
          queryClient.invalidateQueries({ queryKey: ["v2-usage-overview"] });
        })
        .catch((err) => {
          if (isPurchaseDone.current) return;
          stopLooking();
          // No connection, or a fault of the server: the plan can still come.
          if (!isRefusal(err)) {
            waitForPlan({ ...bought, canChooseAgain: true });
            if (!cancelled) waitOn();
            return;
          }
          stopWaiting();
          if (cancelled) return;
          showChangeError(err, "Failed to confirm upgrade");
        })
        .finally(async () => {
          // Left meanwhile: the page goes on from the kept purchase next time.
          if (cancelled) return;
          // Clean URL params
          window.history.replaceState({}, "", window.location.pathname);
          if (isStillPending || isAtTheBank || isPurchaseDone.current) return;
          // The waiting line goes when the page shows the answer.
          await queryClient.invalidateQueries(
            { queryKey: PLANS_QUERY_KEY },
            { cancelRefetch: false },
          );
          if (cancelled || isPurchaseDone.current) return;
          stopWaiting();
          if (!isLimitSaid) announceSpendLimit();
        });
    } else if (upgrade === "cancelled") {
      forgetPurchase();
      enqueueSnackbar("Upgrade cancelled", { variant: "info" });
      window.history.replaceState({}, "", window.location.pathname);
    } else if (isResumed) {
      setPurchase(kept);
      lookForPlanIn(0);
    }

    return () => {
      cancelled = true;
      stopLooking();
    };
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const {
    data,
    dataUpdatedAt: plansReadAt,
    isLoading,
    refetch,
    isRefetching,
  } = usePlansAndAddons(true, { errorHandled: true });

  // The Monthly / Annual switch only sets the interval of a plan change, so
  // it sits with the plans and states the catalog's real yearly saving. It starts
  // on what the organization pays now: the other prices are not the ones it has.
  const annualSavings = annualPlanSavings(data?.pricing_v2);
  const annualLabel = annualSavingsLabel(annualSavings);
  const isAnnual =
    chosenAnnual ?? (annualLabel !== null && isPaidByTheYear(data));

  // The Security Pack is charged to the saved payment method at once, so its
  // window shows the amount first and cannot be confirmed without it.
  const isAddingSecurityPack =
    addonDialog.open &&
    addonDialog.action === "add" &&
    addonDialog.plan === "security_pack";
  const securityPackCharge = useExactCharge({
    url: getBillingV2Endpoint("addonPreview"),
    request: { addon: "security_pack" },
    enabled: isAddingSecurityPack,
    accepts: agreedCharge,
  });
  const [chargeNotice, setChargeNotice] = useState(null);
  const isAddonSent = useRef(false);

  const closeDialog = () => {
    previewRequest.current += 1;
    setAddonDialog({ open: false, plan: null, action: null });
    setPreviewState({
      loading: false,
      data: null,
      error: null,
      unavailable: false,
    });
  };

  const upgradeMutation = useMutation({
    mutationFn: async ({ plan, billingInterval }) => {
      const normalizedPlan =
        PLAN_ALIAS_MAP[String(plan || "").toLowerCase()] || plan || "team";
      const payload = {
        plan: normalizedPlan === "developer" ? "team" : normalizedPlan,
        billing_interval: billingInterval,
      };
      const res = await axios
        .post(endpoints.settings.v2.upgradeToPayg, payload)
        .catch((err) => {
          // Chosen again and the card is refused: this purchase ends here.
          if (err?.statusCode === 402 && purchase?.plan === payload.plan) {
            endPurchase();
          }
          throw err;
        });
      const result = res.data?.result;
      if (result?.checkout_url) {
        // Redirect to Stripe Checkout when no default payment method is on file.
        // The browser can show this page again as it was left: it must not wait
        // for the purchase from before, and nothing is being set up for this one.
        endPurchase();
        const bought = {
          plan: payload.plan,
          interval: payload.billing_interval,
          before: String(data?.plan_v2 || "").toLowerCase(),
        };
        savePurchase({ ...bought, cap: data?.hard_cap_usd });
        if (!handlePaymentConfirmation(result, bought)) {
          window.location.href = result.checkout_url;
        }
        return result;
      }
      return result;
    },
    meta: { errorHandled: true },
    // Noted before the request leaves: the page can be loaded again before the
    // answer. It stays after a refusal, because the bank can still wait then.
    onMutate: () => {
      setCardProblem(null);
      const hadOpenCharge = hasOpenCharge();
      noteOpenCharge();
      return { hadOpenCharge };
    },
    onSuccess: (result, _choice, { hadOpenCharge }) => {
      if (result?.checkout_url) {
        if (result.requires_action === true) closeUpgradeDialog();
        return;
      }
      const bought = { plan: result?.plan, before: data?.plan_v2 };
      if (handlePaymentConfirmation(result, bought)) {
        closeUpgradeDialog();
        return;
      }
      // A 202 for a contract plan (Enterprise): the plan did not change, so
      // pass on the server's message instead of a success.
      if (result?.contact_sales === true) {
        enqueueSnackbar(
          result.message || "This plan is set up with our sales team.",
          { variant: "info" },
        );
        closeUpgradeDialog();
        return;
      }
      const isPaidByAnother =
        result?.action === "unchanged" &&
        !purchase &&
        !bankPayment &&
        !isPlanDue &&
        !hadOpenCharge;
      if (isPaidByAnother) forgetOpenCharge();
      // Chosen again, or another plan, while the page still waited.
      endPurchase();
      endBankPayment(result);
      if (isPaidByAnother) enqueueSnackbar(PLAN_IS_THERE, { variant: "info" });
      else if (result?.action === "unchanged")
        enqueueSnackbar(PLAN_IS_ON, { variant: "success" });
      else
        enqueueSnackbar("Plan updated successfully!", { variant: "success" });
      announceLimitOf(result);
      setIsReadingNewPlan(true);
      queryClient
        .invalidateQueries({ queryKey: PLANS_QUERY_KEY })
        .finally(() => setIsReadingNewPlan(false));
      queryClient.invalidateQueries({ queryKey: ["v2-billing-overview"] });
      queryClient.invalidateQueries({ queryKey: ["v2-usage-overview"] });
      closeUpgradeDialog();
    },
    onError: (err) => {
      if (!isRefusal(err)) {
        // No answer, or a fault in the middle: it can have been changed and paid.
        enqueueSnackbar(errorReason({ result: err?.result }, PLAN_UNKNOWN), {
          variant: "warning",
        });
        readPlanAgain();
        closeUpgradeDialog();
        return;
      }
      if (showChangeError(err, "Upgrade failed")) closeUpgradeDialog();
    },
  });

  const addonMutation = useMutation({
    meta: { errorHandled: true },
    onMutate: () => setCardProblem(null),
    // Without a connection it fails and does not wait for one: by then the
    // person can have changed their mind.
    networkMode: "always",
    mutationFn: async ({ plan, agreed }) => {
      try {
        return await axios.post(endpoints.settings.v2.addAddon, {
          ...addAddonRequest(plan),
          ...agreed,
        });
      } catch (err) {
        if (!isRefusal(err)) return { askAgainBecause: OUTCOME_UNKNOWN };
        // The amount is not what was shown, or somebody else changes the plan
        // right now: an answer, not a failure.
        const reason = refusalReason(err);
        if (agreed && reason && err?.statusCode === 409)
          return { askAgainBecause: reason };
        throw err;
      }
    },
    onSuccess: (res, { plan, agreed }) => {
      if (res.askAgainBecause) {
        // The plan can have the add-on by now.
        queryClient.invalidateQueries({ queryKey: PLANS_QUERY_KEY });
        queryClient.invalidateQueries({ queryKey: ["v2-billing-overview"] });
        queryClient.invalidateQueries({ queryKey: ["v2-usage-overview"] });
        if (agreed) {
          setChargeNotice(res.askAgainBecause);
          securityPackCharge.askAgain();
        } else {
          enqueueSnackbar(res.askAgainBecause, { variant: "warning" });
          closeDialog();
        }
        return;
      }
      const result = res.data?.result;
      const bought = {
        addon: plan,
        // The plan under the add-on. A colleague can have changed it since this page
        // was read.
        before: result?.plan ?? data?.plan_v2,
        packs: data?.burst_packs,
      };
      if (handlePaymentConfirmation(result, bought)) {
        closeDialog();
        return;
      }
      endBankPayment(result);
      // The reply's own `plan` is the plan the add-on sits on.
      const addonName = data?.addons?.find((a) => a.key === plan)?.display_name;
      if (plan === "security_pack") {
        sayPackIsThere(result?.action, addonName || "Security Pack", agreed);
      } else {
        enqueueSnackbar(`${addonName || "Add-on"} add-on activated!`, {
          variant: "success",
        });
      }
      announceLimitOf(result);
      queryClient.invalidateQueries({ queryKey: PLANS_QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ["v2-billing-overview"] });
      queryClient.invalidateQueries({ queryKey: ["v2-usage-overview"] });
      closeDialog();
    },
    onError: (err) => {
      showChangeError(err, "Failed to add add-on");
      closeDialog();
    },
    onSettled: () => {
      isAddonSent.current = false;
    },
  });

  const removeMutation = useMutation({
    mutationFn: (plan) =>
      axios.post(endpoints.settings.v2.removeAddon, removeAddonRequest(plan)),
    meta: { errorHandled: true },
    onSuccess: (res, plan) => {
      endBankPayment(res?.data?.result);
      const action = res?.data?.result?.action;
      const removedImmediately =
        plan === "security_pack" ||
        (typeof action === "string" &&
          action !== "cancel_scheduled" &&
          action !== "already_scheduled");
      enqueueSnackbar(
        removedImmediately
          ? plan === "security_pack"
            ? "Security Pack removed immediately. Prorated credit will appear on your next invoice."
            : "Add-on removed immediately. Prorated credit will appear on your next invoice."
          : "Add-on will be removed at end of billing period",
        {
          variant: "info",
        },
      );
      announceLimitOf(res?.data?.result);
      queryClient.invalidateQueries({ queryKey: PLANS_QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ["v2-billing-overview"] });
      queryClient.invalidateQueries({ queryKey: ["v2-usage-overview"] });
      closeDialog();
    },
    onError: (err) => {
      enqueueSnackbar(errorReason(err, "Failed to remove add-on"), {
        variant: "error",
      });
      closeDialog();
    },
  });

  // Also after an error: the server can have done it although its answer got
  // lost, or somebody else did it in another tab.
  const readPlanAgain = () => {
    queryClient.invalidateQueries({ queryKey: PLANS_QUERY_KEY });
    queryClient.invalidateQueries({ queryKey: ["v2-billing-overview"] });
    queryClient.invalidateQueries({ queryKey: ["v2-usage-overview"] });
  };

  const reinstateMutation = useMutation({
    mutationFn: () => axios.put(endpoints.settings.v2.reinstateAddon),
    meta: { errorHandled: true },
    onSuccess: () => {
      enqueueSnackbar(
        isOnV2Plan
          ? "Your plan stays active and renews as before."
          : "Add-on reinstated. Your plan stays active.",
        { variant: "success" },
      );
    },
    onError: (err) =>
      enqueueSnackbar(errorReason(err, "Failed to undo the cancellation"), {
        variant: "error",
      }),
    onSettled: readPlanAgain,
  });

  // Team and Business end through the plan change, the same call that starts
  // them. The older Pay-as-you-go plan has its own call and ends at once.
  const downgradeMutation = useMutation({
    mutationFn: () =>
      isOnV2Plan
        ? axios.post(endpoints.settings.v2.upgradeToPayg, { plan: "developer" })
        : axios.post(endpoints.settings.v2.downgradeToFree, {}),
    meta: { errorHandled: true },
    onSuccess: (res) => {
      endBankPayment(res?.data?.result);
      const { message, variant } = downgradeNotice(res?.data?.result);
      enqueueSnackbar(message, { variant });
    },
    onError: (err) =>
      enqueueSnackbar(errorReason(err, "Downgrade failed"), {
        variant: "error",
      }),
    onSettled: readPlanAgain,
  });

  const handleUpgrade = (plan, { isLower = false } = {}) => {
    // A contract plan has no self-serve price: send it to sales, never to a
    // $0 upgrade preview.
    if (isSalesOnlyPlan(findCatalogPlan(data?.pricing_v2, plan), plan)) {
      window.open(ENTERPRISE_SALES_URL, "_blank", "noopener,noreferrer");
      return;
    }
    if (plan === "free" || plan === "developer") {
      // An old add-on is removed first: the server previews no plan change
      // for it.
      if (legacyAddonKey) {
        handleRemoveAddon(legacyAddonKey);
        return;
      }
      setDowngradeOpen(true);
      fetchPlanPreview("developer", "monthly");
      return;
    }
    const interval = isAnnual ? "annual" : "monthly";
    setUpgradeDialog({ open: true, plan, interval, isLower });
    fetchPlanPreview(plan, interval);
  };

  const closeUpgradeDialog = () => {
    previewRequest.current += 1;
    setUpgradeDialog(NO_PLAN_CHANGE);
    setPreviewState({
      loading: false,
      data: null,
      error: null,
      unavailable: false,
    });
  };

  const closeDowngradeDialog = () => {
    previewRequest.current += 1;
    downgradeClosedAt.current = previewRequest.current;
    setDowngradeOpen(false);
  };

  // Runs once the window has faded out. A window opened meanwhile has asked for
  // its own preview, which must stay.
  const clearDowngradePreview = () => {
    if (previewRequest.current !== downgradeClosedAt.current) return;
    setPreviewState({
      loading: false,
      data: null,
      error: null,
      unavailable: false,
    });
  };

  const canConfirmPreview =
    !previewState.loading &&
    !previewState.error &&
    (Boolean(previewState.data) || previewState.unavailable);
  const canConfirmAddon = isAddingSecurityPack
    ? Boolean(securityPackCharge.charge)
    : canConfirmPreview;

  const handleUpgradeConfirm = () => {
    if (!canConfirmPreview) return;
    upgradeMutation.mutate({
      plan: upgradeDialog.plan,
      billingInterval: upgradeDialog.interval,
    });
  };

  const handleDowngradeConfirm = () => {
    if (!canConfirmPreview) return;
    // The plan decides what ends. An active V2 add-on is not the plan, and
    // leaving the plan must never turn into removing the add-on.
    if (legacyAddonKey) {
      removeMutation.mutate(legacyAddonKey);
    } else if (planKey !== "free" && planKey !== "developer") {
      downgradeMutation.mutate();
    }
    closeDowngradeDialog();
  };

  // The plan preview prices plans, never add-ons: it reads "boost" as Business.
  // The Security Pack asks for its own amount (securityPackCharge); the other
  // add-ons state their monthly fee and how they are charged.
  const handleAddAddon = useCallback((plan) => {
    previewRequest.current += 1;
    setChargeNotice(null);
    setAddonDialog({ open: true, plan, action: "add" });
    setPreviewState({
      loading: false,
      data: null,
      error: null,
      unavailable: true,
    });
  }, []);

  const handleRemoveAddon = useCallback((plan) => {
    setAddonDialog({ open: true, plan, action: "remove" });
  }, []);

  const handleReinstateAddon = useCallback(() => {
    reinstateMutation.mutate();
  }, [reinstateMutation]);

  const handleDialogConfirm = useCallback(() => {
    if (addonDialog.action === "add" && !canConfirmAddon) return;
    const { plan, action } = addonDialog;
    if (action === "add") {
      // A double click comes before the button is drawn as disabled.
      if (isAddonSent.current) return;
      isAddonSent.current = true;
      setChargeNotice(null);
      addonMutation.mutate({
        plan,
        agreed: isAddingSecurityPack
          ? agreedCharge(securityPackCharge.charge)
          : null,
      });
    } else if (action === "remove") {
      removeMutation.mutate(plan);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    addonDialog.plan,
    addonDialog.action,
    canConfirmAddon,
    securityPackCharge.charge,
  ]);

  const { data: customBilling } = useCustomBillingSummary(
    Boolean(!isLoading && !data?.custom_contract && !data?.scoped_credits),
  );

  // The page's own plan decides, however it got here.
  const isPlanThere =
    isBoughtPlan(purchase, data) || isPurchaseOvertaken(purchase, data);
  const isWaitingForPlan = purchase !== null && !isPlanThere;
  useEffect(() => {
    if (!purchase || !isPlanThere) return;
    // Seen once it is done: the next change of plan is not this purchase.
    wasPlanShown.current = true;
    forgetPurchase();
    setPurchase(null);
  }, [purchase, isPlanThere]);
  const { payment: bankPayment, isPlanDue } = useBankPayment(data, plansReadAt);
  // Bought by a colleague, or in another window, and not there yet. The plans can
  // be from before the bank asked: then it is this person's own purchase.
  const isOwnSetUp =
    purchase || bankPayment?.plan === data?.plan_being_set_up?.plan;
  const setUpByOthers = isOwnSetUp ? null : data?.plan_being_set_up;
  const isAnyPlanAwaited = Boolean(setUpByOthers || bankPayment || isPlanDue);
  useEffect(() => {
    if (!isAnyPlanAwaited) return undefined;
    const timer = setInterval(
      () => queryClient.invalidateQueries({ queryKey: PLANS_QUERY_KEY }),
      15_000,
    );
    return () => clearInterval(timer);
  }, [isAnyPlanAwaited, queryClient]);
  const planSetupNotice = isWaitingForPlan ? (
    <PlanSetupNotice isLate={isPurchaseLate} isDone={purchase.isDone} />
  ) : isReadingNewPlan ? (
    <PlanSetupNotice isDone />
  ) : setUpByOthers ? (
    <PlanSetupNotice
      planOfOthers={
        catalogPlansByKey(data.pricing_v2)[setUpByOthers.plan]?.display_name ||
        "A new plan"
      }
    />
  ) : (
    bankPayment && (
      <BankPaymentNotice
        payment={bankPayment}
        onClose={forgetBankPayment}
        isShownAtOnce
      />
    )
  );
  // Off only while the page can expect the answer. After that the purchase can
  // have ended at the bank, and these buttons are the way there.
  const arePlansLocked =
    isReadingNewPlan ||
    Boolean(setUpByOthers) ||
    (isWaitingForPlan && !isPurchaseLate && !purchase.canChooseAgain);

  if (isLoading) {
    return (
      <Box p={3}>
        {planSetupNotice}
        <Skeleton variant="text" width={300} height={40} />
        <Stack direction="row" spacing={2} mt={3}>
          <Skeleton variant="rounded" height={250} sx={{ flex: 1 }} />
          <Skeleton variant="rounded" height={250} sx={{ flex: 1 }} />
        </Stack>
      </Box>
    );
  }

  // Without the plan in force, any plan named or offered here could be wrong.
  if (!data || data.plan_unavailable === true) {
    return (
      <Box>
        <PageHeader title="Plans & Pricing" sx={{ mb: 3 }} />
        {planSetupNotice}
        <LoadFailedState
          title="Plans couldn't be loaded"
          onRetry={refetch}
          retrying={isRefetching}
        />
      </Box>
    );
  }

  const tiers = data?.tiers || [];
  const addons = (data?.addons || []).filter((addon) => !isTeamPack(addon));
  const packs = (data?.addons || []).filter(isTeamPack);
  const rawCurrentPlan = data?.current_plan || "free";
  const isCustomPricing =
    data?.isCustomPricing ?? data?.is_custom_pricing ?? false;
  const rawCustomContract =
    data?.custom_contract ?? customBilling?.custom_contract ?? null;
  const isCustomContractExpired = Boolean(
    rawCustomContract &&
      (rawCustomContract.expired === true ||
        rawCustomContract.status === "expired" ||
        rawCustomContract.active === false),
  );
  const customContract =
    rawCustomContract && !isCustomContractExpired ? rawCustomContract : null;
  const hasExplicitCurrentFlags = [...tiers, ...addons].some(
    (item) => typeof item?.is_current === "boolean",
  );
  const explicitCurrentAddon = addons.find((a) => a?.is_current === true);
  const explicitCurrentTier = tiers.find((t) => t?.is_current === true);
  const v2PlanKey = String(data?.plan_v2 || "").toLowerCase();
  const currentPlan = hasExplicitCurrentFlags
    ? explicitCurrentAddon?.key ||
      explicitCurrentTier?.key ||
      (v2PlanKey === "developer" ? "free" : v2PlanKey || "free")
    : isCustomContractExpired && rawCurrentPlan === "enterprise"
      ? v2PlanKey === "developer" || !v2PlanKey
        ? "free"
        : v2PlanKey
      : rawCurrentPlan;
  const scopedCredits =
    data?.scoped_credits ?? customBilling?.scoped_credits ?? null;
  const hasScopedCredits =
    Array.isArray(scopedCredits?.grants) && scopedCredits.grants.length > 0;
  const rawPlanChangeLocked =
    data?.planChangeLocked ?? data?.plan_change_locked ?? false;
  const serverAllowPlanChange =
    data?.allowPlanChange ?? data?.allow_plan_change;
  const serverAllowSelfServeAddons =
    data?.allowSelfServeAddons ?? data?.allow_self_serve_addons;
  const planChangeLocked =
    rawPlanChangeLocked || serverAllowPlanChange === false;
  const allowSelfServeAddons =
    !rawPlanChangeLocked && serverAllowSelfServeAddons !== false;
  const planChangeLockedReason =
    data?.planChangeLockedReason ||
    data?.plan_change_locked_reason ||
    (planChangeLocked
      ? "Plan changes are managed under your custom billing contract."
      : "");
  const customDetails = data?.customDetails ?? data?.custom_details ?? null;
  const currentAddon = hasExplicitCurrentFlags
    ? explicitCurrentAddon
    : addons.find((a) => a.key === currentPlan);
  // The plan itself, never an add-on on top of it.
  const planKey = explicitCurrentTier?.key || v2PlanKey || currentPlan;
  const legacyAddonKey = LEGACY_ADDON_KEYS.includes(currentAddon?.key)
    ? currentAddon.key
    : null;
  // The plan named in the "Current:" banner. A V2 org's plan is its current
  // tier (Team, Business); an active Security Pack or Warm Pool is an add-on
  // on top of it, never the plan itself.
  const statusPlan =
    currentAddon && !V2_ADDON_KEYS.includes(currentAddon.key)
      ? currentAddon
      : V2_PLAN_KEYS.includes(explicitCurrentTier?.key)
        ? explicitCurrentTier
        : null;
  const dialogAddon = addons.find((a) => a.key === addonDialog.plan);
  // Of the Security Pack, by the server: had before it, or from another pack.
  const rightsThatStay = Array.isArray(data?.security_pack_rights_that_stay)
    ? data.security_pack_rights_that_stay
    : [];
  const removedPack = previewState.data?.removed_addons?.find?.(
    (one) => one.addon === "security_pack",
  );
  const packKeeps = securityPackKeeps(
    addons.find((a) => a.key === "security_pack"),
    data?.pricing_v2,
    rightsThatStay,
  );
  const packEndNotice = removedPack && (
    <>
      {packKeeps && (
        <Typography variant="caption" data-testid="security-pack-keeps">
          {packKeeps}
        </Typography>
      )}
      {!rightsThatStay.includes("saml_sso") && (
        <SingleSignOnNotice removedOn={removedPack.effective_date} />
      )}
    </>
  );
  const isDialogLoading = addonMutation.isPending || removeMutation.isPending;
  const storageNote = storageBillingNote(data?.pricing?.storage);

  // A legacy add-on remains on its own catalog even if the reply also carries
  // V2 tiers. Do not put V2 Team/Business cards or matrix columns beside it.
  const hasV2Tiers = tiers.some((t) => V2_PLAN_KEYS.includes(t?.key));
  const isOlderPlan =
    Boolean(legacyAddonKey) ||
    (!hasV2Tiers && ["payg", ...LEGACY_ADDON_KEYS].includes(currentPlan));
  const visibleTiers = isOlderPlan
    ? tiers.filter((tier) => !V2_PLAN_KEYS.includes(tier?.key))
    : tiers;
  // Build plan data map for feature matrix (overlay live pricing_v2 catalog if present)
  const plansData = {};
  [...visibleTiers, ...addons].forEach((p) => {
    plansData[p.key] = p;
  });
  const rawCatalogPlans = isOlderPlan ? null : data?.pricing_v2?.plans;
  const rateOptions = { plan: PLAN_ALIAS_MAP[planKey] || planKey, isOlderPlan };
  const rateTable = buildUsageRateTable(shownPricing(data), rateOptions);
  const platformRows = buildPlatformSummaryRateRows(data?.pricing, rateOptions);
  if (Array.isArray(rawCatalogPlans)) {
    rawCatalogPlans.forEach((p) => {
      if (p?.key) {
        plansData[p.key] = { ...(plansData[p.key] || {}), ...p };
      }
    });
  } else if (rawCatalogPlans && typeof rawCatalogPlans === "object") {
    Object.entries(rawCatalogPlans).forEach(([k, p]) => {
      if (p && typeof p === "object") {
        plansData[k] = { ...(plansData[k] || {}), key: k, ...p };
      }
    });
  }

  const catalogPlans = catalogPlansByKey(data?.pricing_v2);
  const preview = shownPreview(previewState.data, catalogPlans);
  const changesWithPlan = otherChanges(preview);
  const isAddingAddon = addonDialog.open && addonDialog.action === "add";
  const limitWithAddon = isAddingAddon
    ? limitAfterAddon(data, addonDialog.plan, {
        hasContract: isCustomPricing || Boolean(customContract),
      })
    : null;
  const currentPlanRank = Number(catalogPlans[v2PlanKey]?.rank);
  // An org on an old plan gets only that plan's own tiers from the server. The
  // paid plans it can buy instead come from the catalog, by name and price.
  const newPlans = hasV2Tiers
    ? []
    : Object.values(catalogPlans)
        .filter((p) => p.self_serve !== false && Number(p.monthly_usd) > 0)
        .sort((a, b) => Number(a.rank) - Number(b.rank));
  const canBuyNewPlans = newPlans.length > 0 && !legacyAddonKey;
  const isTierCurrent = (tier) => {
    // Boost, Scale and the old Enterprise are add-ons on top of Pay-as-you-go.
    if (tier.key === "payg" && legacyAddonKey) return true;
    // Honor explicit V2 is_current when present (e.g. expired Enterprise
    // must not falsely mark Pay-as-you-go as the current plan).
    if (typeof tier.is_current === "boolean") return tier.is_current;
    if (hasExplicitCurrentFlags) return false;
    const onFreePlan = currentPlan === "free" || currentPlan === "developer";
    return tier.key === "free" || tier.key === "developer"
      ? onFreePlan
      : !onFreePlan;
  };
  // Pay-as-you-go is no longer sold next to the plans that replace it.
  const shownTiers = visibleTiers.filter(
    (tier) => tier.key !== "payg" || !canBuyNewPlans || isTierCurrent(tier),
  );
  // Only for the names in "Available on Business.", also on an older plan.
  const namedPlans = [...visibleTiers, ...Object.values(catalogPlans)];
  const upgradeTarget =
    catalogPlans[PLAN_ALIAS_MAP[upgradeDialog.plan] || upgradeDialog.plan];
  const isStepDown =
    hasV2Tiers && Number(upgradeTarget?.rank) < currentPlanRank;
  // A V2 plan billed yearly shows its yearly price from the catalog; a
  // monthly fee would misstate it.
  const statusPlanIsV2 = V2_PLAN_KEYS.includes(statusPlan?.key);
  const statusQuote = resolvePlanIntervalQuote(
    catalogPlans[statusPlan?.key],
    data?.billing_interval === "annual" ? "annual" : "monthly",
    { fallbackMonthlyUsd: statusPlan?.platform_fee_monthly },
  );
  let statusFeeLabel = null;
  if (statusPlanIsV2 && statusQuote.isAnnual) {
    statusFeeLabel = `${fCurrency(statusQuote.annualTotalUsd)}/yr`;
  } else if (statusPlan?.platform_fee_monthly > 0) {
    statusFeeLabel = `${fCurrency(statusPlan.platform_fee_monthly)}/mo`;
  }
  // The old Enterprise add-on shares its key with the new plan, but a removed
  // add-on ends on Pay-as-you-go, not on Developer.
  const isOnV2Plan = hasV2Tiers && statusPlanIsV2 && !legacyAddonKey;
  const planIsEnding = isOnV2Plan && data?.pending_cancel === true;
  const planEndDay = billingDay(data?.cancel_at);
  const isLowerPlan = upgradeDialog.isLower || isStepDown;
  const upgradeName =
    previewState.data?.target_plan_display_name ||
    upgradeTarget?.display_name ||
    (upgradeDialog.plan === "payg" ? "Team" : upgradeDialog.plan || "Paid");
  let pageDescription =
    "Start free or pay as you go. Add Boost, Scale, or Enterprise for advanced features and higher limits.";
  if (isCustomPricing || planChangeLocked) {
    pageDescription =
      "What your plan includes and what it costs. Your plan is changed together with our team.";
  } else if (hasV2Tiers && !isOlderPlan) {
    pageDescription =
      "Start on Developer for $0, or move to Team, Business or Enterprise. Add the Security Pack or a Dedicated Warm Pool when you need them.";
  }

  return (
    <Box>
      <PageHeader
        title="Plans & Pricing"
        description={pageDescription}
        sx={{ mb: 3 }}
      />

      {cardProblem && <CardProblemNotice reason={cardProblem} />}

      {(customContract || hasScopedCredits) && (
        <CustomContractAndCreditsCard
          customContract={customContract}
          scopedCredits={scopedCredits}
          compact
        />
      )}

      {data.billing_data_unread === true && (
        <Alert severity="warning" sx={{ mb: 3 }} data-testid="billing-unread">
          Billing data cannot be read at the moment. This is your last known
          plan.
        </Alert>
      )}

      {planSetupNotice}

      <LatePaymentNotice payment={data?.late_payment} />

      {planChangeLocked && (
        <Alert severity="info" sx={{ mb: 3 }}>
          {planChangeLockedReason}
        </Alert>
      )}

      {/* Also with a contract, which hides the line of the current plan. */}
      {planIsEnding && !planChangeLocked && (
        <PendingCancelNotice
          overview={{
            pending_cancel: true,
            cancel_at: data?.cancel_at,
            plan_display_name: statusPlan.display_name,
            is_v2_subscription: true,
          }}
          hasAddons={Boolean(explicitCurrentAddon)}
          action={
            <Button
              color="inherit"
              size="small"
              disabled={reinstateMutation.isPending}
              onClick={handleReinstateAddon}
              sx={{ whiteSpace: "nowrap" }}
            >
              Keep my plan
            </Button>
          }
          sx={{ mb: 3 }}
        />
      )}

      {/* Custom pricing banner + details */}
      {isCustomPricing && (
        <>
          <Alert
            severity="info"
            icon={false}
            sx={{ mb: 3, "& .MuiAlert-message": { width: 1 } }}
          >
            <Stack direction="row" alignItems="center" spacing={2}>
              <Iconify
                icon="solar:stars-minimalistic-linear"
                width={25}
                sx={{ color: "info.main" }}
              />
              <Box>
                <Typography variant="subtitle1" fontWeight={600}>
                  Custom Pricing
                  {customDetails?.platform_fee > 0 && (
                    <Chip
                      label={`${fCurrency(customDetails.per_charge_amount)}/${
                        { 1: "mo", 3: "qtr", 6: "half", 12: "yr" }[
                          customDetails.platform_fee_billing_cycle
                        ] || "mo"
                      }`}
                      size="small"
                      sx={{ ml: 1 }}
                    />
                  )}
                </Typography>
                <Typography variant="body2" color="text.secondary">
                  You&apos;re on a custom pricing plan. Please reach out to
                  FutureAGI support for any queries or changes.
                </Typography>
              </Box>
            </Stack>
          </Alert>

          {/* Custom plan features */}
          {customDetails?.features && (
            <>
              <Typography variant="subtitle1" fontWeight={600} mb={2}>
                Your plan features
              </Typography>
              <Section variant="panel" sx={{ p: 0, mb: 3, overflow: "hidden" }}>
                <Table size="small">
                  <TableBody>
                    {canonicalEntries(customDetails.features)
                      .filter(
                        ([key]) =>
                          !SKIP_FEATURE_PREFIXES.some((p) => key.startsWith(p)),
                      )
                      .filter(
                        ([key, v]) =>
                          FEATURE_LABELS[key] &&
                          (typeof v === "boolean" ||
                            (typeof v === "number" && v !== 0)),
                      )
                      .filter(isNotNamedTwice)
                      .map(([key, v]) => (
                        <TableRow key={key}>
                          <TableCell sx={{ py: 1 }}>
                            <Typography variant="body2">
                              {FEATURE_LABELS[key] || key}
                            </Typography>
                          </TableCell>
                          <TableCell
                            align="right"
                            sx={{ fontVariantNumeric: "tabular-nums", py: 1 }}
                          >
                            {typeof v === "boolean" ? (
                              <Iconify
                                icon={
                                  v
                                    ? "solar:check-linear"
                                    : "solar:close-linear"
                                }
                                width={18}
                                sx={{
                                  color: v ? "success.main" : "error.main",
                                }}
                              />
                            ) : (
                              <Typography variant="body2" fontWeight={600}>
                                {v === -1 ? "Unlimited" : v.toLocaleString()}
                              </Typography>
                            )}
                          </TableCell>
                        </TableRow>
                      ))}
                  </TableBody>
                </Table>
              </Section>
            </>
          )}

          {/* Custom pricing tiers */}
          {customDetails?.pricing &&
            Object.keys(customDetails.pricing).length > 0 && (
              <>
                <Typography variant="subtitle1" fontWeight={600} mb={1}>
                  Your pricing tiers
                </Typography>
                <Typography variant="body2" color="text.secondary" mb={2}>
                  Custom rates negotiated for your organization.
                </Typography>
                <TableContainer
                  component={Paper}
                  variant="outlined"
                  sx={{ borderRadius: 2, mb: 3 }}
                >
                  <Table size="small">
                    <TableHead>
                      <TableRow sx={{ "& th": { py: 2 } }}>
                        <TableCell sx={{ fontWeight: 600 }}>
                          Dimension
                        </TableCell>
                        <TableCell
                          sx={{
                            fontWeight: 600,
                            borderLeft: "1px solid",
                            borderLeftColor: "divider",
                          }}
                        >
                          Tier Range
                        </TableCell>
                        <TableCell
                          sx={{
                            fontWeight: 600,
                            borderLeft: "1px solid",
                            borderLeftColor: "divider",
                          }}
                        >
                          Price per Unit
                        </TableCell>
                      </TableRow>
                    </TableHead>
                    <TableBody>
                      {canonicalEntries(customDetails.pricing)
                        .filter(
                          ([dimKey]) =>
                            !CREDIT_BILLED_DIMENSIONS.has(
                              String(dimKey || "").toLowerCase(),
                            ),
                        )
                        .flatMap(([dimKey, dim]) =>
                          dim.tiers.map((tier, idx) => (
                            <TableRow key={`${dimKey}-${idx}`}>
                              {idx === 0 && (
                                <TableCell
                                  rowSpan={dim.tiers.length}
                                  sx={{ fontWeight: 600, verticalAlign: "top" }}
                                >
                                  {dim.display_name}
                                </TableCell>
                              )}
                              <TableCell
                                sx={{
                                  fontVariantNumeric: "tabular-nums",
                                  borderLeft: "1px solid",
                                  borderLeftColor: "divider",
                                }}
                              >
                                {contractTierRange(tier, dim.display_unit)}
                              </TableCell>
                              <TableCell
                                sx={{
                                  borderLeft: "1px solid",
                                  borderLeftColor: "divider",
                                }}
                              >
                                {formatCatalogUnitPrice(tier.rate)} per{" "}
                                {rateUnit(dimKey, dim)}
                              </TableCell>
                            </TableRow>
                          )),
                        )}
                    </TableBody>
                  </Table>
                </TableContainer>
              </>
            )}
        </>
      )}

      {/* Current plan status */}
      {currentPlan !== "free" &&
        currentPlan !== "developer" &&
        !isCustomPricing &&
        !planChangeLocked &&
        !customContract && (
          <Alert
            severity="success"
            icon={false}
            sx={{ mb: 3, "& .MuiAlert-message": { width: 1 } }}
          >
            <Stack direction="row" alignItems="center" spacing={2}>
              <Iconify
                icon="solar:check-circle-bold"
                width={22}
                sx={{ color: "success.main" }}
              />
              <Box>
                <Typography variant="subtitle2" fontWeight={600}>
                  Current: {statusPlan?.display_name || "Pay-as-you-go"}
                  {statusFeeLabel && (
                    <Chip label={statusFeeLabel} size="small" sx={{ ml: 1 }} />
                  )}
                </Typography>
                {data?.billing_interval && !planIsEnding && (
                  <Typography variant="caption" color="text.secondary">
                    Billed {data.billing_interval}
                    {data?.billing_period_end &&
                      ` \u00b7 Renews ${billingDay(data.billing_period_end) || data.billing_period_end}`}
                  </Typography>
                )}
                {planIsEnding && (
                  <Typography
                    variant="caption"
                    color="warning.main"
                    data-testid="plan-ending-notice"
                  >
                    {`Ends ${planEndDay ? `on ${planEndDay}` : "at the end of the paid period"}. You then move to Developer.`}
                  </Typography>
                )}
              </Box>
            </Stack>
          </Alert>
        )}

      {/* Tiers: Free / PAYG (hidden for custom pricing) */}
      {!isCustomPricing && !planChangeLocked && (
        <Box data-testid="pricing-tiers">
          <Stack
            direction="row"
            justifyContent="space-between"
            alignItems="center"
            mb={1.5}
          >
            <Typography variant="subtitle1" fontWeight={600}>
              Choose your tier
            </Typography>
            {annualLabel && (canBuyNewPlans || (hasV2Tiers && !isOlderPlan)) && (
              <Box data-testid="annual-billing-toggle" textAlign="right">
                <FormControlLabel
                  sx={{ mr: 0 }}
                  control={
                    <Switch
                      checked={isAnnual}
                      onChange={(e) => changeInterval(e.target.checked)}
                    />
                  }
                  label={
                    <Stack direction="row" spacing={1} alignItems="center">
                      <Typography variant="body2" fontWeight={500}>
                        Annual billing
                      </Typography>
                      <Chip
                        label={annualLabel}
                        size="small"
                        color="success"
                        variant="outlined"
                      />
                    </Stack>
                  }
                />
                <Typography
                  variant="caption"
                  color="text.secondary"
                  display="block"
                >
                  {`Billed yearly: ${annualSavings
                    .map((s) => `${s.name} ${fCurrency(s.annualUsd)}/yr`)
                    .join(", ")}. Add-ons stay monthly.`}
                </Typography>
              </Box>
            )}
          </Stack>
          <Stack direction={{ xs: "column", md: "row" }} spacing={2} mb={4}>
            {shownTiers.map((tier) => {
              const isActiveTier = isTierCurrent(tier);
              const catalogPlan = catalogPlans[tier.key] || null;
              // A contract plan (Enterprise) is sold through sales: its
              // contract floor and a Talk to sales link, never an upgrade.
              if (isSalesOnlyPlan(catalogPlan, tier.key)) {
                return (
                  <SalesPlanCard
                    key={tier.key}
                    tier={tier}
                    catalogPlan={catalogPlan}
                    isCurrent={isActiveTier}
                  />
                );
              }
              if (V2_PLAN_KEYS.includes(tier.key)) {
                const yearlyChange =
                  isActiveTier && !isPlanUnread(data)
                    ? yearlyChangeOffer({
                        data,
                        hasYearlyPrice: Number(catalogPlan?.annual_usd) > 0,
                        isAnnual,
                      })
                    : null;
                return (
                  <V2PlanCard
                    key={tier.key}
                    tier={tier}
                    plan={catalogPlan}
                    pricingV2={isOlderPlan ? null : data?.pricing_v2}
                    isCurrent={isActiveTier}
                    yearlyChange={yearlyChange}
                    onPayYearly={setYearlyDialog}
                    // Keep Current plan beside the price that is paid when the
                    // card does not offer to change the billing period.
                    isAnnual={
                      isActiveTier && !yearlyChange?.canChange
                        ? isPaidByTheYear(data)
                        : isAnnual
                    }
                    currentRank={currentPlanRank}
                    onUpgrade={handleUpgrade}
                    isWaiting={arePlansLocked}
                    signupCreditEligible={
                      data?.signup_credit_eligible !== false
                    }
                  />
                );
              }
              return (
                <TierCard
                  key={tier.key}
                  tier={tier}
                  pricingV2={data?.pricing_v2}
                  isCurrent={isActiveTier}
                  isOlderPlan={isOlderPlan}
                  onUpgrade={handleUpgrade}
                  isWaiting={arePlansLocked}
                  signupCreditEligible={data?.signup_credit_eligible !== false}
                />
              );
            })}
          </Stack>
          {canBuyNewPlans && (
            <Box mb={4} data-testid="new-plans">
              <Typography variant="subtitle1" fontWeight={600} mb={0.5}>
                New plans
              </Typography>
              <Typography variant="body2" color="text.secondary" mb={2}>
                A new plan replaces your current one, including its usage rates
                and free allowances. The change applies as soon as you confirm
                it.
              </Typography>
              <Stack direction={{ xs: "column", md: "row" }} spacing={2}>
                {newPlans.map((plan) => (
                  <V2PlanCard
                    key={plan.key}
                    tier={plan}
                    plan={plan}
                    pricingV2={data?.pricing_v2}
                    isAnnual={isAnnual}
                    onUpgrade={handleUpgrade}
                    isWaiting={arePlansLocked}
                    keepsSpendLimit={currentPlan === "payg"}
                  />
                ))}
              </Stack>
            </Box>
          )}
          {newPlans.length > 0 && legacyAddonKey && (
            <Alert
              severity="info"
              sx={{ mb: 4 }}
              data-testid="new-plans-after-addon"
            >
              {`New plans are available: ${joinWithAnd(
                newPlans.map(
                  (plan) =>
                    `${plan.display_name || plan.key} (${fCurrency(plan.monthly_usd)}/mo)`,
                ),
              )}. ${
                data?.pending_cancel === true
                  ? `Your ${currentAddon.display_name} add-on ends ${planEndDay ? `on ${planEndDay}` : "at the end of the billing period"}.`
                  : `To choose one, remove the ${currentAddon.display_name} add-on first. It stays active until the end of the billing period.`
              } You then move to Pay-as-you-go and can choose a new plan here. `}
              <Link
                href={ENTERPRISE_SALES_URL}
                target="_blank"
                rel="noopener noreferrer"
              >
                Talk to sales
              </Link>
            </Alert>
          )}
        </Box>
      )}

      {/* Add-ons: Boost / Scale / Enterprise (hidden for custom pricing unless self-serve addons allowed) */}
      {!isCustomPricing && allowSelfServeAddons && (
        <Stack direction="column" mb={1.5} data-testid="plans-addons">
          <Typography variant="subtitle1" fontWeight={600} mb={2}>
            Add-ons
          </Typography>
          <Stack direction={{ xs: "column", md: "row" }} spacing={2} mb={4}>
            {addons.map((addon) => {
              const planOrder = {
                free: 0,
                developer: 0,
                payg: 1,
                team: 1,
                boost: 2,
                business: 2,
                scale: 3,
                enterprise: 4,
              };
              const isAddonCurrent =
                typeof addon.is_current === "boolean"
                  ? addon.is_current
                  : currentPlan === addon.key;
              const currentRank =
                hasExplicitCurrentFlags &&
                !explicitCurrentAddon &&
                !explicitCurrentTier
                  ? 0
                  : planOrder[currentPlan] || 0;
              const addonRank = planOrder[addon.key] || 0;
              // `currentPlan` names an active add-on before the plan under it.
              const planInForce = explicitCurrentTier?.key || currentPlan;
              const isIncluded =
                !isAddonCurrent &&
                ((Object.hasOwn(planOrder, addon.key) &&
                  Object.hasOwn(planOrder, currentPlan) &&
                  addonRank < currentRank) ||
                  Boolean(
                    addon.features?.included_plans?.includes(planInForce),
                  ));
              return (
                <AddonCard
                  key={addon.key}
                  addon={addon}
                  plans={namedPlans}
                  pricingV2={isOlderPlan ? null : data?.pricing_v2}
                  isCurrent={isAddonCurrent}
                  isIncluded={isIncluded}
                  currentPlan={planInForce}
                  planKey={planKey}
                  pendingCancel={isAddonCurrent && !!data?.pending_cancel}
                  endsWithPlan={isAddonCurrent && planIsEnding}
                  isPlanEnding={planIsEnding}
                  canEdit={canEditAddons}
                  cancelAt={data?.cancel_at}
                  isWaiting={isReadingNewPlan}
                  onAdd={handleAddAddon}
                  onRemove={handleRemoveAddon}
                  onReinstate={handleReinstateAddon}
                />
              );
            })}
          </Stack>
          {packs.length > 0 && (
            <ErrorBoundary fallback={PACKS_NOT_LOADED}>
              <React.Suspense fallback={null}>
                <PackCards packs={packs} plans={namedPlans} />
              </React.Suspense>
            </ErrorBoundary>
          )}
        </Stack>
      )}

      {/* Feature comparison (hidden for custom pricing) */}
      {!isCustomPricing && !planChangeLocked && (
        <>
          <Divider sx={{ my: 3 }} />
          <Typography
            variant="subtitle1"
            fontWeight={600}
            mb={hasV2MatrixPlans(plansData) ? 0.5 : 2}
          >
            Feature comparison
          </Typography>
          {hasV2MatrixPlans(plansData) && (
            <Typography
              variant="body2"
              color="text.secondary"
              mb={2}
              data-testid="v2-included-all-plans-summary"
            >
              {V2_INCLUDED_ALL_PLANS_SUMMARY}
            </Typography>
          )}
          <FeatureMatrix
            plansData={plansData}
            pricingV2={isOlderPlan ? null : data?.pricing_v2}
            isAnnual={isAnnual}
          />
        </>
      )}

      {/* Usage rates remain visible when a sales contract locks plan changes. */}
      {!isCustomPricing && (
        <>
          {/* Usage-based pricing */}
          <Divider sx={{ my: 3 }} />
          <Stack
            direction={{ xs: "column", sm: "row" }}
            justifyContent="space-between"
            alignItems={{ xs: "flex-start", sm: "center" }}
            spacing={1}
            mb={1}
          >
            <Typography variant="subtitle1" fontWeight={600}>
              Usage-based pricing
            </Typography>
            <Button
              variant="outlined"
              size="small"
              onClick={() => setRatesDrawerOpen(true)}
            >
              All usage rates
            </Button>
          </Stack>
          <Typography variant="body2" color="text.secondary" mb={2}>
            {isOlderPlan
              ? "The rates of your current plan."
              : "All plans include free usage allowances. Direct AI Gateway model calls pass through at "}
            {!isOlderPlan && (
              <>
                {gatewayMarkup(data?.pricing)}; RL Environments &amp; Simulate
                bill active sandbox compute + model credits + Evals.
              </>
            )}
            {customContract &&
              " Prices agreed in your contract come before the rates below."}
          </Typography>
          {storageNote && (
            <Typography
              variant="s1"
              component="p"
              color="text.secondary"
              mb={2}
            >
              {storageNote}
            </Typography>
          )}

          {platformRows.length > 0 && (
            <TableContainer
            component={Paper}
            variant="outlined"
            sx={{
              borderRadius: 2,
              mb: 3,
              "& td, & th": { borderBottomStyle: "solid" },
            }}
            data-testid="platform-rate-card-table"
          >
            <Table size="small">
              <TableHead>
                <TableRow sx={{ "& th": { py: 1.5 } }}>
                  <TableCell sx={{ fontWeight: 600 }}>Surface</TableCell>
                  <TableCell sx={{ fontWeight: 600 }}>Rate</TableCell>
                  <TableCell sx={{ fontWeight: 600 }}>
                    Included &amp; Rules
                  </TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {platformRows.map((row) => (
                  <TableRow key={row.key}>
                    <TableCell sx={{ fontWeight: 600 }}>
                      {row.surface}
                    </TableCell>
                    <TableCell sx={{ fontVariantNumeric: "tabular-nums" }}>
                      {row.rate}
                    </TableCell>
                    <TableCell>
                      <Typography variant="body2" color="text.secondary">
                        {row.allowance} · {row.rule}
                      </Typography>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
            </TableContainer>
          )}

          {data?.pricing && platformRows.length === 0 && (
            <UsageRateTable
              meters={rateTable.meters}
              data-testid="usage-rate-table"
            />
          )}
          {rateTable.included.length > 0 && (
            <Typography
              variant="body2"
              color="text.secondary"
              mt={1.5}
              data-testid="included-usage"
            >
              {`Included at no extra charge: ${joinWithAnd(rateTable.included)}.`}
            </Typography>
          )}
        </>
      )}

      {/* Upgrade confirmation dialog with exact proration preview (OME-1622) */}
      <PlanDialog
        open={upgradeDialog.open}
        onClose={closeUpgradeDialog}
        title={`${isLowerPlan ? "Switch" : "Upgrade"} to ${upgradeName}`}
        actionButton={
          planIsEnding
            ? "Switch and keep paying"
            : isLowerPlan
              ? "Confirm switch"
              : "Confirm upgrade"
        }
        color="primary"
        onClickAction={handleUpgradeConfirm}
        isData={canConfirmPreview}
        loading={upgradeMutation.isPending || previewState.loading}
        preTitleIcon={
          isLowerPlan ? "solar:arrow-down-linear" : "solar:arrow-up-linear"
        }
      >
        <DialogContent sx={{ px: 0 }}>
          {planIsEnding && (
            <Alert
              severity="warning"
              sx={{ mb: 1.5 }}
              data-testid="upgrade-takes-back-cancel"
            >
              You cancelled your plan. This change takes the cancellation back,
              and you go on paying for the new plan
              {preview?.next_renewal_date
                ? `, which renews on ${preview.next_renewal_date}`
                : ""}
              .
            </Alert>
          )}
          {previewState.loading ? (
            <Stack spacing={1.5} py={1}>
              <Skeleton variant="rounded" height={48} />
              <Skeleton variant="rounded" height={32} />
            </Stack>
          ) : preview ? (
            <Stack spacing={1.5} py={1} data-testid="upgrade-proration-preview">
              <Box
                sx={{
                  borderRadius: 1,
                  bgcolor: (theme) => alpha(theme.palette.info.main, 0.06),
                  border: (theme) =>
                    `1px solid ${alpha(theme.palette.info.main, 0.16)}`,
                  p: 1.5,
                }}
              >
                <Stack
                  direction="row"
                  justifyContent="space-between"
                  alignItems="baseline"
                >
                  <Typography variant="body2" color="text.secondary">
                    {/estimate/.test(preview.preview_source || "")
                      ? "Estimated charge today"
                      : "Charged today"}
                    {preview.prorated ? " (prorated)" : ""}
                  </Typography>
                  <Typography
                    variant="h6"
                    fontWeight={600}
                    sx={{ fontVariantNumeric: "tabular-nums" }}
                  >
                    {formatUsdCents(preview.estimated_charge_today_usd)}
                  </Typography>
                </Stack>
                {Boolean(
                  preview.unused_plan_usd || preview.other_today_usd,
                ) && (
                  <Box data-testid="upgrade-charge-parts">
                    <ChargePart
                      label={`${preview.target_plan_display_name} for the rest of this period`}
                      amount={formatUsdCents(preview.new_plan_today_usd)}
                    />
                    {preview.unused_plan_usd > 0 && (
                      <ChargePart
                        label={`Unused time on ${preview.current_plan_display_name}`}
                        amount={`-${formatUsdCents(preview.unused_plan_usd)}`}
                      />
                    )}
                    {Boolean(preview.other_today_usd) && (
                      <ChargePart
                        label="Earlier changes, account credit, discounts and tax"
                        amount={formatUsdCents(preview.other_today_usd)}
                      />
                    )}
                  </Box>
                )}
                <Stack
                  direction="row"
                  justifyContent="space-between"
                  alignItems="baseline"
                  mt={0.5}
                >
                  <Typography variant="caption" color="text.secondary">
                    Next renewal
                    {preview.next_renewal_date
                      ? ` (${preview.next_renewal_date})`
                      : ""}
                  </Typography>
                  <Typography
                    variant="caption"
                    fontWeight={600}
                    sx={{ fontVariantNumeric: "tabular-nums" }}
                  >
                    {fCurrency(preview.recurring_usd)}
                    {preview.billing_interval === "annual" ? "/yr" : "/mo"}
                  </Typography>
                </Stack>
                {preview.proration_note && (
                  <Typography
                    variant="caption"
                    color="text.secondary"
                    display="block"
                    mt={1}
                  >
                    {preview.proration_note}
                  </Typography>
                )}
              </Box>
              {preview.service_period_start && preview.service_period_end && (
                <Typography variant="caption" color="text.secondary">
                  Current billing period: {preview.service_period_start} to{" "}
                  {preview.service_period_end}
                </Typography>
              )}
              {/* Usage of the old plan that is still to be charged. */}
              {preview.earlier_usage?.note && (
                <Alert severity="info" data-testid="upgrade-earlier-usage">
                  {preview.earlier_usage.note}
                </Alert>
              )}
              {Array.isArray(preview.removed_addons) &&
                preview.removed_addons.length > 0 && (
                  <Alert
                    severity="warning"
                    data-testid="upgrade-removed-addons"
                  >
                    {preview.removed_addons.map((addon) => (
                      <Typography
                        key={addon.addon || addon.display_name}
                        variant="caption"
                        display="block"
                      >
                        {addon.display_name} removed
                        {addon.effective_date
                          ? ` effective ${addon.effective_date}`
                          : ""}
                        {addon.reason ? ` (${addon.reason})` : ""}
                      </Typography>
                    ))}
                  </Alert>
                )}
              {packEndNotice}
              {changesWithPlan.length > 0 && (
                <Box data-testid="upgrade-lost-features">
                  <Typography
                    variant="caption"
                    fontWeight={600}
                    display="block"
                  >
                    Features changing
                    {preview.effective_date
                      ? ` effective ${preview.effective_date}`
                      : ""}
                    :
                  </Typography>
                  {changesWithPlan.map((item) => (
                    <Typography
                      key={item}
                      variant="caption"
                      color="text.secondary"
                      display="block"
                    >
                      • {item}
                    </Typography>
                  ))}
                </Box>
              )}
            </Stack>
          ) : (
            <Alert severity="info" sx={{ my: 1 }}>
              {previewState.error || CHARGED_ON_CONFIRM_IF_SAVED}
            </Alert>
          )}
          {!isLowerPlan && <InvoiceDetailsHint />}
        </DialogContent>
      </PlanDialog>

      {yearlyDialog && (
        <YearlyChangeDialog
          planKey={yearlyDialog.planKey}
          planName={yearlyDialog.planName}
          onClose={() => setYearlyDialog(null)}
        />
      )}

      {/* All usage rates drawer (OME-1838) */}
      <SideDrawer
        size="md"
        open={ratesDrawerOpen}
        onClose={() => setRatesDrawerOpen(false)}
        PaperProps={{ sx: { p: 3 } }}
      >
        <Stack
          direction="row"
          justifyContent="space-between"
          alignItems="center"
          mb={2}
        >
          <Box>
            <Typography variant="h6" fontWeight={600}>
              All usage rates
            </Typography>
            <Typography variant="caption" color="text.secondary">
              {hasCentCredits(data?.pricing) ? "" : "1 credit = $1 USD · "}AI
              Gateway direct calls are {gatewayMarkup(data?.pricing)} · RL
              Environments &amp; Simulate bill active sandbox compute + model
              credits + Evals.
            </Typography>
          </Box>
          <IconButton
            aria-label="Close usage rates"
            onClick={() => setRatesDrawerOpen(false)}
          >
            <Iconify icon="solar:close-linear" width={18} />
          </IconButton>
        </Stack>
        <UsageRateTable
          meters={buildCatalogUsageRateRows(shownPricing(data), rateOptions)}
          data-testid="usage-rates-drawer-body"
        />
      </SideDrawer>

      {/* Add / Remove add-on confirmation dialog */}
      <PlanDialog
        open={addonDialog.open}
        onClose={closeDialog}
        title={
          addonDialog.action === "add"
            ? `Add ${dialogAddon?.display_name || ""} Add-on`
            : `Remove ${dialogAddon?.display_name || ""}?`
        }
        actionButton={
          addonDialog.action === "add"
            ? `Add for ${fCurrency(dialogAddon?.platform_fee_monthly || 0)}/mo`
            : "Remove"
        }
        actionDescribedBy={isAddingSecurityPack ? ADDON_CHARGE_ID : undefined}
        color={addonDialog.action === "remove" ? "error" : "primary"}
        onClickAction={handleDialogConfirm}
        isData={addonDialog.action === "add" ? canConfirmAddon : true}
        loading={
          isDialogLoading ||
          (addonDialog.action === "add" && previewState.loading)
        }
        preTitleIcon={
          ADDON_ICONS[addonDialog.plan] ||
          (addonDialog.action === "add"
            ? "solar:add-circle-linear"
            : "solar:danger-circle-linear")
        }
      >
        <DialogContent sx={{ px: 0 }}>
          {addonDialog.action === "add" && (
            <>
              {isAddingSecurityPack ? (
                <Box my={2}>
                  <ExactChargeSummary
                    id={ADDON_CHARGE_ID}
                    charge={securityPackCharge.charge}
                    isChanged={securityPackCharge.isChanged}
                    isLoading={securityPackCharge.isLoading}
                    problem={securityPackCharge.problem}
                    notice={chargeNotice}
                    onAskAgain={securityPackCharge.askAgain}
                    onShowChanged={securityPackCharge.showChanged}
                    every="month"
                  />
                </Box>
              ) : (
                <Alert
                  severity="info"
                  data-testid="addon-preview-fallback"
                  sx={{ my: 2 }}
                >
                  {isWarmPoolAddonKey(addonDialog.plan) &&
                  Number(dialogAddon?.platform_fee_monthly) > 0
                    ? poolCharge(dialogAddon.platform_fee_monthly)
                    : CHARGED_ON_CONFIRM}
                </Alert>
              )}
            </>
          )}
          {addonDialog.action === "remove" && (
            <Box
              data-testid="addon-remove-timing-notice"
              sx={{
                borderRadius: "4px",
                bgcolor: (theme) => alpha(theme.palette.warning.main, 0.06),
                border: (theme) =>
                  `1px solid ${alpha(theme.palette.warning.main, 0.12)}`,
                p: 1,
                my: 2,
              }}
            >
              <Typography
                typography="s2_1"
                color="text.secondary"
                fontWeight={"500"}
              >
                {addonDialog.plan === "security_pack" ? (
                  <SecurityPackEnds
                    addon={dialogAddon}
                    pricingV2={data?.pricing_v2}
                    staying={rightsThatStay}
                  />
                ) : (
                  isWarmPoolAddonKey(addonDialog.plan)
                    ? "The reserved sandboxes are removed immediately. Unused time is credited on your next invoice."
                    : `Your add-on will remain active until the end of the current billing period${
                        LEGACY_ADDON_KEYS.includes(addonDialog.plan)
                          ? ". You then move to Pay-as-you-go and can switch to Developer or a new plan from there."
                          : ""
                      }`
                )}
              </Typography>
            </Box>
          )}
          {addonDialog.action === "remove" &&
            addonDialog.plan === "security_pack" &&
            !rightsThatStay.includes("saml_sso") && <SingleSignOnNotice />}
          {addonDialog.action === "add" &&
            addonDialog.plan === "security_pack" && (
              <Typography
                variant="body2"
                color="text.secondary"
                data-testid="security-pack-contents"
              >
                <SecurityPackContents
                  addon={dialogAddon}
                  pricingV2={data?.pricing_v2}
                />
              </Typography>
            )}
          {limitWithAddon !== null && (
            <Typography
              variant="body2"
              color="text.secondary"
              mt={1}
              data-testid="addon-spend-limit-change"
            >
              {`This also ${limitWithAddon > data.hard_cap_usd ? "raises" : "lowers"} your monthly spend limit from ${fCurrency(data.hard_cap_usd)} to ${fCurrency(limitWithAddon)}. You can change it on the Billing page.`}
            </Typography>
          )}
          {/* V2 add-ons describe themselves above; the generic list would
              only show raw catalog keys or contradict "immediately". */}
          {dialogAddon && !V2_ADDON_KEYS.includes(dialogAddon.key) && (
            <BooleanFeatureList
              features={dialogAddon.features}
              isRemove={addonDialog.action === "remove"}
            />
          )}
        </DialogContent>
      </PlanDialog>

      <ConfirmDowngrade
        open={downgradeOpen}
        onClose={closeDowngradeDialog}
        // Not before: the title and the text would change while it closes.
        onExited={clearDowngradePreview}
        onConfirm={handleDowngradeConfirm}
        isLoading={removeMutation.isPending || downgradeMutation.isPending}
        preview={preview}
        previewLoading={previewState.loading}
        previewError={previewState.error}
        previewUnavailable={previewState.unavailable}
        removedAddonsNotice={packEndNotice}
      />
    </Box>
  );
}
