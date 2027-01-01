import React, { useId, useMemo, useState } from "react";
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
import { enqueueSnackbar } from "notistack";

import GatewayFilterBar from "src/sections/gateway/components/frame/GatewayFilterBar";

import { downloadCreditCsv, useCreditStatement } from "./api";
import {
  balanceTooltip,
  formatAmount,
  formatBalance,
  monthLabel,
  recentMonths,
} from "./format";
import { otherEntriesOf } from "./statementEntries";

// Every statement credit line (the statement's CREDIT_KINDS), in words.
const CREDIT_LABELS = {
  topup: "Top-ups",
  grant: "Grants",
  refund: "Refunds",
  adjustment: "Adjustments",
  expiry: "Expiries",
  topup_reversal: "Top-up refunds",
  dispute_hold: "Dispute holds",
  dispute_release: "Dispute releases",
};
// A line of a kind this screen has no name for yet still reads as words
// ("promo_clawback" -> "Promo clawback"), never as its key.
const creditLabel = (kind) => {
  if (Object.hasOwn(CREDIT_LABELS, kind)) return CREDIT_LABELS[kind];
  const text = String(kind ?? "")
    .replace(/_/g, " ")
    .trim();
  return text ? text.charAt(0).toUpperCase() + text.slice(1) : "Other";
};

// A calendar month (UTC) of the ledger: opening balance, credits by kind,
// spend by model (the amounts charged), closing balance.
export default function CreditStatement() {
  const titleId = useId();
  const months = useMemo(() => recentMonths(36), []);
  const [month, setMonth] = useState(months[0]);
  const { data, isLoading, isError } = useCreditStatement(month);

  const exportCsv = () =>
    downloadCreditCsv(
      "statement",
      { month },
      `ai-gateway-credit-statement-${month}.csv`,
    ).catch(() =>
      enqueueSnackbar("The statement could not be exported. Try again.", {
        variant: "error",
      }),
    );

  const credits = Object.entries(data?.credits_by_kind || {}).filter(
    ([, amount]) => Number(amount) !== 0,
  );
  const otherEntries = otherEntriesOf(data);

  return (
    <Box
      component="section"
      aria-labelledby={titleId}
      sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
    >
      <Typography id={titleId} typography="s1" fontWeight="fontWeightMedium">
        Monthly statement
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
          label="Month"
          value={month}
          onChange={(event) => setMonth(event.target.value)}
          SelectProps={{
            MenuProps: {
              anchorOrigin: { vertical: "bottom", horizontal: "left" },
              transformOrigin: { vertical: "top", horizontal: "left" },
              PaperProps: {
                sx: {
                  maxHeight: 304,
                  minWidth: 180,
                },
              },
            },
          }}
          sx={{ minWidth: 180 }}
        >
          {months.map((value) => (
            <MenuItem key={value} value={value}>
              {monthLabel(value)}
            </MenuItem>
          ))}
        </TextField>
      </GatewayFilterBar>
      {isLoading && <Skeleton variant="rounded" height={160} />}
      {isError && (
        <Typography typography="s1" color="text.secondary" role="alert">
          The statement could not be loaded.
        </Typography>
      )}
      {data && (
        <TableContainer
          sx={{ border: 1, borderColor: "divider", borderRadius: 1 }}
        >
          <Table size="small">
            <TableHead>
              <TableRow>
                <TableCell>Line</TableCell>
                <TableCell align="right">Requests</TableCell>
                <TableCell align="right">Amount</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              <TableRow>
                <TableCell>Opening balance</TableCell>
                <TableCell />
                <TableCell
                  align="right"
                  title={balanceTooltip(data.opening_balance) ?? undefined}
                >
                  {formatBalance(data.opening_balance)}
                </TableCell>
              </TableRow>
              {credits.map(([kind, amount]) => (
                <TableRow key={kind}>
                  <TableCell>{creditLabel(kind)}</TableCell>
                  <TableCell />
                  <TableCell align="right">{formatAmount(amount)}</TableCell>
                </TableRow>
              ))}
              {(Array.isArray(data.spend_by_model)
                ? data.spend_by_model
                : []
              ).map((line) => (
                <TableRow
                  key={`${line.model || "unknown"}-${Boolean(line.estimated)}`}
                >
                  <TableCell sx={{ overflowWrap: "anywhere" }}>
                    {line.model || "Unknown model"}
                    {line.estimated ? " (estimated)" : ""}
                  </TableCell>
                  <TableCell align="right">{line.count}</TableCell>
                  <TableCell align="right">
                    {formatAmount(-Number(line.spend_usd))}
                  </TableCell>
                </TableRow>
              ))}
              {otherEntries.map(({ label, amount }) => (
                <TableRow key={label}>
                  <TableCell>{label}</TableCell>
                  <TableCell />
                  <TableCell align="right">{formatAmount(amount)}</TableCell>
                </TableRow>
              ))}
              <TableRow sx={{ "& td": { borderBottom: 0, fontWeight: 600 } }}>
                <TableCell>Closing balance</TableCell>
                <TableCell />
                <TableCell
                  align="right"
                  title={balanceTooltip(data.closing_balance) ?? undefined}
                >
                  {formatBalance(data.closing_balance)}
                </TableCell>
              </TableRow>
            </TableBody>
          </Table>
        </TableContainer>
      )}
      {Number(data?.credits_by_kind?.topup) > 0 && (
        <Typography typography="s2" color="text.secondary">
          Receipts for top-ups are in the{" "}
          <Link href="#billing-invoices">invoice history</Link>.
        </Typography>
      )}
    </Box>
  );
}
