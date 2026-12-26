import React, { useId } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";
import { ROW_HEIGHT } from "src/theme/sizes";
import ProofName from "./ProofName";

// A model change's two groups on the same days: a row per measure, the
// traces without the change on the left and those with it on the right,
// as the also-moved chips read. Nothing shows without a table.

const TITLE = "Models on the same days";
const TIP = "Each measure with and without the change, on the same days";

// The design system's focus ring.
const focusRing = {
  "&:focus-visible": {
    outline: "2px solid",
    outlineColor: "border.focus",
    outlineOffset: 2,
  },
};

const numberSx = {
  textAlign: "right",
  fontVariantNumeric: "tabular-nums",
  whiteSpace: "nowrap",
};

const headSx = {
  textAlign: "right",
  maxWidth: 160,
};

export default function ModelTable({ table }) {
  const titleId = useId();
  if (!table?.rows?.length) return null;
  return (
    <Box data-testid="why-model-table" sx={{ maxWidth: 520 }}>
      <Tooltip title={TIP} describeChild arrow>
        <Typography
          id={titleId}
          variant="s3"
          component="p"
          tabIndex={0}
          sx={{
            color: "text.tertiary",
            mb: 0.5,
            width: "fit-content",
            borderRadius: "4px",
            ...focusRing,
          }}
        >
          {TITLE}
        </Typography>
      </Tooltip>
      <Table size="small" aria-labelledby={titleId}>
        <TableHead>
          <TableRow>
            <TableCell />
            <TableCell scope="col" sx={headSx}>
              <ProofName name={table.withoutName} />
            </TableCell>
            <TableCell scope="col" sx={headSx}>
              <ProofName name={table.withName} />
            </TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {table.rows.map((row) => (
            <TableRow
              key={row.key}
              data-testid="why-model-row"
              sx={{ height: ROW_HEIGHT.default }}
            >
              <TableCell component="th" scope="row">
                {row.label}
              </TableCell>
              <TableCell sx={numberSx}>{row.withoutText}</TableCell>
              <TableCell sx={numberSx}>{row.withText}</TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </Box>
  );
}

ModelTable.propTypes = {
  /** modelTableOf(result, eventId, label). */
  table: PropTypes.shape({
    withName: PropTypes.string.isRequired,
    withoutName: PropTypes.string.isRequired,
    rows: PropTypes.arrayOf(
      PropTypes.shape({
        key: PropTypes.string.isRequired,
        label: PropTypes.string.isRequired,
        withText: PropTypes.string.isRequired,
        withoutText: PropTypes.string.isRequired,
      }),
    ).isRequired,
  }),
};
