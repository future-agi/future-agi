/**
 * Billing Page V2 — Usage-based billing dashboard (Phase 7c)
 *
 * Replaces wallet-based UI with:
 * - Current period cost breakdown (platform fee + per-dimension costs)
 * - Invoice history with expandable line items
 * - Payment method management
 * - Billing details
 */

import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import LoadFailedState from "src/components/load-failed-state";
import PageHeader from "src/components/page-header";
import { useEffect, useState } from "react";
import PropTypes from "prop-types";
import { useQuery } from "@tanstack/react-query";
import {
  Box,
  Typography,
  Stack,
  Paper,
  Skeleton,
  Chip,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Button,
  IconButton,
  Collapse,
  Alert,
} from "@mui/material";
import Section from "src/components/section";
import Iconify from "src/components/iconify";

import axios, { endpoints } from "src/utils/axios";
import { fCurrency } from "src/utils/format-number";
import { paths } from "src/routes/paths";
import { replayBlockProps } from "src/utils/replay-block";
import AutoReloadSettingsCard from "./AutoReloadSettingsCard";
import BillingDetails from "./BillingDetails";
import BudgetManager from "./BudgetManager";
import ContractPriceNote from "./ContractPriceNote";
import CustomContractAndCreditsCard from "./CustomContractAndCreditsCard";
import DataRetentionSection from "./DataRetentionSection";
import PaymentMethods from "./PaymentMethods";
import SpendLimitCard from "./SpendLimitCard";
import GatewayCreditsSection from "./gateway-credits/GatewayCreditsSection";
import BankPaymentNotice from "../PricingV3/BankPaymentNotice";
import { forgetBankPayment, useBankPayment } from "../PricingV3/bankPayment";
import LatePaymentNotice from "../PricingV3/LatePaymentNotice";
import PendingCancelNotice from "./PendingCancelNotice";
import { useCentralBilling } from "./useCentralBilling";
import { useCustomBillingSummary } from "./useCustomBillingSummary";
import { useInvoiceHistory } from "./useInvoiceHistory";
import KeptDataNotMeasured from "../UsageSummaryV2/KeptDataNotMeasured";
import { StatementTotalLines } from "../UsageSummaryV2/StatementTotals";
import { hasStatementTotals } from "../UsageSummaryV2/statement-figures";
import { groupInvoiceLines } from "../UsageSummaryV2/statement-families";
import { fMoney } from "../UsageSummaryV2/usage-pricing";

// Status badge colors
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
  failed: {
    color: "error",
    icon: "solar:danger-circle-linear",
    label: "Failed",
  },
  void: { color: "default", icon: "solar:danger-circle-linear", label: "Void" },
  // Stripe's own statuses, on invoices read from Stripe: issued and not paid
  // yet, and given up on after the retries.
  open: { color: "warning", icon: "solar:danger-circle-linear", label: "Due" },
  uncollectible: {
    color: "error",
    icon: "solar:danger-circle-linear",
    label: "Uncollectible",
  },
};

// Invoices nobody can or needs to pay.
const NOT_PAYABLE = new Set(["paid", "void", "draft"]);

// A payment stays "paid" when it is given back, in whole or in part, and when
// the bank questioned it. The list does not say how a dispute stands, so the
// words hold for an open one and for one that is over.
function invoiceStatus(inv) {
  const refund =
    inv.amount_refunded > 0 &&
    (inv.amount_refunded < inv.total ? "Partly refunded" : "Refunded");
  if (inv.disputed) {
    return {
      ...STATUS_CONFIG.open,
      label: refund ? `${refund}, dispute raised` : "Dispute raised",
    };
  }
  if (refund) {
    return { color: "default", icon: "solar:undo-left-linear", label: refund };
  }
  return STATUS_CONFIG[inv.status] || STATUS_CONFIG.draft;
}

/** What the invoice list says about older rows that are not in it, or "". */
function olderRowsText(history) {
  const invoices = history?.older_invoices_left_out === true;
  const payments = history?.older_payments_left_out === true;
  if (invoices && payments)
    return "Only the most recent invoices and payments are listed. Ask support for an older one.";
  if (invoices)
    return "Only the most recent invoices are listed. Ask support for an older one.";
  if (payments)
    return "Only the most recent payments are listed. Ask support for the receipt of an older one.";
  return "";
}

export function formatBillingPeriod(period) {
  if (typeof period !== "string") return period ?? "";
  const match = /^(\d{4})-(\d{2})$/.exec(period.trim());
  if (!match) return period;
  const year = Number(match[1]);
  const month = Number(match[2]);
  if (month < 1 || month > 12) return period;
  return new Intl.DateTimeFormat("en-US", {
    month: "long",
    year: "numeric",
    timeZone: "UTC",
  }).format(new Date(Date.UTC(year, month - 1, 1)));
}

// ── Current Period Summary ─────────────────────────────────────────────────

// Readable names for Pricing V2 meter keys, used when an invoice line's
// description is a raw meter key (e.g. "sandbox_vcpu_hours"). Unknown
// snake_case keys are turned into words; anything else is shown as-is.
const INVOICE_METER_DISPLAY_NAMES = {
  observe_ingest_gb: "Observe Trace Ingest",
  gateway_logs_gb: "Gateway Log Storage",
  eval_code_checks: "Hosted Code Checks",
  eval_judge_runs: "Hosted Judge Runs",
  protect_checks: "Protect Checks",
  voice_sim_minutes: "Voice Simulation",
  real_call_scoring_minutes: "Real-Call Scoring",
  sandbox_vcpu_hours: "Sandbox Compute (vCPU-hr)",
  sandbox_ram_gib_hours: "Sandbox Memory (GiB-hr)",
  deployment_vcpu_hours: "Deployment Compute (vCPU-hr)",
  deployment_ram_gib_hours: "Deployment Memory (GiB-hr)",
  deployment_edge_requests: "Deployment Edge Requests",
  rl_environment_model_usd: "RL Environments",
  mcp_byo_calls: "MCP Tool Calls",
  mcp_managed_calls: "Managed MCP Calls",
  retention_traces_gb_month: "Extended Trace Retention",
  retention_gateway_logs_gb_month: "Extended Gateway Log Retention",
  retention_eval_results_gb_month: "Extended Eval Results Retention",
  retention_sim_recordings_gb_month: "Extended Simulation Recording Retention",
};

const SNAKE_CASE_KEY_RE = /^[a-z0-9]+(?:_[a-z0-9]+)+$/;

function humanizeMeterKey(raw) {
  const key = String(raw || "").toLowerCase();
  if (INVOICE_METER_DISPLAY_NAMES[key]) return INVOICE_METER_DISPLAY_NAMES[key];
  if (SNAKE_CASE_KEY_RE.test(key)) {
    return key
      .split("_")
      .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
      .join(" ");
  }
  return null;
}

export function formatInvoiceLineDescription(item) {
  const raw = String(item?.description || item?.dimension || "").trim();
  if (!raw) return "Usage charge";
  const whole = humanizeMeterKey(raw);
  if (whole) return whole;
  // Backend format "{dimension} ({meter}): {qty} {unit} ({period})" — show a
  // readable meter name and keep the quantity details.
  const m = raw.match(/^([a-z0-9_]+) \(([a-z0-9_]+)\)(:.*)?$/i);
  if (m) {
    const name = humanizeMeterKey(m[2]) || humanizeMeterKey(m[1]) || m[2];
    return `${name}${m[3] || ""}`;
  }
  return raw;
}

// The plan's own price, as the billing overview sends it from the pricing_v2
// catalog (plan_fee_interval_usd is the catalog monthly or annual price for
// the billing interval). No catalog price, no line: Billing keeps no price
// list of its own to drift from the Plans page. A contract sets its own
// price (shown in the contract card), so a contract org gets no list price.
export function billingPlanPriceLabel(data) {
  if (data?.is_custom_contract || data?.custom_contract?.active) return null;
  const fee = Number(data?.plan_fee_interval_usd);
  if (!(fee > 0)) return null;
  const interval = data?.billing_interval === "annual" ? "yr" : "mo";
  const price = `${fCurrency(fee)}/${interval} minimum`;
  return data?.plan_display_name
    ? `${data.plan_display_name} plan: ${price}`
    : price;
}

function CurrentPeriodSummary({ data }) {
  if (data.plan === "free") {
    return (
      <Section variant="panel">
        <Typography variant="subtitle1" fontWeight={600} mb={1}>
          Current Period
        </Typography>
        <Typography variant="body2" color="text.secondary">
          You&apos;re on the Free plan. No billing this period.
        </Typography>
        <Button
          variant="outlined"
          size="small"
          href="/dashboard/settings/pricing"
          sx={{ mt: 2 }}
        >
          View plans
        </Button>
      </Section>
    );
  }

  const planPrice = billingPlanPriceLabel(data);
  // On these plans `line_items` are last month's older meters, which do not add
  // up to this total.
  const inStatement = hasStatementTotals(data);

  return (
    <Section variant="panel">
      <Stack
        direction="row"
        justifyContent="space-between"
        alignItems="flex-start"
        mb={2}
      >
        <Box>
          <Typography variant="subtitle1" fontWeight={600}>
            Current Period
          </Typography>
          <Typography
            variant="body2"
            color="text.secondary"
            data-testid="billing-current-period"
          >
            {formatBillingPeriod(data.period)}
          </Typography>
          {planPrice && (
            <Typography
              variant="body2"
              color="text.primary"
              mt={0.5}
              data-testid="billing-plan-price"
            >
              {planPrice}
            </Typography>
          )}
          {data.plan_renews_on && (
            <Typography
              variant="body2"
              color="text.secondary"
              data-testid="billing-plan-renews"
            >
              Renews {data.plan_renews_on}
            </Typography>
          )}
        </Box>
        <Box textAlign="right">
          <Typography variant="caption" color="text.secondary">
            Estimated total
          </Typography>
          <Typography variant="h4" fontWeight={600}>
            {fCurrency(data.total || 0)}
          </Typography>
          <ContractPriceNote contract={data.custom_contract} />
        </Box>
      </Stack>

      {inStatement && (
        <>
          <StatementTotalLines overview={data} />
          <Button size="small" href={paths.dashboard.settings.usageSummary}>
            See usage by family
          </Button>
        </>
      )}

      {/* Line items */}
      {!inStatement && data.line_items?.length > 0 && (
        <TableContainer>
          <Table size="small">
            <TableBody>
              {data.line_items.map((item, i) => (
                <TableRow
                  key={`${item.description}-${i}`}
                  sx={{ "&:last-child td": { borderBottom: 0 } }}
                >
                  <TableCell sx={{ pl: 0 }}>
                    <Typography variant="body2">
                      {formatInvoiceLineDescription(item)}
                    </Typography>
                  </TableCell>
                  <TableCell
                    align="right"
                    sx={{ fontVariantNumeric: "tabular-nums", pr: 0 }}
                  >
                    <Typography
                      variant="body2"
                      fontWeight={500}
                      color={item.amount < 0 ? "success.main" : "text.primary"}
                    >
                      {item.amount < 0 ? "-" : ""}
                      {fCurrency(Math.abs(item.amount))}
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
                    {fCurrency(data.total || 0)}
                  </Typography>
                </TableCell>
              </TableRow>
            </TableBody>
          </Table>
        </TableContainer>
      )}
    </Section>
  );
}

CurrentPeriodSummary.propTypes = {
  data: PropTypes.shape({
    plan: PropTypes.string,
    plan_display_name: PropTypes.string,
    plan_fee_interval_usd: PropTypes.number,
    billing_interval: PropTypes.string,
    plan_renews_on: PropTypes.string,
    is_custom_contract: PropTypes.bool,
    custom_contract: PropTypes.object,
    period: PropTypes.string,
    total: PropTypes.number,
    line_items: PropTypes.arrayOf(
      PropTypes.shape({
        description: PropTypes.string,
        amount: PropTypes.number,
      }),
    ),
  }).isRequired,
};

// ── Invoice History ────────────────────────────────────────────────────────

const PLAN_DISPLAY_LABELS = {
  free: "Free",
  developer: "Developer",
  payg: "PAYG",
  team: "Team",
  boost: "Boost",
  business: "Business",
  scale: "Scale",
  enterprise: "Enterprise",
  custom: "Custom",
};

function formatPlanLabel(planKey) {
  if (!planKey || typeof planKey !== "string") return "";
  const trimmed = planKey.trim();
  if (!trimmed) return "";
  const normalized = trimmed.toLowerCase();
  if (PLAN_DISPLAY_LABELS[normalized]) {
    return PLAN_DISPLAY_LABELS[normalized];
  }
  return trimmed.charAt(0).toUpperCase() + trimmed.slice(1);
}

function formatInvoicePlans(inv, detail = null) {
  const rawPlans =
    Array.isArray(detail?.plans) && detail.plans.length > 0
      ? detail.plans
      : Array.isArray(inv?.plans) && inv.plans.length > 0
        ? inv.plans
        : null;
  if (rawPlans) {
    const labels = rawPlans.map(formatPlanLabel).filter(Boolean);
    if (labels.length > 0) {
      return labels.join(" → ");
    }
  }
  if (inv?.kind === "credits") return "Credits";
  const single = formatPlanLabel(detail?.plan ?? inv?.plan);
  return single || "—";
}

// A single payment has one date and no period.
function formatInvoicePeriod({ period_start: start, period_end: end }) {
  return !end || start === end ? start : `${start} — ${end}`;
}

function InvoiceLine({ item, indent }) {
  return (
    <TableRow>
      <TableCell sx={indent ? { pl: 5 } : undefined}>
        <Typography variant="caption">
          {formatInvoiceLineDescription(item)}
        </Typography>
      </TableCell>
      <TableCell sx={{ fontVariantNumeric: "tabular-nums" }} align="right">
        <Typography variant="caption">
          {item.quantity
            ? `${Number(item.quantity).toLocaleString()} ${item.unit || ""}`
            : "—"}
        </Typography>
      </TableCell>
      <TableCell sx={{ fontVariantNumeric: "tabular-nums" }} align="right">
        <Typography variant="caption">
          {item.unit_price ? fCurrency(item.unit_price, true) : "—"}
        </Typography>
      </TableCell>
      <TableCell sx={{ fontVariantNumeric: "tabular-nums" }} align="right">
        <Typography
          variant="caption"
          fontWeight={500}
          color={item.amount < 0 ? "success.main" : "text.primary"}
        >
          {item.amount < 0 ? "-" : ""}
          {fCurrency(Math.abs(item.amount))}
        </Typography>
      </TableCell>
    </TableRow>
  );
}

InvoiceLine.propTypes = {
  item: PropTypes.object.isRequired,
  indent: PropTypes.bool,
};

function InvoiceFamilyLines({ group }) {
  const [open, setOpen] = useState(false);
  const { family, lines, subtotal } = group;
  return (
    <>
      <TableRow data-testid={`invoice-family-${family.key}`}>
        <TableCell colSpan={3}>
          <IconButton
            size="small"
            aria-label={`${open ? "Hide" : "Show"} ${family.label} lines`}
            aria-expanded={open}
            onClick={() => setOpen((shown) => !shown)}
          >
            <Iconify
              icon="solar:alt-arrow-right-linear"
              width={14}
              sx={{ transform: open ? "rotate(90deg)" : "none" }}
            />
          </IconButton>
          <Typography variant="caption" fontWeight={500}>
            {family.label}
          </Typography>
          {family.settlement === "passthrough" && (
            <Typography variant="caption" color="text.secondary">
              {" "}
              billed at cost
            </Typography>
          )}
          {family.settlement === "prepaid" && (
            <Typography variant="caption" color="text.secondary">
              {" "}
              paid from your credit balance
            </Typography>
          )}
        </TableCell>
        <TableCell sx={{ fontVariantNumeric: "tabular-nums" }} align="right">
          <Typography variant="caption" fontWeight={500}>
            {fMoney(subtotal)}
          </Typography>
        </TableCell>
      </TableRow>
      {open &&
        lines.map((item, i) => (
          <InvoiceLine key={`${item.dimension}-${i}`} item={item} indent />
        ))}
    </>
  );
}

InvoiceFamilyLines.propTypes = {
  group: PropTypes.shape({
    family: PropTypes.object.isRequired,
    lines: PropTypes.array.isRequired,
    subtotal: PropTypes.number.isRequired,
  }).isRequired,
};

/** An invoice's lines: usage by family, everything else as it was issued. */
function InvoiceLines({ items }) {
  const grouped = groupInvoiceLines(items);
  const plain = grouped ? grouped.other : items;
  return (
    <>
      {grouped?.families.map((group) => (
        <InvoiceFamilyLines key={group.family.key} group={group} />
      ))}
      {plain.map((item, i) => (
        <InvoiceLine
          key={`${item.line_type}-${item.dimension || ""}-${i}`}
          item={item}
        />
      ))}
    </>
  );
}

InvoiceLines.propTypes = { items: PropTypes.array.isRequired };

function InvoiceRow({ inv }) {
  const [expanded, setExpanded] = useState(false);
  const status = invoiceStatus(inv);
  // Paid invoices keep their Stripe page too (the receipt is on it), so the
  // status decides, not the address.
  const payUrl = NOT_PAYABLE.has(inv.status) ? null : inv.hosted_invoice_url;
  const receiptUrl =
    inv.status === "paid" && inv.total > 0
      ? inv.receipt_url || inv.hosted_invoice_url
      : null;

  const { data: detail, isFetching } = useQuery({
    queryKey: ["v2-invoice-detail", inv.id],
    queryFn: () => axios.get(endpoints.settings.v2.invoiceDetail(inv.id)),
    select: (res) => res.data?.result,
    enabled: expanded,
  });

  const planDisplay = formatInvoicePlans(inv, detail);
  const effectivePlans =
    Array.isArray(detail?.plans) && detail.plans.length > 0
      ? detail.plans
      : Array.isArray(inv?.plans) && inv.plans.length > 0
        ? inv.plans
        : [];

  return (
    <>
      <TableRow
        hover
        sx={{ cursor: "pointer" }}
        onClick={() => setExpanded(!expanded)}
      >
        <TableCell sx={{ width: 30, pr: 0 }}>
          <IconButton size="small">
            <Iconify
              icon={
                expanded
                  ? "solar:alt-arrow-down-linear"
                  : "solar:alt-arrow-right-linear"
              }
              width={18}
            />
          </IconButton>
        </TableCell>
        <TableCell>
          <Typography variant="body2">{formatInvoicePeriod(inv)}</Typography>
          {inv.invoice_number && (
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ whiteSpace: "nowrap", cursor: "text" }}
              // Selecting the number to copy it must not open the row.
              onClick={(event) => event.stopPropagation()}
            >
              {inv.invoice_number}
            </Typography>
          )}
        </TableCell>
        <TableCell>
          <Typography
            variant="body2"
            color={planDisplay === "—" ? "text.secondary" : "text.primary"}
            data-testid={`invoice-plan-${inv.id}`}
          >
            {planDisplay}
          </Typography>
        </TableCell>
        <TableCell sx={{ fontVariantNumeric: "tabular-nums" }} align="right">
          <Typography variant="body2" fontWeight={500}>
            {fCurrency(inv.total)}
          </Typography>
        </TableCell>
        <TableCell align="center">
          <Chip
            icon={<Iconify icon={status.icon} width={14} />}
            label={status.label}
            size="small"
            color={status.color}
            variant="outlined"
          />
        </TableCell>
        <TableCell sx={{ fontVariantNumeric: "tabular-nums" }} align="right">
          {/* Each link holds the invoice's own address, so replay records it
              as a blocked box. */}
          {payUrl && (
            <Button
              {...replayBlockProps()}
              size="small"
              variant="outlined"
              href={payUrl}
              target="_blank"
              rel="noopener noreferrer"
              sx={{ whiteSpace: "nowrap" }}
              onClick={(e) => e.stopPropagation()}
            >
              Pay invoice
            </Button>
          )}
          {receiptUrl && (
            <Button
              {...replayBlockProps()}
              size="small"
              href={receiptUrl}
              target="_blank"
              rel="noopener noreferrer"
              onClick={(e) => e.stopPropagation()}
              aria-label={`Receipt of ${formatInvoicePeriod(inv)}`}
            >
              Receipt
            </Button>
          )}
          {inv.kind === "credits" && !receiptUrl && (
            <Typography variant="caption" color="text.secondary">
              No receipt available
            </Typography>
          )}
          {inv.stripe_pdf_url && (
            <IconButton
              {...replayBlockProps("row-hover-action")}
              size="small"
              href={inv.stripe_pdf_url}
              target="_blank"
              title="Download PDF"
              onClick={(e) => e.stopPropagation()}
            >
              <Iconify icon="solar:download-minimalistic-linear" width={18} />
            </IconButton>
          )}
        </TableCell>
      </TableRow>
      <TableRow>
        <TableCell
          colSpan={6}
          sx={{ py: 0, borderBottom: expanded ? undefined : 0 }}
        >
          <Collapse in={expanded} timeout="auto" unmountOnExit>
            <Box sx={{ py: 2, px: 1 }}>
              {effectivePlans.length > 1 && (
                <Typography
                  variant="caption"
                  color="text.secondary"
                  display="block"
                  mb={1}
                  data-testid={`invoice-proration-plans-${inv.id}`}
                >
                  Plan transition: {planDisplay}
                </Typography>
              )}
              {inv.amount_refunded > 0 && (
                <Typography variant="caption" display="block" mb={1}>
                  {fCurrency(inv.amount_refunded)} was given back.
                </Typography>
              )}
              {inv.payment_id && (
                <Typography variant="caption" display="block" mb={1}>
                  Payment ID {inv.payment_id}
                </Typography>
              )}
              {isFetching ? (
                <Skeleton variant="rounded" height={60} />
              ) : detail?.line_items?.length > 0 ? (
                <Table size="small">
                  <TableHead>
                    <TableRow>
                      <TableCell>Item</TableCell>
                      <TableCell
                        sx={{ fontVariantNumeric: "tabular-nums" }}
                        align="right"
                      >
                        Qty
                      </TableCell>
                      <TableCell
                        sx={{ fontVariantNumeric: "tabular-nums" }}
                        align="right"
                      >
                        Rate
                      </TableCell>
                      <TableCell
                        sx={{ fontVariantNumeric: "tabular-nums" }}
                        align="right"
                      >
                        Amount
                      </TableCell>
                    </TableRow>
                  </TableHead>
                  <TableBody>
                    <InvoiceLines items={detail.line_items} />
                  </TableBody>
                </Table>
              ) : (
                <Typography variant="caption" color="text.secondary">
                  No line item details available.
                </Typography>
              )}
            </Box>
          </Collapse>
        </TableCell>
      </TableRow>
    </>
  );
}

InvoiceRow.propTypes = {
  inv: PropTypes.shape({
    id: PropTypes.string,
    invoice_number: PropTypes.string,
    period_start: PropTypes.string,
    period_end: PropTypes.string,
    plan: PropTypes.string,
    plans: PropTypes.arrayOf(PropTypes.string),
    total: PropTypes.number,
    status: PropTypes.string,
    hosted_invoice_url: PropTypes.string,
    stripe_pdf_url: PropTypes.string,
    kind: PropTypes.string,
    receipt_url: PropTypes.string,
    payment_id: PropTypes.string,
    amount_refunded: PropTypes.number,
    disputed: PropTypes.bool,
  }).isRequired,
};

function InvoiceHistory() {
  const {
    data: history,
    isLoading,
    refetch,
    isRefetching,
  } = useInvoiceHistory();

  if (isLoading) {
    return <Skeleton variant="rounded" height={200} />;
  }

  const invoices = history?.invoices || [];
  const olderText = olderRowsText(history);
  // The payment provider's own invoices, or only card payments, are missing.
  const incomplete = !history || history.incomplete === true;
  const missing = history?.missing === "payments" ? "payments" : "invoices";

  // A list that could not be read must not say "No invoices yet".
  if (incomplete && invoices.length === 0) {
    return (
      <LoadFailedState
        title={`${missing === "payments" ? "Payments" : "Invoices"} couldn't be loaded`}
        onRetry={refetch}
        retrying={isRefetching}
      />
    );
  }

  if (invoices.length === 0) {
    return (
      <Section variant="panel" sx={{ p: 0 }}>
        <EmptyState
          icon="solar:document-text-linear"
          title={
            olderText ? "No recent invoices or payments" : "No invoices yet"
          }
          description={
            olderText || "An invoice appears here as soon as it is issued."
          }
          sx={{ pt: 6, pb: 6 }}
        />
      </Section>
    );
  }

  return (
    <TableContainer
      component={Paper}
      variant="outlined"
      sx={{ borderRadius: 2 }}
    >
      {incomplete && (
        <Alert
          severity="warning"
          action={
            <Button
              color="inherit"
              size="small"
              onClick={() => refetch()}
              disabled={isRefetching}
            >
              Retry
            </Button>
          }
        >
          Some {missing} couldn&apos;t be loaded.
        </Alert>
      )}
      <Table size="small">
        <TableHead>
          <TableRow>
            <TableCell sx={{ width: 30 }} />
            <TableCell>Period</TableCell>
            <TableCell>Plan</TableCell>
            <TableCell
              sx={{ fontVariantNumeric: "tabular-nums" }}
              align="right"
            >
              Amount
            </TableCell>
            <TableCell align="center">Status</TableCell>
            <TableCell
              sx={{ fontVariantNumeric: "tabular-nums" }}
              align="right"
            >
              Actions
            </TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {invoices.map((inv) => (
            <InvoiceRow key={inv.id} inv={inv} />
          ))}
        </TableBody>
      </Table>
      {olderText && (
        <Typography variant="body2" color="text.secondary" sx={{ p: 2 }}>
          {olderText}
        </Typography>
      )}
    </TableContainer>
  );
}

const MANAGED_MODELS_DISABLED_RE =
  /no\s+future\s+agi\s+models|no\s+credit\s+is\s+being\s+spent/i;
const REFUSES_UNTIL_CREDIT_RE =
  /refuses\s+requests|until\s+credit\s+is\s+added|credit\s+balance\s+is\s+empty/i;

/**
 * Suppress contradicting "$0 / gateway refuses requests" credit warnings when
 * the gateway currently serves no Future AGI models ("no credit is being spent").
 */
export function filterContradictingCreditBanners(
  banners,
  { gatewayWarning = null } = {},
) {
  if (!Array.isArray(banners) || banners.length === 0) return [];
  const hasNoManagedModelsNotice =
    gatewayWarning === "managed_models_disabled" ||
    banners.some(
      (b) =>
        b?.code === "managed_models_disabled" ||
        b?.id === "managed_models_disabled" ||
        MANAGED_MODELS_DISABLED_RE.test(String(b?.message || "")),
    );
  if (!hasNoManagedModelsNotice) return banners;
  return banners.filter(
    (b) =>
      b?.code !== "out_of_credit" &&
      b?.code !== "managed_credits_exhausted" &&
      !REFUSES_UNTIL_CREDIT_RE.test(String(b?.message || "")),
  );
}

/**
 * Determine whether an empty/zero-balance Future AGI credit warning should be
 * shown. When `gateway_warning === "managed_models_disabled"` the info banner
 * already explains that no credit is being spent, so showing an out-of-credit
 * refusal warning alongside it would contradict it.
 */
export function shouldShowOutOfCreditBanner(
  summary,
  { purchasePaused = false } = {},
) {
  if (!summary || purchasePaused) return false;
  if (summary.gateway_warning === "managed_models_disabled") return false;
  const raw = summary.available_usd;
  if (raw == null || raw === "") return false;
  const available = Number(raw);
  return Number.isFinite(available) && available <= 0;
}

// ── Main Page ──────────────────────────────────────────────────────────────

export default function BillingPageV2() {
  const {
    platformWalletAvailable,
    creditsError,
    retryCredits,
    creditsRetrying,
  } = useCentralBilling();
  const {
    data: billingData,
    dataUpdatedAt: overviewReadAt,
    isLoading,
    refetch: refetchOverview,
    isRefetching: isRefetchingOverview,
  } = useQuery({
    queryKey: ["v2-billing-overview"],
    queryFn: () => axios.get(endpoints.settings.v2.billingOverview),
    select: (res) => res.data?.result,
    meta: { errorHandled: true },
  });

  const { data: notifications } = useQuery({
    queryKey: ["v2-notifications"],
    queryFn: () => axios.get(endpoints.settings.v2.notifications),
    select: (res) => res.data?.result?.banners || [],
  });

  const {
    data: customBilling,
    isError: customBillingError,
    refetch: refetchCustomBilling,
  } = useCustomBillingSummary(
    Boolean(
      !isLoading &&
        !billingData?.custom_contract &&
        !billingData?.scoped_credits,
    ),
  );

  const [dismissedBanners, setDismissedBanners] = useState(new Set());
  // While the amounts cannot be read, the plan beside them can be a guess.
  const { payment: bankPayment } = useBankPayment(
    billingData?.amounts_unavailable === true ? undefined : billingData,
    overviewReadAt,
  );
  const isBankAwaited = Boolean(bankPayment);
  useEffect(() => {
    if (!isBankAwaited) return undefined;
    const timer = setInterval(refetchOverview, 30_000);
    return () => clearInterval(timer);
  }, [isBankAwaited, refetchOverview]);

  if (isLoading) {
    return (
      <Box>
        <Skeleton variant="text" width={200} height={36} />
        <Skeleton variant="rounded" height={200} sx={{ mt: 2 }} />
        <Skeleton variant="rounded" height={300} sx={{ mt: 3 }} />
      </Box>
    );
  }

  const customContract =
    billingData?.custom_contract ?? customBilling?.custom_contract ?? null;
  const scopedCredits =
    billingData?.scoped_credits ?? customBilling?.scoped_credits ?? null;
  const hasCustomContractOrCredits = Boolean(
    (customContract && customContract.plan_display_name) ||
      (Array.isArray(scopedCredits?.grants) && scopedCredits.grants.length > 0),
  );

  // The last known plan may be named while its amounts cannot be read.
  const knownPlan =
    billingData?.billing_data_unread === true &&
    billingData.plan_unavailable !== true &&
    billingData.plan_display_name;

  const visibleBanners = filterContradictingCreditBanners(notifications, {
    gatewayWarning: billingData?.gateway_warning ?? null,
  }).filter((b) => !dismissedBanners.has(b.id));

  return (
    <Box>
      <PageHeader
        title="Billing"
        description="Manage your billing, view invoices, and update payment methods."
        sx={{ mb: 3 }}
      />

      {/* Alert banners from notifications API */}
      {visibleBanners.length > 0 && (
        <Stack spacing={1} mb={3}>
          {visibleBanners.map((banner) => (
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
                    <Button
                      color="inherit"
                      size="small"
                      href={banner.action.url}
                    >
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

      {bankPayment && (
        <BankPaymentNotice payment={bankPayment} onClose={forgetBankPayment} />
      )}
      <PendingCancelNotice overview={billingData} sx={{ mb: 3 }} />
      <LatePaymentNotice payment={billingData?.late_payment} />

      {/* Custom contract & category-scoped monthly credits */}
      {hasCustomContractOrCredits ? (
        <Box mb={3}>
          <CustomContractAndCreditsCard
            customContract={customContract}
            scopedCredits={scopedCredits}
          />
        </Box>
      ) : customBillingError ? (
        <Box mb={3}>
          <ErrorState
            title="Unable to load custom contract details"
            detail="Retry to refresh your contract and scoped credits."
            onRetry={() => refetchCustomBilling()}
          />
        </Box>
      ) : null}

      {/* Current period cost breakdown. Without its amounts neither a plan
          nor a total is named, unless the server knows the plan. */}
      {billingData && billingData.amounts_unavailable !== true ? (
        <>
          <KeptDataNotMeasured months={billingData.kept_data_not_measured} />
          <CurrentPeriodSummary data={billingData} />
        </>
      ) : (
        <LoadFailedState
          title={
            knownPlan
              ? "Billing data cannot be read at the moment"
              : "Current period couldn't be loaded"
          }
          detail={
            knownPlan
              ? `Your plan is ${knownPlan}. Its amounts appear here when they can be read again.`
              : undefined
          }
          onRetry={refetchOverview}
          retrying={isRefetchingOverview}
        />
      )}

      {/* AI Gateway credits are served by the managed-credits API. The
          central billing availability check keeps this section out of builds
          that do not serve that endpoint. */}
      {platformWalletAvailable && !creditsError && (
        <Box mt={4}>
          <GatewayCreditsSection />
        </Box>
      )}
      {creditsError && (
        <LoadFailedState
          title="AI Gateway credits couldn't be loaded"
          onRetry={retryCredits}
          retrying={creditsRetrying}
          sx={{ mt: 4 }}
        />
      )}

      {/* Automatic credit reload */}
      <Box mt={4}>
        <AutoReloadSettingsCard />
      </Box>

      {/* Monthly spend limit (OME-1822: reads ?suggested_hard_cap=) */}
      <Box mt={4}>
        <SpendLimitCard />
      </Box>

      {/* Usage budgets */}
      <Box mt={4}>
        {/* Budgets on the older meters go on counting for a contract
            organization, so its form is left as it is. The Startup Plan is a
            contract too: next to a paid subscription they no longer count. */}
        <BudgetManager
          isPricingV2={
            billingData?.is_pricing_v2 === true &&
            (!billingData.is_custom_contract ||
              (billingData.plan === "startup" &&
                billingData.is_v2_subscription === true))
          }
          isV2Subscription={billingData?.is_v2_subscription === true}
          keepsOldFreePlan={billingData?.keeps_old_free_plan === true}
        />
      </Box>

      {/* Data retention & log storage */}
      <Box mt={4}>
        <DataRetentionSection plan={billingData?.plan} />
      </Box>

      {/* Invoice history */}
      <Typography
        id="billing-invoices"
        variant="subtitle1"
        fontWeight={600}
        mt={4}
        mb={2}
      >
        Invoice History
      </Typography>
      <InvoiceHistory />

      {/* Payment methods */}
      <Box id="billing-payment-methods" mt={4}>
        <PaymentMethods />
      </Box>

      {/* Billing details */}
      <Box mt={4}>
        <BillingDetails />
      </Box>
    </Box>
  );
}
