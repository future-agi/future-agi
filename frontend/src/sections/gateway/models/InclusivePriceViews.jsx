import React from "react";
import PropTypes from "prop-types";
import { Stack, Typography } from "@mui/material";
import { inclusivePriceRows } from "./inclusivePricing";
import { FactGrid } from "./detail/Section";
import { pricingColumns } from "./detail/pricingColumns";

// Each dimension shows the provider list price per billing unit.
// Inclusive-router views are hidden.
export function InclusivePriceCell({ model }) {
  const rows = inclusivePriceRows(model);
  if (!rows.length) {
    return null;
  }
  return (
    <Stack
      spacing={0.5}
      alignItems="flex-end"
      aria-label="Provider list prices by billing unit"
      sx={{ width: "100%", minWidth: 0, py: 1, whiteSpace: "normal" }}
    >
      {rows.map((row) => (
        <Typography
          key={row.key}
          typography="s2"
          component="span"
          sx={{
            fontVariantNumeric: "tabular-nums",
            overflowWrap: "anywhere",
            lineHeight: 1.4,
          }}
        >
          {`${row.label}: ${row.provider} / ${row.unit}`}
        </Typography>
      ))}
    </Stack>
  );
}

InclusivePriceCell.propTypes = {
  model: PropTypes.object.isRequired,
};

export function InclusivePricingTable({ model }) {
  const rows = inclusivePriceRows(model);
  if (!rows.length) {
    return null;
  }
  return (
    <>
      <FactGrid
        rowData={rows.map((row) => ({
          key: row.key,
          label: `${row.label} (per ${row.unit})`,
          provider: row.provider,
          managed: row.provider,
        }))}
        columnDefs={pricingColumns(true, { inclusive: true })}
      />
      <Typography typography="s2" color="text.secondary" component="p">
        Provider list prices per billing unit. With your own key, your provider
        bills you directly.
      </Typography>
    </>
  );
}

InclusivePricingTable.propTypes = InclusivePriceCell.propTypes;
