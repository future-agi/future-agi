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
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import HintIcon from "./HintIcon";
import type { GuardrailRow } from "./guardrailRows";

const COLUMN_COUNT = 3;
// "Applies to" folds under the rule name where the table is narrow: on a
// phone, and from md up to lg, where the side nav and the section title column
// sit beside it.
const APPLIES_TO_CELL = {
  display: { xs: "none", sm: "table-cell", md: "none", lg: "table-cell" },
};
const APPLIES_TO_FOLDED = {
  display: { xs: "block", sm: "none", md: "block", lg: "none" },
};

interface GuardrailsTableProps {
  rows: GuardrailRow[];
  /** The State cell for a row. */
  renderState: (row: GuardrailRow) => ReactNode;
  /** Extra content shown under a row, across all columns. */
  renderDetail?: (row: GuardrailRow) => ReactNode;
}

/**
 * The agent's Guardrails as a table: which rule, what it applies to, and its
 * state.
 */
export default function GuardrailsTable({
  rows,
  renderState,
  renderDetail,
}: GuardrailsTableProps) {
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
              sx={{ ...APPLIES_TO_CELL, width: { sm: 160, lg: 180 } }}
            >
              Applies to
            </TableCell>
            <TableCell scope="col" sx={{ width: { xs: 172, sm: 190 } }}>
              State
            </TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {rows.map((row) => {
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
                      <Typography
                        sx={{ typography: "s3", color: "text.secondary" }}
                      >
                        {row.summary}
                      </Typography>
                      <HintIcon text={row.hint} />
                    </Stack>
                    <Typography
                      sx={{
                        typography: "s3",
                        color: "text.secondary",
                        mt: 0.25,
                        ...APPLIES_TO_FOLDED,
                      }}
                      data-testid={`guardrail-applies-to-folded-${row.id}`}
                    >
                      {`Applies to: ${row.appliesTo}`}
                    </Typography>
                  </TableCell>
                  <TableCell sx={{ ...APPLIES_TO_CELL, ...cellSx }}>
                    <Typography sx={{ typography: "s1" }}>
                      {row.appliesTo}
                    </Typography>
                  </TableCell>
                  <TableCell sx={cellSx}>{renderState(row)}</TableCell>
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
          })}
        </TableBody>
      </Table>
    </TableContainer>
  );
}
