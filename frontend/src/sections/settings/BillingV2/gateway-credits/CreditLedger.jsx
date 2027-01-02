import React, { useId, useMemo, useRef, useState } from "react";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Link from "@mui/material/Link";
import MenuItem from "@mui/material/MenuItem";
import Skeleton from "@mui/material/Skeleton";
import Table from "@mui/material/Table";
import TableBody from "@mui/material/TableBody";
import TableCell from "@mui/material/TableCell";
import TableContainer from "@mui/material/TableContainer";
import TableHead from "@mui/material/TableHead";
import TableRow from "@mui/material/TableRow";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { useInfiniteQuery } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";

import GatewayEmptyState from "src/sections/gateway/components/GatewayEmptyState";
import GatewayFilterBar from "src/sections/gateway/components/frame/GatewayFilterBar";
import GatewayStatusChip from "src/sections/gateway/components/frame/GatewayStatusChip";
import { GATEWAY_MONO } from "src/sections/gateway/utils/fonts";
import { MANAGED_PROVIDER_LABEL } from "src/sections/gateway/utils/providerLabel";
import { replayBlockProps } from "src/utils/replay-block";

import { useInvoiceHistory } from "../useInvoiceHistory";

import { creditKeys, downloadCreditCsv, fetchCreditEntries } from "./api";
import { amountTooltip, formatAmountCell } from "./format";

// Every kind the ledger can write (ManagedCreditEntry.Kind, the entries API's
// ENTRY_KINDS), in words; the Kind filter offers each of them.
const KIND_LABEL = {
  spend: "Spend",
  usage_debit: "Platform usage",
  topup: "Top-up",
  topup_reversal: "Top-up refund",
  grant: "Grant",
  refund: "Refund",
  adjustment: "Adjustment",
  expiry: "Expiry",
  dispute_hold: "Dispute hold",
  dispute_release: "Dispute release",
};
const KINDS = [
  { value: "all", label: "All" },
  ...Object.entries(KIND_LABEL).map(([value, label]) => ({ value, label })),
];
// Money taken back (a refunded top-up, a dispute's hold) is never healthy.
const KIND_TONE = {
  spend: "neutral",
  usage_debit: "neutral",
  topup: "healthy",
  topup_reversal: "warning",
  grant: "healthy",
  refund: "pending",
  adjustment: "warning",
  expiry: "error",
  dispute_hold: "error",
  dispute_release: "pending",
};
// A kind added on the server before this screen names it still reads as
// words ("promo_clawback" -> "Promo clawback"), never as its key.
const asWords = (key) => {
  const text = String(key ?? "")
    .replace(/_/g, " ")
    .trim();
  return text ? text.charAt(0).toUpperCase() + text.slice(1) : "Other";
};
const kindLabel = (kind) =>
  Object.hasOwn(KIND_LABEL, kind) ? KIND_LABEL[kind] : asWords(kind);
const kindTone = (kind) =>
  Object.hasOwn(KIND_TONE, kind) ? KIND_TONE[kind] : "neutral";

const time = (value) => {
  if (!value) return "";
  const ms =
    typeof value === "number"
      ? value > 1e11
        ? value
        : value * 1000
      : Date.parse(value);
  if (!Number.isFinite(ms)) return String(value);
  return new Date(ms).toLocaleString("en-US", {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
};

// Minimum widths sum to 685 px so the ledger fits a 1024-px Billing card
// (with room for a scrollbar), where every column but Model sits at its
// minimum. Time holds a time like "Oct 20, 10:10:05 AM"; Kind holds its
// longest name, "Dispute release", whole in its badge; Amount holds an exact
// signed spend like -$0.000664 in tabular figures; Provider holds "Future AGI".
// Spare width goes to the model id first. Model and Reference show whole on
// hover. A spend's Amount is the one number the organization paid: the charge
// on Future AGI credits.
export const LEDGER_COLUMNS = [
  {
    field: "occurred_at",
    headerName: "Time",
    minWidth: 150,
    valueFormatter: (p) => time(p.value),
    sortable: false,
  },
  {
    field: "kind",
    headerName: "Kind",
    minWidth: 136,
    cellRenderer: (p) => (
      <GatewayStatusChip
        tone={kindTone(p.value)}
        label={kindLabel(p.value)}
        showIcon={false}
      />
    ),
    tooltipValueGetter: (p) => kindLabel(p.value),
  },
  {
    field: "amount_usd",
    headerName: "Amount",
    minWidth: 107,
    type: "rightAligned",
    valueFormatter: (p) => formatAmountCell(p.value),
    tooltipValueGetter: (p) => amountTooltip(p.value),
  },
  {
    field: "model",
    headerName: "Model",
    minWidth: 94,
    flex: 2,
    tooltipField: "model",
  },
  // Every charge in this ledger is a managed call: its provider is Future
  // AGI's, never the upstream the gateway bought it from.
  // A grant or top-up has none.
  {
    colId: "provider",
    headerName: "Provider",
    minWidth: 94,
    valueGetter: (p) => (p.data?.provider ? MANAGED_PROVIDER_LABEL : ""),
  },
  // A call's request, and for a top-up its receipt, or the payment that the
  // receipt can be asked for by.
  {
    field: "request_id",
    headerName: "Reference",
    minWidth: 104,
    tooltipField: "request_id",
    cellRenderer: (p) =>
      p.data.receipt_url ? (
        <Link
          {...replayBlockProps()}
          href={p.data.receipt_url}
          target="_blank"
          rel="noopener noreferrer"
          aria-label={`Receipt of the top-up of ${time(p.data.occurred_at)}`}
        >
          Receipt
        </Link>
      ) : (
        p.value
      ),
    cellStyle: { fontFamily: GATEWAY_MONO },
  },
];

// A short ledger sizes the table to its rows, so one entry does not sit above
// an empty card; past this many rows it scrolls inside a 420-px container, so
// a full page does not stretch Billing.
export const FIT_ROWS = 9;
export const GRID_HEIGHT = 420;

const MIN_TABLE_WIDTH = LEDGER_COLUMNS.reduce(
  (sum, col) => sum + (col.minWidth || 0),
  0,
);

const isPaidTopup = (row) => row.kind === "topup" && Boolean(row.payment_id);

// Every entry in the ledger (KIND_LABEL), newest first, a page at a time;
// CSV of every matching entry.
export default function CreditLedger() {
  const titleId = useId();
  const [choice, setChoice] = useState("all");
  const kind = choice === "all" ? "" : choice;
  const entries = useInfiniteQuery({
    queryKey: creditKeys.entries(kind),
    queryFn: ({ pageParam }) => fetchCreditEntries({ kind, cursor: pageParam }),
    initialPageParam: null,
    getNextPageParam: (page) => page.next_cursor || undefined,
    retry: false,
  });
  // The payment provider makes the receipt, so only the invoice list has it.
  const hasTopup = Boolean(
    entries.data?.pages.some((page) => page.entries?.some(isPaidTopup)),
  );
  const { data: history } = useInvoiceHistory({ enabled: hasTopup });
  const rows = useMemo(() => {
    const receipts = new Map(
      (history?.invoices || [])
        .filter((invoice) => invoice.payment_id && invoice.receipt_url)
        .map((invoice) => [invoice.payment_id, invoice.receipt_url]),
    );
    return (
      entries.data?.pages.flatMap((page) =>
        (page.entries || []).map((row) => ({
          ...row,
          receipt_url: isPaidTopup(row)
            ? receipts.get(row.payment_id)
            : undefined,
          occurred_at:
            row.occurred_at ||
            row.created_at ||
            row.timestamp ||
            row.time ||
            "",
          request_id:
            row.request_id ||
            row.requestId ||
            row.trace_id ||
            row.reference_id ||
            row.payment_id ||
            row.id ||
            "",
        })),
      ) ?? undefined
    );
  }, [entries.data, history]);
  // While a newly picked Kind loads (no rows yet) the table keeps the layout
  // it last settled on, so a long ledger does not shrink to the loading
  // skeleton and grow back. The first load starts sized to its rows.
  const settledFit = useRef(true);
  if (rows) settledFit.current = rows.length <= FIT_ROWS;
  const fitsRows = settledFit.current;
  const isEmpty = !entries.isLoading && rows?.length === 0;

  const exportCsv = () =>
    downloadCreditCsv(
      "entries",
      kind ? { kind } : {},
      "ai-gateway-credit-ledger.csv",
    ).catch(() =>
      enqueueSnackbar("The ledger could not be exported. Try again.", {
        variant: "error",
      }),
    );

  return (
    <Box
      component="section"
      aria-labelledby={titleId}
      sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
    >
      <Typography id={titleId} typography="s1" fontWeight="fontWeightMedium">
        Credit ledger
      </Typography>
      <GatewayFilterBar
        actions={
          <Button variant="outlined" size="small" onClick={exportCsv}>
            Export CSV
          </Button>
        }
      >
        <TextField
          select
          size="small"
          label="Kind"
          value={choice}
          onChange={(event) => setChoice(event.target.value)}
          sx={{ minWidth: 160 }}
        >
          {KINDS.map((option) => (
            <MenuItem key={option.value} value={option.value}>
              {option.label}
            </MenuItem>
          ))}
        </TextField>
      </GatewayFilterBar>
      {entries.isError ? (
        <Typography typography="s1" color="text.secondary" role="alert">
          The ledger could not be loaded.
        </Typography>
      ) : isEmpty ? (
        <GatewayEmptyState
          icon="billing"
          title={kind ? "No entries of this kind" : "No ledger entries yet"}
          description="Grants, top-ups, Future AGI model spend and platform usage paid with credits appear here."
        />
      ) : (
        <TableContainer
          data-testid="credit-ledger-container"
          data-layout={fitsRows ? "auto" : "scroll"}
          sx={{
            border: 1,
            borderColor: "divider",
            borderRadius: "12px",
            overflowX: "auto",
            overflowY: fitsRows ? "visible" : "auto",
            maxHeight: fitsRows ? "none" : `${GRID_HEIGHT}px`,
            height:
              !fitsRows && entries.isLoading ? `${GRID_HEIGHT}px` : "auto",
            minHeight: fitsRows && entries.isLoading ? "150px" : 0,
            bgcolor: "background.paper",
          }}
        >
          <Table
            data-testid="credit-ledger-table"
            size="small"
            stickyHeader={!fitsRows}
            sx={{ minWidth: MIN_TABLE_WIDTH }}
          >
            <TableHead>
              <TableRow>
                {LEDGER_COLUMNS.map((col) => {
                  const colKey = col.field || col.colId;
                  return (
                    <TableCell
                      key={colKey}
                      align={col.type === "rightAligned" ? "right" : "left"}
                      sx={{
                        minWidth: col.minWidth,
                        whiteSpace: "nowrap",
                        fontSize: 11,
                        fontWeight: 600,
                        color: "text.secondary",
                        bgcolor: "background.paper",
                        borderBottom: 1,
                        borderColor: "divider",
                        py: 1.25,
                      }}
                    >
                      {col.headerName}
                    </TableCell>
                  );
                })}
              </TableRow>
            </TableHead>
            <TableBody>
              {entries.isLoading
                ? Array.from({ length: 3 }, (_, idx) => (
                    <TableRow
                      key={`loading-${idx}`}
                      data-testid={
                        idx === 0 ? "credit-ledger-loading" : undefined
                      }
                    >
                      {LEDGER_COLUMNS.map((col) => (
                        <TableCell
                          key={col.field || col.colId}
                          sx={{
                            borderBottom: 1,
                            borderColor: "divider",
                            py: 1.25,
                          }}
                        >
                          <Skeleton variant="text" width="80%" height={18} />
                        </TableCell>
                      ))}
                    </TableRow>
                  ))
                : (rows || []).map((row) => (
                    <TableRow
                      key={row.id}
                      hover
                      sx={{ "&:last-child td": { borderBottom: 0 } }}
                    >
                      {LEDGER_COLUMNS.map((col) => {
                        const colKey = col.field || col.colId;
                        const rawValue = col.valueGetter
                          ? col.valueGetter({ data: row })
                          : row[col.field];
                        const tooltip = col.tooltipValueGetter
                          ? col.tooltipValueGetter({
                              value: rawValue,
                              data: row,
                            })
                          : col.tooltipField
                            ? row[col.tooltipField] || undefined
                            : undefined;
                        const content = col.cellRenderer
                          ? col.cellRenderer({ value: rawValue, data: row })
                          : col.valueFormatter
                            ? col.valueFormatter({ value: rawValue, data: row })
                            : rawValue ?? "";
                        return (
                          <TableCell
                            key={colKey}
                            data-col={colKey}
                            align={
                              col.type === "rightAligned" ? "right" : "left"
                            }
                            title={tooltip || undefined}
                            sx={{
                              minWidth: col.minWidth,
                              whiteSpace: "nowrap",
                              fontSize: 11,
                              color: "text.primary",
                              borderBottom: 1,
                              borderColor: "divider",
                              py: 1,
                              ...(col.type === "rightAligned"
                                ? { fontVariantNumeric: "tabular-nums" }
                                : undefined),
                              ...(col.cellStyle || undefined),
                              ...(col.flex
                                ? {
                                    maxWidth: 260,
                                    overflow: "hidden",
                                    textOverflow: "ellipsis",
                                  }
                                : undefined),
                              ...(colKey === "request_id"
                                ? {
                                    maxWidth: 160,
                                    overflow: "hidden",
                                    textOverflow: "ellipsis",
                                  }
                                : undefined),
                            }}
                          >
                            {content}
                          </TableCell>
                        );
                      })}
                    </TableRow>
                  ))}
            </TableBody>
          </Table>
        </TableContainer>
      )}
      {entries.hasNextPage && (
        <Box>
          <Button
            size="small"
            variant="outlined"
            onClick={() => entries.fetchNextPage()}
            disabled={entries.isFetchingNextPage}
          >
            Load more
          </Button>
        </Box>
      )}
    </Box>
  );
}
