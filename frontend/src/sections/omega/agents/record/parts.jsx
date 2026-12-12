import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Table from "@mui/material/Table";
import TableBody from "@mui/material/TableBody";
import TableCell from "@mui/material/TableCell";
import TableContainer from "@mui/material/TableContainer";
import TableHead from "@mui/material/TableHead";
import TableRow from "@mui/material/TableRow";
import Typography from "@mui/material/Typography";

import { dsRadius, dsTypography } from "src/theme/ds-tokens";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";

export function Section({ title, children }) {
  return (
    <Box
      component="section"
      sx={{ display: "flex", flexDirection: "column", gap: 1 }}
    >
      <Typography
        component="h2"
        sx={{
          ...dsTypography.title_xs,
          fontSize: 13,
          fontWeight: 600,
          color: "text.primary",
        }}
      >
        {title}
      </Typography>
      {children}
    </Box>
  );
}

Section.propTypes = {
  title: PropTypes.string.isRequired,
  children: PropTypes.node,
};

export function DataTable({ label, columns, children }) {
  return (
    <TableContainer
      sx={{
        borderTop: "1px solid",
        borderColor: "divider",
      }}
    >
      <Table size="small" aria-label={label}>
        <TableHead>
          <TableRow>
            {columns.map((column) => (
              <TableCell
                key={column}
                sx={{
                  typography: "s2",
                  fontWeight: 500,
                  color: "text.tertiary",
                  bgcolor: "background.subtle",
                  borderColor: "divider",
                  height: TABLE_HEADER_HEIGHT.default,
                  py: 0.75,
                }}
              >
                {column}
              </TableCell>
            ))}
          </TableRow>
        </TableHead>
        <TableBody
          sx={{
            "& tr": { height: ROW_HEIGHT.default },
            "& td": { borderColor: "divider" },
          }}
        >
          {children}
        </TableBody>
      </Table>
    </TableContainer>
  );
}

DataTable.propTypes = {
  label: PropTypes.string.isRequired,
  columns: PropTypes.arrayOf(PropTypes.string).isRequired,
  children: PropTypes.node,
};

export function Tile({ testId, label, value }) {
  return (
    <Box
      data-testid={testId}
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: `${dsRadius.lg}px`,
        bgcolor: "background.paper",
        px: 2,
        py: 1.5,
        minWidth: 0,
      }}
    >
      <Typography typography="s2" color="text.tertiary">
        {label}
      </Typography>
      <Typography
        sx={{
          ...dsTypography.metric_lg,
          fontSize: 20,
          lineHeight: "28px",
          fontWeight: 600,
          mt: 0.25,
          color: "text.primary",
          fontVariantNumeric: "tabular-nums",
        }}
      >
        {value}
      </Typography>
    </Box>
  );
}

Tile.propTypes = {
  testId: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
  value: PropTypes.node,
};

export function HeaderItem({ label, children }) {
  return (
    <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
      <Typography typography="s2" color="text.secondary">
        {label}
      </Typography>
      <Typography
        component="span"
        typography="s2"
        color="text.primary"
        sx={{
          display: "inline-flex",
          alignItems: "center",
          gap: 0.5,
          overflowWrap: "anywhere",
        }}
      >
        {children}
      </Typography>
    </Box>
  );
}

HeaderItem.propTypes = {
  label: PropTypes.string.isRequired,
  children: PropTypes.node,
};
