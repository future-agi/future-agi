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

import PageHeader from "src/components/page-header";
import React, { useState, useCallback, useEffect, useRef } from "react";
import PropTypes from "prop-types";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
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
  Drawer,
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
  Tooltip,
} from "@mui/material";
import Section from "src/components/section";
import Iconify from "src/components/iconify";
import CustomDialog from "src/sections/develop-detail/Common/CustomDialog/CustomDialog";
import ConfirmDowngrade from "src/pages/dashboard/settings/ConfirmDowngrade";

import { enqueueSnackbar } from "notistack";
import axios, { endpoints } from "src/utils/axios";
import { fCurrency } from "src/utils/format-number";
import { canonicalEntries } from "src/utils/utils";
import CustomContractAndCreditsCard from "src/sections/settings/BillingV2/CustomContractAndCreditsCard";
import { useCustomBillingSummary } from "src/sections/settings/BillingV2/useCustomBillingSummary";
import { getBillingV2Endpoint } from "src/sections/settings/BillingV2/retentionConstants";
import AddonSpendLimitWarning from "./AddonSpendLimitWarning";
import {
  FEATURE_LABELS,
  ADDON_ICONS,
  ADDON_DESCRIPTIONS,
  PLATFORM_RATE_CARD_ROWS,
  getFeatureGroups,
  PLAN_ALIAS_MAP,
  SKIP_FEATURE_PREFIXES,
} from "./constants";

function formatCompact(n) {
  if (n == null) return "—";
  if (n >= 1_000_000_000) return `${+(n / 1_000_000_000).toPrecision(3)}B`;
  if (n >= 1_000_000) return `${+(n / 1_000_000).toPrecision(3)}M`;
  if (n >= 10_000) return `${+(n / 1_000).toPrecision(3)}K`;
  return n.toLocaleString();
}

// Storage is metered on the data ingested each month, so its rate reads per GB/mo.
function rateUnit(dimKey, pricing) {
  const unit = pricing.display_unit || dimKey;
  return dimKey === "storage" ? `${unit}/mo` : unit;
}

function storageBillingNote(storage) {
  const included = storage?.tiers?.find(
    (tier) => tier.price_per_unit === 0 && tier.up_to,
  );
  const paid = storage?.tiers?.find((tier) => tier.price_per_unit > 0);
  if (!included || !paid) return null;
  const unit = storage.display_unit || "GB";
  return `Storage is billed monthly on the data ingested. The first ${formatCompact(included.up_to)} ${unit} each month are included; above that, tiered rates start at ${fCurrency(paid.price_per_unit, true)} per ${unit}.`;
}

// Constants imported from ./constants.js

// ── Tier Card (Free / PAYG) ────────────────────────────────────────────────

function TierCard({
  tier,
  isCurrent,
  onUpgrade,
  signupCreditEligible = true,
}) {
  const isFree = tier.key === "free" || tier.key === "developer";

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
          ? signupCreditEligible === false
            ? "Get started with core observability, evaluations, and dashboards. Additional organization — one-time sign-up credits apply to your first organization only."
            : "Get started with $10 sign-up + $10 card-verified credits across all platform usage in one credit wallet. Usage capped at free tier limits."
          : "Everything in Free, with no usage caps. Pay only for what you use beyond the free allowance."}
      </Typography>

      {!isCurrent && (
        <Button
          variant={isFree ? "outlined" : "contained"}
          fullWidth
          onClick={() => onUpgrade(tier.key)}
        >
          {isFree ? "Switch to Developer" : "Upgrade to PAYG"}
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
  onUpgrade: PropTypes.func.isRequired,
  signupCreditEligible: PropTypes.bool,
};

// ── Add-on Card (Boost / Scale / Enterprise) ───────────────────────────────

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
  isCurrent,
  isIncluded,
  isAnnual,
  currentPlan,
  pendingCancel,
  cancelAt,
  onAdd,
  onRemove,
  onReinstate,
}) {
  const iconName = ADDON_ICONS[addon.key] || "solar:star-bold";
  const monthlyFee = addon.platform_fee_monthly;
  const annualFee = monthlyFee * 12 * 0.8; // 20% discount for annual
  const displayFee = isAnnual ? annualFee / 12 : monthlyFee;
  const canPurchase = ADDON_ELIGIBLE_PLANS.includes(currentPlan);
  const disabledReason =
    currentPlan === "custom"
      ? "Custom plans manage add-ons separately — contact support."
      : "Upgrade to Pay-as-you-go to enable add-ons.";

  return (
    <Section
      variant="panel"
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
          label={pendingCancel ? "Cancelling" : "Active"}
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
          <Iconify icon={iconName} width={20} sx={{ color: "primary.main" }} />
        </Box>
        <Box>
          <Typography variant="subtitle1" fontWeight={600}>
            {addon.display_name}
          </Typography>
          <Stack direction="row" alignItems="baseline" spacing={0.5}>
            <Typography variant="h5" fontWeight={600}>
              {fCurrency(displayFee)}
            </Typography>
            <Typography variant="caption" color="text.secondary">
              /mo {isAnnual && "(billed annually)"}
            </Typography>
          </Stack>
        </Box>
      </Stack>

      {ADDON_DESCRIPTIONS[addon.key] && (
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
          {ADDON_DESCRIPTIONS[addon.key].map((item) => (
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
          pendingCancel ? (
            <Stack spacing={1}>
              <Typography variant="caption" color="warning.main">
                {cancelAt
                  ? `Inactive on ${new Date(cancelAt).toLocaleDateString()}`
                  : "Scheduled to cancel at period end"}
              </Typography>
              <Button
                variant="outlined"
                color="primary"
                size="small"
                fullWidth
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
              onClick={() => onRemove(addon.key)}
            >
              Remove add-on
            </Button>
          )
        ) : isIncluded ? (
          <Button variant="outlined" size="small" fullWidth disabled>
            Included in your plan
          </Button>
        ) : !canPurchase ? (
          <Tooltip title={disabledReason}>
            <span>
              <Button
                variant="contained"
                color="primary"
                size="small"
                fullWidth
                disabled
              >
                Add {addon.display_name}
              </Button>
            </span>
          </Tooltip>
        ) : (
          <Button
            variant="contained"
            color="primary"
            size="small"
            fullWidth
            onClick={() => onAdd(addon.key)}
          >
            Add {addon.display_name}
          </Button>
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
  }).isRequired,
  isCurrent: PropTypes.bool,
  isIncluded: PropTypes.bool,
  isAnnual: PropTypes.bool,
  currentPlan: PropTypes.string,
  pendingCancel: PropTypes.bool,
  cancelAt: PropTypes.string,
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
      if (typeof v === "boolean") return v === true;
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
              width={16}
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

function formatNumericEntitlement(val) {
  if (val == null) return "—";
  if (val === -1) return "Unlimited";
  if (val === 0) return "—";
  return formatCompact(val);
}

const V2_MATRIX_PLAN_ORDER = ["developer", "team", "business", "enterprise"];
const V2_EXCLUSIVE_PLAN_KEYS = ["developer", "team", "business"];
const LEGACY_MATRIX_PLAN_ORDER = ["free", "payg", "boost", "scale", "enterprise"];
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

export function resolveMatrixPlans(plansData) {
  const hasV2 = V2_EXCLUSIVE_PLAN_KEYS.some((key) => Boolean(plansData?.[key]));
  if (hasV2) {
    const keys = V2_MATRIX_PLAN_ORDER.filter((key) => Boolean(plansData?.[key]));
    return keys.map((key) => {
      const cfg = plansData[key] || {};
      const name = cfg.display_name || V2_MATRIX_PLAN_LABELS[key] || key;
      const monthly = cfg.platform_fee_monthly;
      const priceHint =
        typeof monthly === "number" && monthly > 0
          ? ` (${fCurrency(monthly)}/mo)`
          : key === "developer"
            ? " ($0/mo)"
            : "";
      return { key, label: `${name}${priceHint}` };
    });
  }
  return LEGACY_MATRIX_PLAN_ORDER.map((key) => ({
    key,
    label: LEGACY_MATRIX_PLAN_LABELS[key] || key,
  }));
}

const HIDDEN_CUSTOMER_CATALOG_DIMENSIONS = new Set([
  "rl_environment_model_usd",
]);

const STATIC_RATE_ROW_DIMENSION_COVERAGE = {
  sandboxes_deployments: [
    "sandbox_vcpu_hours",
    "sandbox_ram_gib_hours",
    "deployment_vcpu_hours",
    "deployment_ram_gib_hours",
  ],
  ai_gateway_direct: ["model_passthrough_usd"],
  voice_simulation: ["voice_sim_minutes"],
  evals: ["eval_code_checks", "eval_judge_runs"],
};

export function formatCatalogUnitPrice(price) {
  const num = Number(price);
  if (!Number.isFinite(num)) return "$0.00";
  if (num === 0) return "$0.00";
  const sign = num < 0 ? "-" : "";
  const abs = Math.abs(num);
  // Preserve sub-cent and sub-microcent precision (e.g. $0.048, $0.0000004,
  // $0.0000015) without rounding small catalog rates to $0.00 or overstating them.
  let fixed;
  if (abs >= 1) {
    fixed = abs.toFixed(2);
  } else {
    const precision = abs < 1e-8 ? 10 : 8;
    fixed = abs.toFixed(precision).replace(/0+$/, "");
  }
  const parts = fixed.split(".");
  if (parts.length === 1 || !parts[1]) {
    return `${sign}$${parts[0]}.00`;
  }
  const decimals = parts[1].length < 2 ? parts[1].padEnd(2, "0") : parts[1];
  return `${sign}$${parts[0]}.${decimals}`;
}

export function buildCatalogUsageRateRows(pricing) {
  if (!pricing || typeof pricing !== "object") {
    return PLATFORM_RATE_CARD_ROWS;
  }
  const catalogRows = [];
  const presentDimKeys = new Set();
  for (const [dimKey, dim] of canonicalEntries(pricing)) {
    const keyLower = String(dimKey || "").toLowerCase();
    const nameLower = String(dim?.display_name || "").toLowerCase();
    if (
      keyLower.includes("seat") ||
      nameLower.includes("seat fee") ||
      HIDDEN_CUSTOMER_CATALOG_DIMENSIONS.has(keyLower)
    ) {
      continue;
    }
    const tiers = Array.isArray(dim?.tiers) ? dim.tiers : [];
    const paidTiers = tiers.filter((t) => Number(t?.price_per_unit || 0) > 0);
    if (paidTiers.length === 0) {
      continue;
    }
    presentDimKeys.add(keyLower);
    const unit = dim?.display_unit || "unit";
    const firstPaid = paidTiers[0];
    const lowestPaidPrice = Math.min(
      ...paidTiers.map((t) => Number(t?.price_per_unit || 0)),
    );
    const freeTier = tiers.find((t) => Number(t?.price_per_unit || 0) === 0);
    const freeAllowance = Number(dim?.free_allowance || 0);
    const formattedUnitPrice = formatCatalogUnitPrice(
      paidTiers.length === 1 ? firstPaid.price_per_unit : lowestPaidPrice,
    );
    const rateLabel =
      paidTiers.length === 1
        ? `${formattedUnitPrice} / ${unit}`
        : `From ${formattedUnitPrice} / ${unit}`;
    let allowanceLabel = "Metered per unit";
    if (freeTier?.up_to) {
      allowanceLabel = `First ${formatCompact(freeTier.up_to)} ${unit} free`;
    } else if (freeAllowance > 0) {
      allowanceLabel = dim?.free_pool
        ? `First ${formatCompact(freeAllowance)} ${unit} free (shared pool)`
        : `First ${formatCompact(freeAllowance)} ${unit} free`;
    }
    catalogRows.push({
      key: `catalog-${dimKey}`,
      dimensionKey: keyLower,
      surface: dim?.display_name || dimKey,
      rate: rateLabel,
      allowance: allowanceLabel,
      rule:
        paidTiers.length > 1
          ? `${paidTiers.length} volume tiers from pricing catalog`
          : "Live rate from pricing catalog",
    });
  }
  if (catalogRows.length === 0) {
    return PLATFORM_RATE_CARD_ROWS;
  }
  const coveredSurfaces = new Set(
    catalogRows.map((r) => String(r.surface || "").toLowerCase()),
  );
  const supplement = PLATFORM_RATE_CARD_ROWS.filter((row) => {
    const surfaceCovered = coveredSurfaces.has(
      String(row.surface || "").toLowerCase(),
    );
    const dims = STATIC_RATE_ROW_DIMENSION_COVERAGE[row.key] || [];
    const dimCovered = dims.some((d) => presentDimKeys.has(d));
    return !surfaceCovered && !dimCovered;
  });
  return [...catalogRows, ...supplement];
}

function FeatureMatrix({ plansData }) {
  const planColumns = resolveMatrixPlans(plansData);
  const plans = planColumns.map((col) => col.key);
  const planLabels = Object.fromEntries(
    planColumns.map((col) => [col.key, col.label]),
  );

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
          {FEATURE_GROUPS.map((group) => (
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
              {group.features.map((feat) => (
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
                            width={20}
                            sx={{ color: "success.main" }}
                          />
                        </TableCell>
                      );
                    }

                    if (feat.type === "bool") {
                      return (
                        <TableCell key={p} align="center">
                          {val ? (
                            <Iconify
                              icon="solar:check-linear"
                              width={20}
                              sx={{ color: "success.main" }}
                            />
                          ) : (
                            <Iconify
                              icon="solar:close-linear"
                              width={16}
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
          ))}
        </TableBody>
      </Table>
    </TableContainer>
  );
}

FeatureMatrix.propTypes = {
  plansData: PropTypes.object,
};

// ── Main Page ──────────────────────────────────────────────────────────────

export default function PricingPage() {
  const [isAnnual, setIsAnnual] = useState(false);
  const [addonDialog, setAddonDialog] = useState({
    open: false,
    plan: null,
    action: null,
  });
  const [upgradeDialog, setUpgradeDialog] = useState({
    open: false,
    plan: null,
  });
  const [ratesDrawerOpen, setRatesDrawerOpen] = useState(false);
  const [previewState, setPreviewState] = useState({
    loading: false,
    data: null,
    error: null,
    unavailable: false,
  });
  const [downgradeOpen, setDowngradeOpen] = useState(false);
  const previewRequestIdRef = useRef(0);
  const previewAbortRef = useRef(null);

  const resetPreviewState = useCallback(() => {
    previewRequestIdRef.current += 1;
    if (previewAbortRef.current) {
      previewAbortRef.current.abort();
      previewAbortRef.current = null;
    }
    setPreviewState({
      loading: false,
      data: null,
      error: null,
      unavailable: false,
    });
  }, []);

  useEffect(
    () => () => {
      previewRequestIdRef.current += 1;
      if (previewAbortRef.current) {
        previewAbortRef.current.abort();
        previewAbortRef.current = null;
      }
    },
    [],
  );

  const fetchPlanPreview = useCallback(
    async (targetPlan, interval) => {
      const requestId = ++previewRequestIdRef.current;
      if (previewAbortRef.current) {
        previewAbortRef.current.abort();
      }
      const controller = new AbortController();
      previewAbortRef.current = controller;
      const previewEndpoint = getBillingV2Endpoint("planPreview");
      setPreviewState({
        loading: true,
        data: null,
        error: null,
        unavailable: false,
      });
      try {
        const res = await axios.post(
          previewEndpoint,
          {
            plan: targetPlan,
            billing_interval: interval,
          },
          { signal: controller.signal },
        );
        if (
          requestId !== previewRequestIdRef.current ||
          controller.signal.aborted
        ) {
          return;
        }
        setPreviewState({
          loading: false,
          data: res?.data?.result ?? null,
          error: null,
          unavailable: false,
        });
      } catch (err) {
        if (
          requestId !== previewRequestIdRef.current ||
          controller.signal.aborted ||
          err?.code === "ERR_CANCELED" ||
          err?.transportCode === "ERR_CANCELED" ||
          err?.name === "CanceledError" ||
          err?.name === "AbortError"
        ) {
          return;
        }
        const rawStatus =
          err?.statusCode ?? err?.response?.status ?? err?.status;
        const status = typeof rawStatus === "number" ? rawStatus : null;
        if (status === 404 || status === 501) {
          setPreviewState({
            loading: false,
            data: null,
            error: null,
            unavailable: true,
          });
          return;
        }
        const rawError =
          err?.result ||
          err?.response?.data?.result ||
          err?.detail ||
          err?.message;
        setPreviewState({
          loading: false,
          data: null,
          error:
            typeof rawError === "string" && rawError.trim()
              ? rawError
              : "Could not calculate proration preview.",
          unavailable: false,
        });
      }
    },
    [],
  );
  const queryClient = useQueryClient();

  // Handle Stripe Checkout redirect (upgrade=success&session_id=...)
  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const upgrade = params.get("upgrade");
    const sessionId = params.get("session_id");
    let cancelled = false;
    let pollTimer = null;

    const MAX_PENDING_POLL_ATTEMPTS = 15;
    const PENDING_POLL_INTERVAL_MS = 2000;

    const pollUntilTeamActive = async (attempt = 0) => {
      if (cancelled) return;
      try {
        const pollRes = await axios.get(endpoints.settings.v2.plansAndAddons);
        if (cancelled) return;
        const planData = pollRes?.data?.result ?? pollRes?.data;
        const v2Plan = String(planData?.plan_v2 || "").toLowerCase();
        if (v2Plan === "team") {
          queryClient.setQueryData(PLANS_QUERY_KEY, planData);
          queryClient.invalidateQueries({ queryKey: PLANS_QUERY_KEY });
          queryClient.invalidateQueries({ queryKey: ["v2-billing-overview"] });
          queryClient.invalidateQueries({ queryKey: ["v2-usage-overview"] });
          enqueueSnackbar("Plan upgraded successfully!", {
            variant: "success",
          });
          return;
        }
      } catch {
        // Keep polling while Stripe webhook finalizes activation
      }
      if (!cancelled && attempt + 1 < MAX_PENDING_POLL_ATTEMPTS) {
        pollTimer = setTimeout(
          () => pollUntilTeamActive(attempt + 1),
          PENDING_POLL_INTERVAL_MS,
        );
      }
    };

    if (upgrade === "success" && sessionId) {
      axios
        .put(endpoints.settings.v2.upgradeToPayg, { session_id: sessionId })
        .then((res) => {
          if (cancelled) return;
          const result = res?.data?.result;
          if (res?.status === 202 || result?.status === "pending") {
            enqueueSnackbar(
              result?.message ||
                "Plan upgrade is activating — refreshing your plan status.",
              { variant: "info" },
            );
            queryClient.invalidateQueries({ queryKey: PLANS_QUERY_KEY });
            queryClient.invalidateQueries({ queryKey: ["v2-billing-overview"] });
            pollTimer = setTimeout(
              () => pollUntilTeamActive(0),
              PENDING_POLL_INTERVAL_MS,
            );
            return;
          }
          enqueueSnackbar("Plan upgraded successfully!", { variant: "success" });
          queryClient.invalidateQueries({ queryKey: PLANS_QUERY_KEY });
          queryClient.invalidateQueries({ queryKey: ["v2-billing-overview"] });
          queryClient.invalidateQueries({ queryKey: ["v2-usage-overview"] });
        })
        .catch((err) => {
          if (cancelled) return;
          enqueueSnackbar(
            err?.response?.data?.result || "Failed to confirm upgrade",
            { variant: "error" },
          );
        })
        .finally(() => {
          // Clean URL params
          window.history.replaceState({}, "", window.location.pathname);
        });
    } else if (upgrade === "cancelled") {
      enqueueSnackbar("Upgrade cancelled", { variant: "info" });
      window.history.replaceState({}, "", window.location.pathname);
    }

    return () => {
      cancelled = true;
      if (pollTimer) {
        clearTimeout(pollTimer);
      }
    };
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const { data, isLoading } = usePlansAndAddons();

  const needsSpendLimitFallback = Boolean(
    addonDialog.open &&
      addonDialog.action === "add" &&
      data?.hard_cap_usd == null &&
      data?.billing_settings?.hard_cap_usd == null,
  );
  const { data: spendLimitFallback } = useQuery({
    queryKey: ["v2-spend-limit-addon-dialog"],
    queryFn: async () => {
      const url = getBillingV2Endpoint("spendLimit");
      if (!url) return null;
      try {
        const res = await axios.get(url);
        return res?.data?.result ?? res?.data ?? null;
      } catch {
        return null;
      }
    },
    enabled: needsSpendLimitFallback,
    retry: false,
    staleTime: 30_000,
  });

  const closeDialog = () => {
    setAddonDialog({ open: false, plan: null, action: null });
    resetPreviewState();
  };

  const upgradeMutation = useMutation({
    mutationFn: async ({ plan, billingInterval }) => {
      const normalizedPlan =
        PLAN_ALIAS_MAP[String(plan || "").toLowerCase()] || plan || "team";
      const payload = {
        plan: normalizedPlan === "developer" ? "team" : normalizedPlan,
        billing_interval: billingInterval || (isAnnual ? "annual" : "monthly"),
      };
      const res = await axios.post(endpoints.settings.v2.upgradeToPayg, payload);
      const result = res.data?.result;
      if (result?.checkout_url) {
        // Redirect to Stripe Checkout when no default payment method is on file
        window.location.href = result.checkout_url;
        return result;
      }
      return result;
    },
    onSuccess: (result) => {
      if (result?.checkout_url) return;
      enqueueSnackbar("Plan updated successfully!", { variant: "success" });
      queryClient.invalidateQueries({ queryKey: PLANS_QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ["v2-billing-overview"] });
      queryClient.invalidateQueries({ queryKey: ["v2-usage-overview"] });
      closeUpgradeDialog();
    },
    onError: (err) =>
      enqueueSnackbar(
        err?.response?.data?.result || err?.message || "Upgrade failed",
        { variant: "error" },
      ),
  });

  const addonMutation = useMutation({
    mutationFn: (plan) => axios.post(endpoints.settings.v2.addAddon, { plan }),
    onSuccess: (res) => {
      const result = res.data?.result;
      enqueueSnackbar(`${result?.plan || "Add-on"} add-on activated!`, {
        variant: "success",
      });
      if (result?.hard_cap_warning?.message) {
        enqueueSnackbar(result.hard_cap_warning.message, {
          variant: "warning",
        });
      }
      queryClient.invalidateQueries({ queryKey: PLANS_QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ["v2-billing-overview"] });
      queryClient.invalidateQueries({ queryKey: ["v2-usage-overview"] });
      closeDialog();
    },
    onError: () => {
      enqueueSnackbar("Failed to add add-on", { variant: "error" });
      closeDialog();
    },
  });

  const removeMutation = useMutation({
    mutationFn: (plan) =>
      axios.post(endpoints.settings.v2.removeAddon, { plan }),
    onSuccess: () => {
      enqueueSnackbar("Add-on will be removed at end of billing period", {
        variant: "info",
      });
      queryClient.invalidateQueries({ queryKey: PLANS_QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ["v2-billing-overview"] });
      queryClient.invalidateQueries({ queryKey: ["v2-usage-overview"] });
      closeDialog();
    },
    onError: () => {
      enqueueSnackbar("Failed to remove add-on", { variant: "error" });
      closeDialog();
    },
  });

  const reinstateMutation = useMutation({
    mutationFn: () => axios.put(endpoints.settings.v2.reinstateAddon),
    onSuccess: () => {
      enqueueSnackbar("Add-on reinstated. Your plan stays active.", {
        variant: "success",
      });
      queryClient.invalidateQueries({ queryKey: PLANS_QUERY_KEY });
      queryClient.invalidateQueries({ queryKey: ["v2-billing-overview"] });
      queryClient.invalidateQueries({ queryKey: ["v2-usage-overview"] });
    },
    onError: (err) =>
      enqueueSnackbar(
        err?.response?.data?.result || "Failed to reinstate add-on",
        { variant: "error" },
      ),
  });

  const downgradeMutation = useMutation({
    mutationFn: () => axios.post(endpoints.settings.v2.downgradeToFree, {}),
    onSuccess: () => {
      enqueueSnackbar("Downgraded to Developer plan", { variant: "success" });
      queryClient.invalidateQueries({ queryKey: PLANS_QUERY_KEY });
    },
    onError: (err) =>
      enqueueSnackbar(err?.response?.data?.result || "Downgrade failed", {
        variant: "error",
      }),
  });

  const handleUpgrade = (plan) => {
    if (plan === "free" || plan === "developer") {
      setDowngradeOpen(true);
      fetchPlanPreview("developer", "monthly");
      return;
    }
    setUpgradeDialog({ open: true, plan });
    fetchPlanPreview(plan, isAnnual ? "annual" : "monthly");
  };

  const closeUpgradeDialog = () => {
    setUpgradeDialog({ open: false, plan: null });
    resetPreviewState();
  };

  const canConfirmPreview =
    !previewState.loading &&
    !previewState.error &&
    (Boolean(previewState.data) || previewState.unavailable);

  const handleUpgradeConfirm = () => {
    if (!canConfirmPreview) return;
    upgradeMutation.mutate({
      plan: upgradeDialog.plan,
      billingInterval: isAnnual ? "annual" : "monthly",
    });
  };

  const handleDowngradeConfirm = () => {
    if (!canConfirmPreview) return;
    if (currentPlan !== "free" && currentPlan !== "payg") {
      removeMutation.mutate(currentPlan);
    } else if (currentPlan === "payg") {
      downgradeMutation.mutate();
    }
    setDowngradeOpen(false);
    resetPreviewState();
  };

  const handleAddAddon = useCallback(
    (plan) => {
      setAddonDialog({ open: true, plan, action: "add" });
      fetchPlanPreview(plan, isAnnual ? "annual" : "monthly");
    },
    [fetchPlanPreview, isAnnual],
  );

  const handleRemoveAddon = useCallback(
    (plan) => {
      setAddonDialog({ open: true, plan, action: "remove" });
      fetchPlanPreview("payg", isAnnual ? "annual" : "monthly");
    },
    [fetchPlanPreview, isAnnual],
  );

  const handleReinstateAddon = useCallback(() => {
    reinstateMutation.mutate();
  }, [reinstateMutation]);

  const handleDialogConfirm = useCallback(() => {
    if (!canConfirmPreview) return;
    const { plan, action } = addonDialog;
    if (action === "add") {
      addonMutation.mutate(plan);
    } else if (action === "remove") {
      removeMutation.mutate(plan);
    }
  }, [addonDialog.plan, addonDialog.action, canConfirmPreview]); // eslint-disable-line react-hooks/exhaustive-deps

  const { data: customBilling } = useCustomBillingSummary(
    Boolean(!isLoading && !data?.custom_contract && !data?.scoped_credits),
  );

  if (isLoading) {
    return (
      <Box p={3}>
        <Skeleton variant="text" width={300} height={40} />
        <Stack direction="row" spacing={2} mt={3}>
          <Skeleton variant="rounded" height={250} sx={{ flex: 1 }} />
          <Skeleton variant="rounded" height={250} sx={{ flex: 1 }} />
        </Stack>
      </Box>
    );
  }

  const tiers = data?.tiers || [];
  const addons = data?.addons || [];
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
  const dialogAddon = addons.find((a) => a.key === addonDialog.plan);
  const isDialogLoading = addonMutation.isPending || removeMutation.isPending;
  const storageNote = storageBillingNote(data?.pricing?.storage);

  // Build plan data map for feature matrix
  const plansData = {};
  [...tiers, ...addons].forEach((p) => {
    plansData[p.key] = p;
  });

  return (
    <Box>
      <PageHeader
        title="Plans & Pricing"
        description="Start free or pay as you go. Add Boost, Scale, or Enterprise for advanced features and higher limits."
        sx={{ mb: 3 }}
      />

      {(customContract || hasScopedCredits) && (
        <CustomContractAndCreditsCard
          customContract={customContract}
          scopedCredits={scopedCredits}
          compact
        />
      )}

      {planChangeLocked && (
        <Alert severity="info" sx={{ mb: 3 }}>
          {planChangeLockedReason}
        </Alert>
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
                width={28}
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
                                width={20}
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
                      {canonicalEntries(customDetails.pricing).filter(([dimKey]) => !HIDDEN_CUSTOMER_CATALOG_DIMENSIONS.has(String(dimKey || "").toLowerCase())).flatMap(
                        ([dimKey, dim]) =>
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
                                {tier.start.toLocaleString()} -{" "}
                                {tier.end ? tier.end.toLocaleString() : "+"}{" "}
                                {dim.display_unit}
                              </TableCell>
                              <TableCell
                                sx={{
                                  borderLeft: "1px solid",
                                  borderLeftColor: "divider",
                                }}
                              >
                                {fCurrency(tier.rate, true)} per{" "}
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
                width={24}
                sx={{ color: "success.main" }}
              />
              <Box>
                <Typography variant="subtitle2" fontWeight={600}>
                  Current: {currentAddon?.display_name || "Pay-as-you-go"}
                  {currentAddon && (
                    <Chip
                      label={`${fCurrency(currentAddon.platform_fee_monthly)}/mo`}
                      size="small"
                      sx={{ ml: 1 }}
                    />
                  )}
                </Typography>
                {data?.billing_interval && (
                  <Typography variant="caption" color="text.secondary">
                    Billed {data.billing_interval}
                    {data?.billing_period_end &&
                      ` \u00b7 Renews ${data.billing_period_end}`}
                  </Typography>
                )}
              </Box>
            </Stack>
          </Alert>
        )}

      {/* Tiers: Free / PAYG (hidden for custom pricing) */}
      {!isCustomPricing && !planChangeLocked && (
        <Box data-testid="pricing-tiers">
          <Typography variant="subtitle1" fontWeight={600} mb={1.5}>
            Choose your tier
          </Typography>
          <Stack direction="row" spacing={2} mb={4}>
            {tiers.map((tier) => {
              // Honor explicit V2 is_current when present (e.g. expired Enterprise
              // must not falsely mark Pay-as-you-go as the current plan).
              const isActiveTier =
                typeof tier.is_current === "boolean"
                  ? tier.is_current
                  : hasExplicitCurrentFlags
                    ? false
                    : tier.key === "free" || tier.key === "developer"
                      ? currentPlan === "free" || currentPlan === "developer"
                      : currentPlan !== "free" && currentPlan !== "developer";
              return (
                <TierCard
                  key={tier.key}
                  tier={tier}
                  isCurrent={isActiveTier}
                  onUpgrade={handleUpgrade}
                  signupCreditEligible={data?.signup_credit_eligible !== false}
                />
              );
            })}
          </Stack>
        </Box>
      )}

      {/* Add-ons: Boost / Scale / Enterprise (hidden for custom pricing unless self-serve addons allowed) */}
      {!isCustomPricing && allowSelfServeAddons && (
        <Stack direction="column" mb={1.5} data-testid="plans-addons">
          <Stack
            direction="row"
            justifyContent="space-between"
            alignItems="center"
            mb={2}
          >
            <Typography variant="subtitle1" fontWeight={600}>
              Add-ons
            </Typography>
            <FormControlLabel
              control={
                <Switch
                  checked={isAnnual}
                  onChange={(e) => setIsAnnual(e.target.checked)}
                />
              }
              label={
                <Stack direction="row" spacing={1} alignItems="center">
                  <Typography variant="body2" fontWeight={500}>
                    Annual billing
                  </Typography>
                  <Chip
                    label="Save 20%"
                    size="small"
                    sx={{
                      bgcolor: "success.lighter",
                      color: "success.dark",
                    }}
                  />
                </Stack>
              }
            />
          </Stack>
          <Stack direction="row" spacing={2} mb={4}>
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
              const isIncluded =
                !isAddonCurrent &&
                Object.hasOwn(planOrder, addon.key) &&
                Object.hasOwn(planOrder, currentPlan) &&
                addonRank < currentRank;
              return (
                <AddonCard
                  key={addon.key}
                  addon={addon}
                  isCurrent={isAddonCurrent}
                  isIncluded={isIncluded}
                  isAnnual={isAnnual}
                  currentPlan={currentPlan}
                  pendingCancel={isAddonCurrent && !!data?.pending_cancel}
                  cancelAt={data?.cancel_at}
                  onAdd={handleAddAddon}
                  onRemove={handleRemoveAddon}
                  onReinstate={handleReinstateAddon}
                />
              );
            })}
          </Stack>
        </Stack>
      )}

      {/* Feature comparison (hidden for custom pricing) */}
      {!isCustomPricing && !planChangeLocked && (
        <>
          <Divider sx={{ my: 3 }} />
          <Typography variant="subtitle1" fontWeight={600} mb={2}>
            Feature comparison
          </Typography>
          <FeatureMatrix plansData={plansData} />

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
            All plans include free usage allowances. Direct AI Gateway model
            calls pass through at 0.0% markup; RL Environments &amp; Simulate
            bill active sandbox compute + model credits + Evals.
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
                  <TableCell sx={{ fontWeight: 600 }}>Included &amp; Rules</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {PLATFORM_RATE_CARD_ROWS.map((row) => (
                  <TableRow key={row.key}>
                    <TableCell sx={{ fontWeight: 600 }}>{row.surface}</TableCell>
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

          {data?.pricing && (
            <TableContainer
              component={Paper}
              variant="outlined"
              sx={{
                borderRadius: 2,
                "& td, & th": { borderBottomStyle: "solid" },
              }}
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
                  {canonicalEntries(data.pricing).filter(([dimKey]) => !HIDDEN_CUSTOMER_CATALOG_DIMENSIONS.has(String(dimKey || "").toLowerCase())).map(([dimKey, pricing]) => {
                    const isSingleTier = pricing.tiers.length === 1;
                    return pricing.tiers.map((tier, i) => (
                      <TableRow key={`${dimKey}-${i}`}>
                        {i === 0 ? (
                          <TableCell
                            rowSpan={pricing.tiers.length}
                            sx={{
                              fontWeight: 600,
                              verticalAlign: "top",
                              borderRight: "1px solid",
                              borderRightColor: "divider",
                            }}
                          >
                            {pricing.display_name}
                          </TableCell>
                        ) : null}
                        <TableCell
                          sx={{
                            borderLeft: "1px solid",
                            borderLeftColor: "divider",
                          }}
                        >
                          {isSingleTier
                            ? "Flat rate (non-tiered)"
                            : tier.price_per_unit === 0
                              ? `First ${formatCompact(tier.up_to || 0)} ${pricing.display_unit} (free)`
                              : tier.up_to
                                ? `${formatCompact(pricing.tiers[i - 1]?.up_to || 0)} – ${formatCompact(tier.up_to)} ${pricing.display_unit}`
                                : `${formatCompact(pricing.tiers[i - 1]?.up_to || 0)}+ ${pricing.display_unit}`}
                        </TableCell>
                        <TableCell
                          sx={{
                            borderLeft: "1px solid",
                            borderLeftColor: "divider",
                          }}
                        >
                          <Stack
                            direction="row"
                            justifyContent="space-between"
                            alignItems="center"
                          >
                            {tier.price_per_unit === 0 ? (
                              <Chip
                                label="Free"
                                size="small"
                                color="success"
                                variant="outlined"
                              />
                            ) : (
                              <Typography variant="body2" fontWeight={500}>
                                {fCurrency(tier.price_per_unit, true)}
                              </Typography>
                            )}
                            <Typography
                              variant="caption"
                              color="text.secondary"
                            >
                              per {rateUnit(dimKey, pricing)}
                            </Typography>
                          </Stack>
                        </TableCell>
                      </TableRow>
                    ));
                  })}
                </TableBody>
              </Table>
            </TableContainer>
          )}
        </>
      )}

      {/* Upgrade confirmation dialog with exact proration preview (OME-1622) */}
      <CustomDialog
        open={upgradeDialog.open}
        onClose={closeUpgradeDialog}
        title={`Upgrade to ${
          previewState.data?.target_plan_display_name ||
          (upgradeDialog.plan === "payg" ? "Team" : upgradeDialog.plan || "Paid")
        }`}
        actionButton="Confirm upgrade"
        color="primary"
        onClickAction={handleUpgradeConfirm}
        isData={canConfirmPreview}
        loading={upgradeMutation.isPending}
        preTitleIcon="solar:arrow-up-linear"
      >
        <DialogContent sx={{ px: 0 }}>
          {previewState.loading ? (
            <Stack spacing={1.5} py={1}>
              <Skeleton variant="rounded" height={48} />
              <Skeleton variant="rounded" height={32} />
            </Stack>
          ) : previewState.data ? (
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
                    Charged today{previewState.data.prorated ? " (prorated)" : ""}
                  </Typography>
                  <Typography
                    variant="h6"
                    fontWeight={600}
                    sx={{ fontVariantNumeric: "tabular-nums" }}
                  >
                    {fCurrency(previewState.data.estimated_charge_today_usd)}
                  </Typography>
                </Stack>
                <Stack
                  direction="row"
                  justifyContent="space-between"
                  alignItems="baseline"
                  mt={0.5}
                >
                  <Typography variant="caption" color="text.secondary">
                    Next renewal
                    {previewState.data.next_renewal_date
                      ? ` (${previewState.data.next_renewal_date})`
                      : ""}
                  </Typography>
                  <Typography
                    variant="caption"
                    fontWeight={600}
                    sx={{ fontVariantNumeric: "tabular-nums" }}
                  >
                    {fCurrency(previewState.data.recurring_usd)}
                    {previewState.data.billing_interval === "annual"
                      ? "/yr"
                      : "/mo"}
                  </Typography>
                </Stack>
                {previewState.data.proration_note && (
                  <Typography
                    variant="caption"
                    color="text.secondary"
                    display="block"
                    mt={1}
                  >
                    {previewState.data.proration_note}
                  </Typography>
                )}
              </Box>
              {previewState.data.service_period_start &&
                previewState.data.service_period_end && (
                  <Typography variant="caption" color="text.secondary">
                    Current billing period:{" "}
                    {previewState.data.service_period_start} to{" "}
                    {previewState.data.service_period_end}
                  </Typography>
                )}
              {Array.isArray(previewState.data.removed_addons) &&
                previewState.data.removed_addons.length > 0 && (
                  <Alert severity="warning" data-testid="upgrade-removed-addons">
                    {previewState.data.removed_addons.map((addon) => (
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
              {Array.isArray(previewState.data.lost_features) &&
                previewState.data.lost_features.length > 0 && (
                  <Box data-testid="upgrade-lost-features">
                    <Typography variant="caption" fontWeight={600} display="block">
                      Features changing
                      {previewState.data.effective_date
                        ? ` effective ${previewState.data.effective_date}`
                        : ""}
                      :
                    </Typography>
                    {previewState.data.lost_features.map((item) => (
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
            <Alert
              severity={previewState.error ? "error" : "info"}
              sx={{ my: 1 }}
              data-testid={
                previewState.error ? "upgrade-preview-error" : "upgrade-preview-fallback"
              }
            >
              {previewState.error ||
                "The exact amount, including any proration, is shown by Stripe before you pay."}
            </Alert>
          )}
        </DialogContent>
      </CustomDialog>

      {/* All usage rates drawer (OME-1838) */}
      <Drawer
        anchor="right"
        open={ratesDrawerOpen}
        onClose={() => setRatesDrawerOpen(false)}
        PaperProps={{ sx: { width: { xs: "100%", sm: 560 }, p: 3 } }}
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
              1 credit = $1 USD · AI Gateway direct calls are 0.0% markup · RL
              Environments &amp; Simulate bill active sandbox compute + model
              credits + Evals.
            </Typography>
          </Box>
          <IconButton
            aria-label="Close usage rates"
            onClick={() => setRatesDrawerOpen(false)}
          >
            <Iconify icon="solar:close-linear" width={20} />
          </IconButton>
        </Stack>
        <TableContainer component={Paper} variant="outlined" sx={{ borderRadius: 2 }}>
          <Table size="small">
            <TableHead>
              <TableRow>
                <TableCell sx={{ fontWeight: 600 }}>Surface</TableCell>
                <TableCell sx={{ fontWeight: 600 }}>Rate</TableCell>
                <TableCell sx={{ fontWeight: 600 }}>Details</TableCell>
              </TableRow>
            </TableHead>
            <TableBody data-testid="usage-rates-drawer-body">
              {buildCatalogUsageRateRows(data?.pricing).map((row) => (
                <TableRow key={row.key}>
                  <TableCell sx={{ fontWeight: 600 }}>{row.surface}</TableCell>
                  <TableCell sx={{ fontVariantNumeric: "tabular-nums" }}>
                    {row.rate}
                  </TableCell>
                  <TableCell>
                    <Typography variant="caption" color="text.secondary">
                      {row.allowance} · {row.rule}
                    </Typography>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </TableContainer>
      </Drawer>

      {/* Add / Remove add-on confirmation dialog */}
      <CustomDialog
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
        color={addonDialog.action === "remove" ? "error" : "primary"}
        onClickAction={handleDialogConfirm}
        isData={canConfirmPreview}
        loading={isDialogLoading}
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
              <AddonSpendLimitWarning
                hardCapUsd={
                  data?.hard_cap_usd ??
                  data?.billing_settings?.hard_cap_usd ??
                  spendLimitFallback?.hard_cap_usd
                }
                currentFixedFeesUsd={
                  Number(data?.plan_minimum_usd || 0) +
                  Number(
                    data?.addon_fees_usd ??
                      data?.addon_fee_usd ??
                      currentAddon?.platform_fee_monthly ??
                      0,
                  )
                }
                addonMonthlyUsd={Number(dialogAddon?.platform_fee_monthly || 0)}
                onRaiseLimit={(suggestedLimit) => {
                  closeDialog();
                  window.location.assign(
                    `/dashboard/settings/billing?suggested_hard_cap=${suggestedLimit}`,
                  );
                }}
              />
              <Box
                sx={{
                  borderRadius: 1,
                  bgcolor: (theme) => alpha(theme.palette.info.main, 0.06),
                  border: (theme) =>
                    `1px solid ${alpha(theme.palette.info.main, 0.12)}`,
                  p: 1.5,
                  my: 2,
                }}
              >
                {previewState.loading ? (
                  <Stack spacing={1}>
                    <Skeleton variant="rounded" height={24} />
                    <Skeleton variant="rounded" height={18} />
                  </Stack>
                ) : previewState.error ? (
                  <Alert severity="error" data-testid="addon-preview-error">
                    {previewState.error}
                  </Alert>
                ) : previewState.data ? (
                  <Stack spacing={0.5} data-testid="addon-proration-preview">
                    <Typography variant="body2" fontWeight={600}>
                      Estimated charge today:{" "}
                      {fCurrency(previewState.data.estimated_charge_today_usd)}
                      {previewState.data.next_renewal_date
                        ? ` · Renews ${previewState.data.next_renewal_date}`
                        : ""}
                    </Typography>
                    {previewState.data.proration_note && (
                      <Typography variant="caption" color="text.secondary">
                        {previewState.data.proration_note}
                      </Typography>
                    )}
                  </Stack>
                ) : previewState.unavailable ? (
                  <Alert severity="info" data-testid="addon-preview-fallback">
                    The exact amount, including any proration, is shown by
                    Stripe before you pay.
                  </Alert>
                ) : (
                  <Typography
                    typography="s2_1"
                    color="text.secondary"
                    fontWeight="500"
                  >
                    The prorated charge for this billing period will be shown at
                    confirmation.
                  </Typography>
                )}
              </Box>
            </>
          )}
          {addonDialog.action === "remove" && (
            <Box
              sx={{
                borderRadius: "4px",
                bgcolor: (theme) => alpha(theme.palette.warning.main, 0.06),
                border: (theme) =>
                  `1px solid ${alpha(theme.palette.warning.main, 0.12)}`,
                p: 1.5,
                my: 2,
              }}
            >
              {previewState.loading ? (
                <Stack spacing={1}>
                  <Skeleton variant="rounded" height={24} />
                  <Skeleton variant="rounded" height={18} />
                </Stack>
              ) : previewState.error ? (
                <Alert severity="error" data-testid="addon-remove-preview-error">
                  {previewState.error}
                </Alert>
              ) : previewState.data ? (
                <Stack spacing={0.75} data-testid="addon-remove-preview">
                  <Typography
                    typography="s2_1"
                    color="text.secondary"
                    fontWeight={"500"}
                  >
                    Your add-on will remain active until{" "}
                    {previewState.data.effective_date ||
                      previewState.data.next_renewal_date ||
                      "the end of the current billing period"}
                    .
                  </Typography>
                  <Typography variant="caption" color="text.secondary">
                    Charged today:{" "}
                    {fCurrency(previewState.data.estimated_charge_today_usd ?? 0)}
                    {previewState.data.next_renewal_date
                      ? ` · Next billing date: ${previewState.data.next_renewal_date}`
                      : ""}
                  </Typography>
                  {previewState.data.proration_note && (
                    <Typography variant="caption" color="text.secondary">
                      {previewState.data.proration_note}
                    </Typography>
                  )}
                  {Array.isArray(previewState.data.removed_addons) &&
                    previewState.data.removed_addons.length > 0 && (
                      <Stack spacing={0.25} data-testid="addon-remove-preview-items">
                        {previewState.data.removed_addons.map((addon) => (
                          <Typography
                            key={addon.addon || addon.display_name}
                            variant="caption"
                            color="text.secondary"
                            display="block"
                          >
                            {addon.display_name}
                            {addon.effective_date ||
                            previewState.data.effective_date
                              ? ` — ends ${addon.effective_date || previewState.data.effective_date}`
                              : ""}
                            {addon.reason ? ` (${addon.reason})` : ""}
                          </Typography>
                        ))}
                      </Stack>
                    )}
                </Stack>
              ) : previewState.unavailable ? (
                <Alert
                  severity="info"
                  data-testid="addon-remove-preview-fallback"
                >
                  Your add-on will remain active until the end of the current
                  billing period. Any billing adjustment is confirmed by Stripe.
                </Alert>
              ) : (
                <Typography
                  typography="s2_1"
                  color="text.secondary"
                  fontWeight={"500"}
                >
                  Your add-on will remain active until the end of the current
                  billing period
                </Typography>
              )}
            </Box>
          )}
          {dialogAddon && (
            <BooleanFeatureList
              features={dialogAddon.features}
              isRemove={addonDialog.action === "remove"}
            />
          )}
        </DialogContent>
      </CustomDialog>

      <ConfirmDowngrade
        open={downgradeOpen}
        onClose={() => {
          setDowngradeOpen(false);
          resetPreviewState();
        }}
        onConfirm={handleDowngradeConfirm}
        isLoading={removeMutation.isPending || downgradeMutation.isPending}
        preview={previewState.data}
        previewLoading={previewState.loading}
        previewError={previewState.error}
        previewUnavailable={previewState.unavailable}
      />
    </Box>
  );
}
