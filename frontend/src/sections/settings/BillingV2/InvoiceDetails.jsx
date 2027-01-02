import { useState } from "react";
import PropTypes from "prop-types";
import { useQuery } from "@tanstack/react-query";
import {
  Button,
  IconButton,
  Skeleton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import axios, { endpoints } from "src/utils/axios";
import { groupInvoiceLines } from "../UsageSummaryV2/statement-families";
import { fMoney } from "../UsageSummaryV2/usage-pricing";
import { PASS_THROUGH_TEXT } from "../billingUnits";
import {
  formatInvoiceLineDescription,
  hasProviderInvoice,
  invoicePayment,
  invoiceQuantityText,
  invoiceRateTexts,
  linesFromBreakdown,
  linesFromDetail,
  withOtherLine,
} from "./invoiceLines";

const NUMERIC = { fontVariantNumeric: "tabular-nums" };

const signed = (amount) =>
  `${Number(amount) < 0 ? "-" : ""}${fMoney(Math.abs(Number(amount)))}`;

function Amount({ value, strong }) {
  return (
    <Typography
      variant="caption"
      fontWeight={strong ? 600 : 500}
      color={Number(value) < 0 ? "success.main" : "text.primary"}
    >
      {signed(value)}
    </Typography>
  );
}

Amount.propTypes = {
  value: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  strong: PropTypes.bool,
};

function InvoiceLine({ item, indent }) {
  const rates = invoiceRateTexts(item);
  return (
    <TableRow>
      <TableCell sx={indent ? { pl: 5 } : undefined}>
        <Typography variant="caption">
          {formatInvoiceLineDescription(item, { withQuantity: false })}
        </Typography>
      </TableCell>
      <TableCell sx={NUMERIC} align="right">
        <Typography variant="caption">
          {invoiceQuantityText(item) || "—"}
        </Typography>
      </TableCell>
      <TableCell sx={NUMERIC} align="right">
        {(rates.length > 0 ? rates : ["—"]).map((rate) => (
          <Typography key={rate} variant="caption" display="block">
            {rate}
          </Typography>
        ))}
      </TableCell>
      <TableCell sx={NUMERIC} align="right">
        <Amount value={item.amount} />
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
              {PASS_THROUGH_TEXT}
            </Typography>
          )}
          {family.settlement === "prepaid" && (
            <Typography variant="caption" color="text.secondary">
              {" "}
              paid from your credit balance
            </Typography>
          )}
        </TableCell>
        <TableCell sx={NUMERIC} align="right">
          <Amount value={subtotal} />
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

function SummaryRow({ label, amount, strong, testId }) {
  return (
    <TableRow data-testid={testId}>
      <TableCell colSpan={3}>
        <Typography variant="caption" fontWeight={strong ? 600 : 400}>
          {label}
        </Typography>
      </TableCell>
      <TableCell sx={NUMERIC} align="right">
        <Amount value={amount} strong={strong} />
      </TableCell>
    </TableRow>
  );
}

SummaryRow.propTypes = {
  label: PropTypes.string.isRequired,
  amount: PropTypes.number.isRequired,
  strong: PropTypes.bool,
  testId: PropTypes.string,
};

function LinesHead() {
  return (
    <TableHead>
      <TableRow>
        <TableCell>Item</TableCell>
        <TableCell align="right">Quantity</TableCell>
        <TableCell align="right">Rate</TableCell>
        <TableCell align="right">Amount</TableCell>
      </TableRow>
    </TableHead>
  );
}

/**
 * An opened invoice: its lines, then fees, credits and tax, down to the amount
 * that the invoice list shows. The payment provider's own invoice is asked only
 * when our lines do not reach that amount.
 */
export default function InvoiceDetails({ inv, query }) {
  const { data: detail, isFetching, isError, refetch } = query;
  const total = Number(inv.total ?? 0);
  const own = linesFromDetail(total, detail);
  const breakdownUrl = endpoints.settings.v2.invoiceBreakdown?.(inv.id);
  const askProvider = Boolean(
    detail && !own.isComplete && hasProviderInvoice(inv) && breakdownUrl,
  );
  const breakdown = useQuery({
    queryKey: ["v2-invoice-breakdown", breakdownUrl],
    queryFn: () => axios.get(breakdownUrl),
    select: (res) => res.data?.result,
    enabled: askProvider,
    retry: false,
    meta: { errorHandled: true },
  });

  if (isFetching || (askProvider && breakdown.isLoading)) {
    return <Skeleton variant="rounded" height={60} />;
  }
  if (isError) {
    return (
      <Stack direction="row" spacing={1} alignItems="center">
        <Typography variant="caption" color="text.secondary">
          The details of this invoice couldn&apos;t be loaded.
        </Typography>
        <Button size="small" onClick={() => refetch()}>
          Retry
        </Button>
      </Stack>
    );
  }
  const shown = breakdown.data?.groups
    ? linesFromBreakdown(total, breakdown.data, own.items)
    : {
        items: own.items,
        extra: withOtherLine(total, own.items, own.extra),
        meteredUsage: [],
      };
  const payment = invoicePayment(inv, detail?.invoice, breakdown.data);
  // Without a single line, "other charges" would only repeat the total.
  if (own.items.length === 0 && own.extra.length === 0 && !breakdown.data) {
    return (
      <Typography variant="caption" color="text.secondary">
        No line item details available.
      </Typography>
    );
  }
  return (
    <>
      <Table size="small" data-testid={`invoice-lines-${inv.id}`}>
        <LinesHead />
        <TableBody>
          <InvoiceLines items={shown.items} />
          {shown.extra.map((one, index) => (
            <SummaryRow
              key={`${one.label}-${index}`}
              label={one.label}
              amount={one.amount}
            />
          ))}
          <SummaryRow
            label="Total"
            amount={total}
            strong
            testId={`invoice-total-${inv.id}`}
          />
          {payment.balance > 0 && (
            <SummaryRow label="From your balance" amount={-payment.balance} />
          )}
          {payment.balance > 0 && payment.card !== null && (
            <SummaryRow label="Paid by card" amount={payment.card} />
          )}
          {payment.kept > 0 && (
            <SummaryRow
              label="Kept for your next invoice"
              amount={payment.kept}
            />
          )}
        </TableBody>
      </Table>
      {shown.meteredUsage.length > 0 && (
        <>
          <Typography variant="caption" fontWeight={600} component="p" mt={2}>
            Metered usage of the month, before credits and your monthly
            commitment
          </Typography>
          <Table size="small" data-testid={`invoice-metered-usage-${inv.id}`}>
            <LinesHead />
            <TableBody>
              <InvoiceLines items={shown.meteredUsage} />
            </TableBody>
          </Table>
        </>
      )}
    </>
  );
}

InvoiceDetails.propTypes = {
  inv: PropTypes.shape({
    id: PropTypes.string,
    total: PropTypes.number,
  }).isRequired,
  query: PropTypes.shape({
    data: PropTypes.object,
    isFetching: PropTypes.bool,
    isError: PropTypes.bool,
    refetch: PropTypes.func,
  }).isRequired,
};
