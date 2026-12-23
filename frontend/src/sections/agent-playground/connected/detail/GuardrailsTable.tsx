import { Fragment } from "react";
import type { ReactNode } from "react";
import {
  Box,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import ContentSkeleton from "src/components/content-skeleton";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import HintIcon from "./HintIcon";
import type { GuardrailRow } from "./guardrailRows";

const COLUMN_COUNT = 3;
// "Applies to" folds under the rule name on a phone.
const APPLIES_TO_CELL = { display: { xs: "none", sm: "table-cell" } };

interface GuardrailsTableProps {
  rows: GuardrailRow[];
  loading?: boolean;
  /** Error message; when set the table shows the error state. */
  error?: string | null;
  onRetry?: () => unknown;
  /** The State cell. Defaults to the row's state in plain words. */
  renderState?: (row: GuardrailRow) => ReactNode;
  /** Extra content shown under a row, across all columns. */
  renderDetail?: (row: GuardrailRow) => ReactNode;
}

function StateText({ row }: { row: GuardrailRow }) {
  return (
    <Typography
      data-testid={`guardrail-state-${row.id}`}
      sx={{ typography: "s1", fontVariantNumeric: "tabular-nums" }}
    >
      {row.state}
    </Typography>
  );
}

function FullWidthRow({ children }: { children: ReactNode }) {
  return (
    <TableRow>
      <TableCell colSpan={COLUMN_COUNT} sx={{ p: 0, borderBottom: 0 }}>
        {children}
      </TableCell>
    </TableRow>
  );
}

/**
 * The agent's Guardrails as a table: which rule, what it applies to, and its
 * state. Owns its empty, loading and error states under the header.
 */
export default function GuardrailsTable({
  rows,
  loading = false,
  error = null,
  onRetry,
  renderState,
  renderDetail,
}: GuardrailsTableProps) {
  let body: ReactNode;
  if (loading) {
    body = (
      <FullWidthRow>
        <ContentSkeleton rows={2} label="Loading guardrails" />
      </FullWidthRow>
    );
  } else if (error) {
    body = (
      <FullWidthRow>
        <ErrorState
          title="Couldn't load guardrails"
          detail={error}
          onRetry={onRetry}
          sx={{ height: "auto", py: 4 }}
        />
      </FullWidthRow>
    );
  } else if (rows.length === 0) {
    body = (
      <FullWidthRow>
        <EmptyState
          variant="no-results"
          icon="solar:shield-check-linear"
          title="No guardrails yet"
          description="A proposed change is held only to the run budget."
          sx={{ py: 4 }}
        />
      </FullWidthRow>
    );
  } else {
    body = rows.map((row) => {
      const detail = renderDetail?.(row);
      const cellSx = detail ? { borderBottom: 0 } : undefined;
      return (
        <Fragment key={row.id}>
          <TableRow
            hover
            data-testid={`guardrail-row-${row.id}`}
            sx={{ height: ROW_HEIGHT.twoLine }}
          >
            <TableCell component="th" scope="row" sx={cellSx}>
              <Typography sx={{ typography: "s1", fontWeight: 500 }}>
                {row.rule}
              </Typography>
              <Stack
                direction="row"
                alignItems="center"
                spacing={0.5}
                sx={{ mt: 0.25, minWidth: 0 }}
              >
                <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                  {row.summary}
                </Typography>
                <HintIcon text={row.hint} />
              </Stack>
              <Typography
                sx={{
                  typography: "s3",
                  color: "text.secondary",
                  mt: 0.25,
                  display: { xs: "block", sm: "none" },
                }}
              >
                {`Applies to: ${row.appliesTo}`}
              </Typography>
            </TableCell>
            <TableCell sx={{ ...APPLIES_TO_CELL, ...cellSx }}>
              <Typography sx={{ typography: "s1" }}>{row.appliesTo}</Typography>
            </TableCell>
            <TableCell sx={cellSx}>
              {renderState ? renderState(row) : <StateText row={row} />}
            </TableCell>
          </TableRow>
          {detail && (
            <TableRow data-testid={`guardrail-detail-${row.id}`}>
              <TableCell colSpan={COLUMN_COUNT} sx={{ pt: 0 }}>
                <Box sx={{ minWidth: 0 }}>{detail}</Box>
              </TableCell>
            </TableRow>
          )}
        </Fragment>
      );
    });
  }

  return (
    <TableContainer>
      <Table
        size="small"
        aria-label="Guardrails"
        data-testid="guardrails-table"
        sx={{ tableLayout: "fixed", width: "100%" }}
      >
        <TableHead>
          <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
            <TableCell scope="col">Rule</TableCell>
            <TableCell
              scope="col"
              sx={{ ...APPLIES_TO_CELL, width: { sm: 160, md: 180 } }}
            >
              Applies to
            </TableCell>
            <TableCell scope="col" sx={{ width: { xs: 172, sm: 190 } }}>
              State
            </TableCell>
          </TableRow>
        </TableHead>
        <TableBody aria-busy={loading || undefined}>{body}</TableBody>
      </Table>
    </TableContainer>
  );
}
