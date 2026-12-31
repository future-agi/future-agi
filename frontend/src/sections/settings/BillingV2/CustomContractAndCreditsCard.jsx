import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Chip,
  Divider,
  LinearProgress,
  Link,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import { formatUsdCents } from "src/sections/common/format/money";
import { paths } from "src/routes/paths";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import BillingCard from "./BillingCard";
import { formatUtcDate, formatUtcMonth } from "./contractDates";
import { isOneTime, leftUntil, oneTimeCreditName } from "./oneTimeCredits";

const TABULAR = { fontVariantNumeric: "tabular-nums" };

const usd = (value) => formatUsdCents(value, { grouping: true });

const CONTRACT_STATUS_META = {
  active: { label: "Active", role: "success" },
  pending_payment: { label: "Pending Bank Transfer", role: "warning" },
  paused: { label: "Paused", role: "neutral" },
  expired: { label: "Expired", role: "danger" },
  canceled: { label: "Canceled", role: "danger" },
};

const CONTRACT_INACTIVE_SUFFIX = {
  expired: "Expired",
  canceled: "Canceled",
  paused: "Paused",
  pending_payment: "Pending payment",
};

const INVOICE_STATUS_META = {
  paid: { label: "Paid", role: "success" },
  pending_transfer: { label: "Pending Transfer", role: "warning" },
  pending: { label: "Pending Transfer", role: "warning" },
  open: { label: "Pending Transfer", role: "warning" },
  sent: { label: "Sent", role: "info" },
  draft: { label: "Draft", role: "neutral" },
  void: { label: "Void", role: "neutral" },
  overdue: { label: "Overdue", role: "danger" },
};

const BANK_TRANSFER_RAILS = new Set(["bank_transfer", "mercury_bank_transfer"]);

function isBankTransferRail(rail) {
  return BANK_TRANSFER_RAILS.has(String(rail || "").toLowerCase());
}

// Contract invoices whose payment has not come in yet.
const AWAITS_TRANSFER = new Set([
  "pending_transfer",
  "pending",
  "open",
  "sent",
  "overdue",
]);

const transferReference = (inv) =>
  inv?.bank_transfer_reference || inv?.mercury_transfer_reference || "";

const PAYMENT_RAIL_LABELS = {
  comped: "Startup Program",
  stripe_card: "Stripe Card",
  stripe_invoice: "Stripe Invoice",
  bank_transfer: "Bank Transfer",
  mercury_bank_transfer: "Bank Transfer",
  aws_marketplace: "AWS Marketplace",
  gcp_marketplace: "GCP Marketplace",
};

const GRANT_CADENCE_LABELS = {
  monthly: "each month",
  quarterly: "each quarter",
  semi_annual: "every 6 months",
  annual: "each year",
  one_time: "upfront",
};

const CATEGORY_SHORT_LABELS = {
  observe: "Observe",
  evaluate: "Evaluate",
  evals: "Evaluate",
  sandboxes: "Sandboxes",
  sandbox: "Sandboxes",
  gateway: "AI Gateway",
  ai_gateway: "AI Gateway",
  gateway_mcp: "Gateway & MCP",
  mcp: "MCP",
  deployments: "Deployments",
  agent_deployments: "Deployments",
  living_memory: "Living Memory",
  memory: "Living Memory",
  simulate: "Simulate",
  optimize: "Optimize",
  protect: "Protect",
  all: "All Products",
};

const CUSTOM_LIMIT_META = {
  sandbox_concurrency_limit: {
    label: "Sandbox concurrency",
    format: (v) => Number(v).toLocaleString("en-US"),
  },
  max_gpus: {
    label: "Max GPUs",
    format: (v) => Number(v).toLocaleString("en-US"),
  },
  max_gpus_limit: {
    label: "Max GPUs",
    format: (v) => Number(v).toLocaleString("en-US"),
  },
  gpu_limit: {
    label: "Max GPUs",
    format: (v) => Number(v).toLocaleString("en-US"),
  },
  observe_retention_days: {
    label: "Observe retention",
    format: (v) => `${Number(v).toLocaleString("en-US")} days`,
  },
  living_memory_gb: {
    label: "Living Memory",
    format: (v) => `${Number(v).toLocaleString("en-US")} GB`,
  },
  memory_gb_included: {
    label: "Living Memory",
    format: (v) => `${Number(v).toLocaleString("en-US")} GB`,
  },
  mcp_calls_monthly: {
    label: "MCP calls / mo",
    format: (v) => Number(v).toLocaleString("en-US"),
  },
  mcp_calls_included: {
    label: "MCP calls / mo",
    format: (v) => Number(v).toLocaleString("en-US"),
  },
  mcp_calls_limit: {
    label: "MCP calls / mo",
    format: (v) => Number(v).toLocaleString("en-US"),
  },
  workspaces_limit: {
    label: "Workspaces",
    format: (v) => Number(v).toLocaleString("en-US"),
  },
  max_workspaces: {
    label: "Workspaces",
    format: (v) => Number(v).toLocaleString("en-US"),
  },
  hard_spend_cap_usd: {
    label: "Contract spend cap",
    format: (v) => usd(v),
    note: "When monthly usage reaches this contract cap, metered usage pauses automatically and organization Owners and Admins are notified by email.",
  },
};

function formatCadenceLabel(contract, { isOneTimeCreditsOnly = false } = {}) {
  if (!contract) return "";
  const cadence = contract.billing_cadence;
  const months = Number(contract.billing_cycle_months);
  if (contract.payment_rail === "comped" && contract.plan_key === "startup") {
    if (cadence === "one_time" || isOneTimeCreditsOnly) {
      return "";
    }
    return "Monthly";
  }
  switch (cadence) {
    case "monthly":
      return "Billed monthly";
    case "quarterly":
      return "Billed quarterly (every 3 months)";
    case "semi_annual":
      return "Billed every 6 months";
    case "annual":
      return "Billed annually (every 12 months)";
    case "custom_months":
      return Number.isFinite(months) && months > 0
        ? `Billed every ${months} months`
        : "Custom billing cycle";
    case "one_time":
      return "One-time contract";
    default:
      return Number.isFinite(months) && months > 1
        ? `Billed every ${months} months`
        : "Billed monthly";
  }
}

function formatPaymentRailLabel(contract) {
  if (!contract) return "";
  if (contract.payment_rail === "comped" && contract.plan_key === "startup") {
    return "Startup Program";
  }
  if (contract.payment_rail_label) return contract.payment_rail_label;
  return (
    PAYMENT_RAIL_LABELS[contract.payment_rail] || contract.payment_rail || ""
  );
}

function formatCategoryChip(code, index, labels) {
  const shortLabel =
    CATEGORY_SHORT_LABELS[code] ||
    String(code || "")
      .replace(/[_-]+/g, " ")
      .replace(/\b\w/g, (c) => c.toUpperCase());
  const fullLabel = Array.isArray(labels) ? labels[index] : null;
  return { code, shortLabel, fullLabel };
}

function formatLimitEntries(customLimits) {
  if (!customLimits || typeof customLimits !== "object") return [];
  return Object.entries(customLimits)
    .filter(
      ([key, value]) =>
        Object.prototype.hasOwnProperty.call(CUSTOM_LIMIT_META, key) &&
        value !== null &&
        value !== undefined &&
        value !== "",
    )
    .map(([key, value]) => {
      const meta = CUSTOM_LIMIT_META[key];
      return { ...meta, key, value: meta.format(value) };
    });
}

function ContractStatusBadge({ status, map }) {
  const config = map[status] || {
    label: status ? String(status).replace(/_/g, " ") : "Active",
    role: "neutral",
  };
  return (
    <StatusBadge
      status={status}
      label={config.label}
      role={config.role}
      variant="badge"
    />
  );
}

ContractStatusBadge.propTypes = {
  status: PropTypes.string,
  map: PropTypes.object.isRequired,
};

// `remaining_balance_usd` changes only when a month is closed, so it is never shown
// as what is left. `month` and `left_in_month_usd` come with the amounts of a month.
function ScopedCreditGrantRow({ grant, contract, month, compact }) {
  const isOnce = isOneTime(grant);
  const grantCadence = grant.grant_cadence || "monthly";
  const monthlyRaw = grant.grant_amount_usd ?? grant.monthly_amount_usd ?? 0;
  const monthly = Number(monthlyRaw);
  const left = month ? grant.left_in_month_usd : undefined;
  const isLeftKnown = typeof left === "number";
  const isUsedUp = isLeftKnown && left <= 0;
  const pct =
    isLeftKnown && Number.isFinite(monthly) && monthly > 0
      ? Math.max(0, Math.min(100, (left / monthly) * 100))
      : 0;
  const resetLabel = formatUtcDate(grant.next_refill_at, {
    includeYear: false,
  });
  // The bill of a month is made after its end, so it gets new credits that come
  // inside the month too.
  const inThisBill = Boolean(
    resetLabel && month && grant.next_refill_at.startsWith(month),
  );
  const categories = (grant.eligible_categories || []).map((code, index) =>
    formatCategoryChip(code, index, grant.eligible_category_labels),
  );
  const durationParts = [];
  if (grant.months_granted != null && grant.total_months != null) {
    durationParts.push(
      `Month ${grant.months_granted} of ${grant.total_months}`,
    );
  }
  if (resetLabel) {
    durationParts.push(
      `Resets ${resetLabel}${inThisBill ? `, still for the bill of ${formatUtcMonth(month)}` : ""}`,
    );
  }
  const durationLine = durationParts.join(" · ");

  return (
    <Box
      data-testid={`scoped-credit-grant-${grant.id ?? grant.name}`}
      sx={{
        p: compact ? 1.5 : 2,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1.5,
        bgcolor: "background.paper",
      }}
    >
      <Stack
        direction={{ xs: "column", sm: "row" }}
        alignItems={{ xs: "flex-start", sm: "baseline" }}
        justifyContent="space-between"
        spacing={1}
        sx={{ mb: 1 }}
      >
        <Box sx={{ minWidth: 0 }}>
          <Typography typography="s1" fontWeight={600} color="text.primary">
            {grant.name ||
              (isOnce ? oneTimeCreditName(contract) : "Monthly Scoped Credits")}
          </Typography>
          {durationLine && (
            <Typography
              typography="s3"
              color="text.secondary"
              sx={{ display: "block", mt: 0.25 }}
            >
              {durationLine}
            </Typography>
          )}
        </Box>
        <Typography
          typography="s1"
          fontWeight={600}
          color="text.primary"
          sx={TABULAR}
        >
          {isLeftKnown ? `${usd(left)} / ${usd(monthlyRaw)}` : usd(monthlyRaw)}{" "}
          <Box
            component="span"
            sx={{ color: "text.secondary", fontWeight: 400 }}
          >
            {isLeftKnown
              ? isOnce
                ? leftUntil([grant], contract)
                : `left for ${formatUtcMonth(month)}`
              : GRANT_CADENCE_LABELS[grantCadence] || "each month"}
          </Box>
        </Typography>
      </Stack>

      {isLeftKnown && (
        <LinearProgress
          variant="determinate"
          value={pct}
          aria-label={`${grant.name || "Scoped credits"} left`}
          sx={{ height: 6, borderRadius: 1, mb: 1.25 }}
        />
      )}
      {isUsedUp && (
        <Typography typography="s2" color="text.primary" sx={{ mb: 1.25 }}>
          {inThisBill
            ? `Used up for now. New credits come on ${resetLabel}.`
            : `Used up${isOnce ? "" : ` for ${formatUtcMonth(month)}`}. More use of these products is not covered by these credits.`}
        </Typography>
      )}

      {categories.length > 0 && (
        <Stack
          direction="row"
          alignItems="center"
          flexWrap="wrap"
          spacing={0.75}
          useFlexGap
        >
          <Typography typography="s3" color="text.secondary">
            Eligible products:
          </Typography>
          {categories.map(({ code, shortLabel, fullLabel }) => {
            const chip = (
              <Chip
                key={code}
                size="small"
                variant="outlined"
                color="default"
                label={shortLabel}
              />
            );
            return fullLabel && fullLabel !== shortLabel ? (
              <Tooltip key={code} title={fullLabel}>
                {chip}
              </Tooltip>
            ) : (
              chip
            );
          })}
        </Stack>
      )}
    </Box>
  );
}

ScopedCreditGrantRow.propTypes = {
  grant: PropTypes.object.isRequired,
  contract: PropTypes.object,
  month: PropTypes.string,
  compact: PropTypes.bool,
};

export default function CustomContractAndCreditsCard({
  customContract,
  scopedCredits,
  compact = false,
}) {
  const headingId = useId();
  const [copiedWire, setCopiedWire] = useState(false);

  const hasContract = Boolean(
    customContract && customContract.plan_display_name,
  );
  const grants = Array.isArray(scopedCredits?.grants)
    ? scopedCredits.grants
    : [];
  const hasCredits = grants.length > 0;
  const creditMonth = scopedCredits?.month;
  const isAllOnce = grants.every(isOneTime);
  const creditsHeading = isAllOnce
    ? oneTimeCreditName(customContract)
    : grants.some(isOneTime)
      ? "Scoped Credits"
      : "Monthly Scoped Credits";

  if (!hasContract && !hasCredits) return null;

  const planDisplayName = customContract?.plan_display_name || "Custom Plan";
  const isExpired = Boolean(
    customContract?.expired === true || customContract?.status === "expired",
  );
  const effectiveStatus = isExpired ? "expired" : customContract?.status;
  const isActiveContract = Boolean(
    hasContract &&
      customContract?.active === true &&
      !isExpired &&
      effectiveStatus === "active",
  );
  const inactiveSuffix =
    CONTRACT_INACTIVE_SUFFIX[effectiveStatus] || "Inactive";
  const bannerHeadline = isActiveContract
    ? customContract?.plan_key === "startup" ||
      planDisplayName.toLowerCase() === "startup plan"
      ? "You are on the Startup Plan"
      : `You are on ${planDisplayName}`
    : `${planDisplayName} (${inactiveSuffix})`;
  const cadenceLabel = formatCadenceLabel(customContract, {
    isOneTimeCreditsOnly: hasCredits && isAllOnce,
  });
  const railLabel = formatPaymentRailLabel(customContract);
  const cadenceAndRail = [cadenceLabel, railLabel].filter(Boolean).join(" · ");
  const contractPriceUsd = Number(customContract?.contract_price_usd);
  const showPrice =
    isActiveContract &&
    Number.isFinite(contractPriceUsd) &&
    contractPriceUsd > 0;
  const endDateLabel = formatUtcDate(customContract?.contract_end_date);
  const nextInvoiceLabel =
    isActiveContract || effectiveStatus === "pending_payment"
      ? formatUtcDate(customContract?.next_invoice_date)
      : null;
  const wireInstructions =
    typeof customContract?.wire_instructions === "string"
      ? customContract.wire_instructions.trim()
      : "";
  const recentInvoices = Array.isArray(customContract?.recent_invoices)
    ? customContract.recent_invoices
    : [];
  // The transfer that is still to be made, the earliest first.
  const openTransfer = recentInvoices
    .filter(
      (inv) =>
        AWAITS_TRANSFER.has(inv.status) &&
        (inv.due_date || transferReference(inv)),
    )
    .sort((a, b) =>
      String(a.due_date || "9999").localeCompare(String(b.due_date || "9999")),
    )[0];
  const showWireSection =
    !compact &&
    (Boolean(wireInstructions) ||
      (isBankTransferRail(customContract?.payment_rail) &&
        Boolean(openTransfer)));
  const showDueDates = recentInvoices.some((inv) => inv.due_date);
  const showReferences = recentInvoices.some(transferReference);
  const showInvoicesTable = !compact && recentInvoices.length > 0;
  const limitEntries = formatLimitEntries(customContract?.custom_limits);

  const handleCopyWire = async () => {
    if (!wireInstructions) return;
    try {
      await navigator.clipboard.writeText(wireInstructions);
      setCopiedWire(true);
      enqueueSnackbar("Wire instructions copied", { variant: "success" });
      setTimeout(() => setCopiedWire(false), 2000);
    } catch {
      enqueueSnackbar("Could not copy wire instructions", { variant: "error" });
    }
  };

  return (
    <Stack
      spacing={2}
      aria-labelledby={headingId}
      data-testid={
        compact
          ? "pricing-custom-contract-banner"
          : "billing-custom-contract-card"
      }
      sx={compact ? { mb: 3 } : undefined}
    >
      <BillingCard sx={compact ? { p: { xs: 2, sm: 2.5 } } : undefined}>
        <Stack spacing={compact ? 2 : 2.5}>
          {/* 1. Plan & Billing Rail Header */}
          <Stack
            direction={{ xs: "column", sm: "row" }}
            alignItems={{ xs: "flex-start", sm: "center" }}
            justifyContent="space-between"
            spacing={1.5}
          >
            <Box sx={{ minWidth: 0 }}>
              <Stack
                direction="row"
                alignItems="center"
                flexWrap="wrap"
                spacing={1}
                useFlexGap
              >
                <Typography
                  id={headingId}
                  component="h2"
                  typography={compact ? "m3" : "m1"}
                  fontWeight={600}
                  color="text.primary"
                  sx={{ overflowWrap: "anywhere" }}
                >
                  {compact ? bannerHeadline : planDisplayName}
                </Typography>
                {effectiveStatus && (
                  <ContractStatusBadge
                    status={effectiveStatus}
                    map={CONTRACT_STATUS_META}
                  />
                )}
              </Stack>
              {cadenceAndRail && (
                <Typography
                  typography="s2"
                  color="text.secondary"
                  sx={{ mt: 0.5 }}
                >
                  {cadenceAndRail}
                </Typography>
              )}
            </Box>

            <Stack
              direction="row"
              alignItems="baseline"
              spacing={2}
              flexWrap="wrap"
              useFlexGap
              sx={{ flexShrink: 0 }}
            >
              {showPrice && (
                <Box sx={{ textAlign: { xs: "left", sm: "right" } }}>
                  <Typography typography="s3" color="text.secondary">
                    Contract price
                  </Typography>
                  <Typography
                    typography="m3"
                    fontWeight={600}
                    color="text.primary"
                    sx={TABULAR}
                  >
                    {usd(customContract.contract_price_usd)}
                  </Typography>
                </Box>
              )}
              {nextInvoiceLabel && (
                <Box sx={{ textAlign: { xs: "left", sm: "right" } }}>
                  <Typography typography="s3" color="text.secondary">
                    Next invoice
                  </Typography>
                  <Typography typography="s1" fontWeight={500} sx={TABULAR}>
                    {nextInvoiceLabel}
                  </Typography>
                </Box>
              )}
              {endDateLabel && (
                <Box sx={{ textAlign: { xs: "left", sm: "right" } }}>
                  <Typography typography="s3" color="text.secondary">
                    {isExpired ? "Contract ended" : "Contract ends"}
                  </Typography>
                  <Typography typography="s1" fontWeight={500} sx={TABULAR}>
                    {endDateLabel}
                  </Typography>
                </Box>
              )}
            </Stack>
          </Stack>

          {/* 2. Category-Scoped Credits Panel */}
          {hasCredits && (
            <Stack spacing={1.25} data-testid="scoped-credits-panel">
              {!compact && <Divider />}
              <Stack
                direction="row"
                alignItems="center"
                justifyContent="space-between"
                flexWrap="wrap"
                spacing={1}
              >
                <Typography
                  typography="m3"
                  fontWeight={600}
                  color="text.primary"
                >
                  {creditsHeading}
                </Typography>
                {scopedCredits.total_monthly_usd != null &&
                  grants.length > 1 && (
                    <Typography
                      typography="s2"
                      color="text.secondary"
                      sx={TABULAR}
                    >
                      {creditMonth
                        ? `Total: ${usd(scopedCredits.left_in_month_usd)} / ${usd(scopedCredits.total_monthly_usd)}`
                        : `Total: ${usd(scopedCredits.total_monthly_usd)}`}
                    </Typography>
                  )}
              </Stack>

              <Stack spacing={1.25}>
                {grants.map((grant) => (
                  <ScopedCreditGrantRow
                    key={grant.id ?? grant.name}
                    grant={grant}
                    contract={customContract}
                    month={creditMonth}
                    compact={compact}
                  />
                ))}
              </Stack>

              <Typography typography="s3" color="text.secondary">
                Automatically covers eligible product usage first. Other
                products, add-ons, and plan upgrades remain available on
                standard billing.{" "}
                {compact && !creditMonth && (
                  <Link href={paths.dashboard.settings.billing}>
                    {isAllOnce
                      ? "See what is left"
                      : "See what is left this month"}
                  </Link>
                )}
              </Typography>
            </Stack>
          )}

          {/* 3. Direct Bank Transfer Wire Instructions */}
          {showWireSection && (
            <Stack spacing={1.5} data-testid="bank-transfer-section">
              <Divider />
              <Typography typography="m3" fontWeight={600} color="text.primary">
                {isBankTransferRail(customContract?.payment_rail)
                  ? "Bank Transfer (ACH / Wire)"
                  : "Wire / ACH Transfer Instructions"}
              </Typography>

              {openTransfer && (
                <Stack
                  direction="row"
                  spacing={3}
                  flexWrap="wrap"
                  useFlexGap
                  data-testid="open-transfer"
                >
                  {[
                    ["Invoice", openTransfer.invoice_number],
                    [
                      "Amount",
                      usd(openTransfer.amount_usd ?? openTransfer.amount),
                    ],
                    ["Due", formatUtcDate(openTransfer.due_date)],
                    ["Payment reference", transferReference(openTransfer)],
                  ]
                    .filter(([, value]) => value)
                    .map(([label, value]) => (
                      <Box key={label}>
                        <Typography typography="s3" color="text.secondary">
                          {label}
                        </Typography>
                        <Typography
                          typography="s1"
                          fontWeight={500}
                          sx={TABULAR}
                        >
                          {value}
                        </Typography>
                      </Box>
                    ))}
                </Stack>
              )}

              {!wireInstructions && (
                <Typography typography="s2" color="text.secondary">
                  Contact your account team for the bank details.
                </Typography>
              )}

              {wireInstructions && (
                <Box
                  data-testid="wire-instructions-block"
                  sx={{
                    p: 1.5,
                    border: "1px solid",
                    borderColor: "divider",
                    borderRadius: 1.5,
                    bgcolor: "background.neutral",
                  }}
                >
                  <Stack
                    direction="row"
                    alignItems="center"
                    justifyContent="space-between"
                    spacing={1}
                    sx={{ mb: 0.75 }}
                  >
                    <Typography typography="s2" fontWeight={600}>
                      Wire / ACH transfer instructions
                    </Typography>
                    <Button
                      size="small"
                      variant="outlined"
                      data-testid="copy-wire-instructions"
                      startIcon={
                        <Iconify
                          icon={
                            copiedWire
                              ? "solar:check-circle-linear"
                              : "solar:copy-linear"
                          }
                          width={13}
                        />
                      }
                      onClick={handleCopyWire}
                    >
                      {copiedWire ? "Copied" : "Copy"}
                    </Button>
                  </Stack>
                  <Typography
                    component="pre"
                    typography="s2"
                    color="text.secondary"
                    sx={{
                      m: 0,
                      whiteSpace: "pre-wrap",
                      wordBreak: "break-word",
                      fontFamily: "monospace",
                    }}
                  >
                    {wireInstructions}
                  </Typography>
                </Box>
              )}
            </Stack>
          )}

          {/* 4. Custom Limits Grid (allowlisted keys only) */}
          {limitEntries.length > 0 && (
            <Stack spacing={1.25} data-testid="custom-limits-grid">
              <Divider />
              <Typography typography="m3" fontWeight={600} color="text.primary">
                Custom Organization Limits
              </Typography>
              <Box
                sx={{
                  display: "grid",
                  gridTemplateColumns: {
                    xs: "repeat(2, minmax(0, 1fr))",
                    sm: "repeat(3, minmax(0, 1fr))",
                    md: "repeat(4, minmax(0, 1fr))",
                  },
                  gap: 1.25,
                }}
              >
                {limitEntries.map((entry) => (
                  <Box
                    key={entry.key}
                    sx={{
                      p: 1.25,
                      border: "1px solid",
                      borderColor: "divider",
                      borderRadius: 1.25,
                      bgcolor: "background.paper",
                    }}
                  >
                    <Typography
                      typography="s3"
                      color="text.secondary"
                      sx={{ display: "block" }}
                    >
                      {entry.label}
                    </Typography>
                    <Typography
                      typography="s1"
                      fontWeight={600}
                      color="text.primary"
                      sx={{ ...TABULAR, mt: 0.25 }}
                    >
                      {entry.value}
                    </Typography>
                  </Box>
                ))}
              </Box>
              {limitEntries
                .filter((entry) => entry.note)
                .map((entry) => (
                  <Typography
                    key={entry.key}
                    typography="s3"
                    color="text.secondary"
                  >
                    {entry.note}
                  </Typography>
                ))}
            </Stack>
          )}
        </Stack>
      </BillingCard>

      {/* Contract invoices table sits outside the bordered card per DS layout rules */}
      {showInvoicesTable && (
        <Box>
          <Typography
            typography="m3"
            fontWeight={600}
            color="text.primary"
            sx={{ mb: 1 }}
          >
            Contract Invoices
          </Typography>
          <TableContainer
            sx={{
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1.5,
              bgcolor: "background.paper",
            }}
          >
            <Table
              size="small"
              aria-label="Contract invoices"
              data-testid="custom-contract-invoices-table"
            >
              <TableHead>
                <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
                  <TableCell>Invoice</TableCell>
                  <TableCell>PO #</TableCell>
                  <TableCell>Period</TableCell>
                  {showDueDates && <TableCell>Due</TableCell>}
                  {showReferences && <TableCell>Payment reference</TableCell>}
                  <TableCell align="right">Amount</TableCell>
                  <TableCell align="right">Status</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {recentInvoices.map((inv) => {
                  const start = formatUtcDate(inv.period_start);
                  const end = formatUtcDate(inv.period_end);
                  const period =
                    start && end
                      ? `${start} – ${end}`
                      : inv.period || start || "—";
                  return (
                    <TableRow
                      key={inv.id ?? inv.invoice_number}
                      hover
                      sx={{ height: ROW_HEIGHT.default }}
                    >
                      <TableCell>
                        <Typography typography="s1" fontWeight={500}>
                          {inv.invoice_number || "—"}
                        </Typography>
                      </TableCell>
                      <TableCell>
                        <Typography typography="s1" color="text.secondary">
                          {inv.po_number || "—"}
                        </Typography>
                      </TableCell>
                      <TableCell>
                        <Typography typography="s1" color="text.secondary">
                          {period}
                        </Typography>
                      </TableCell>
                      {showDueDates && (
                        <TableCell>
                          <Typography typography="s1" color="text.secondary">
                            {formatUtcDate(inv.due_date) || "—"}
                          </Typography>
                        </TableCell>
                      )}
                      {showReferences && (
                        <TableCell>
                          <Typography typography="s1" color="text.secondary">
                            {transferReference(inv) || "—"}
                          </Typography>
                        </TableCell>
                      )}
                      <TableCell align="right">
                        <Typography typography="s1" sx={TABULAR}>
                          {usd(inv.amount_usd ?? inv.amount)}
                        </Typography>
                      </TableCell>
                      <TableCell align="right">
                        <ContractStatusBadge
                          status={inv.status}
                          map={INVOICE_STATUS_META}
                        />
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </TableContainer>
        </Box>
      )}
    </Stack>
  );
}

CustomContractAndCreditsCard.propTypes = {
  customContract: PropTypes.object,
  scopedCredits: PropTypes.object,
  compact: PropTypes.bool,
};
