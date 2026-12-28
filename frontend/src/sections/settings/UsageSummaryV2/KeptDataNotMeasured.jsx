import React from "react";
import PropTypes from "prop-types";
import { Alert } from "@mui/material";
import { monthLabel } from "src/sections/settings/BillingV2/gateway-credits/format";

/**
 * Which months of an overview lack the cost of data that is kept longer than the
 * plan includes. Their volume can stay unknown, so the other amounts are shown.
 */
export default function KeptDataNotMeasured({ months }) {
  if (!months?.length) return null;
  return (
    <Alert severity="info" sx={{ mb: 2 }}>
      The amounts below don&apos;t include data you keep longer than your plan
      includes for {months.map(monthLabel).join(", ")}: its volume couldn&apos;t
      be measured.
    </Alert>
  );
}

KeptDataNotMeasured.propTypes = {
  months: PropTypes.arrayOf(PropTypes.string),
};
