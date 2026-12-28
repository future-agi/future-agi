import React from "react";
import { Link, Typography } from "@mui/material";
import { Link as RouterLink } from "react-router-dom";
import { paths } from "src/routes/paths";
import { DETAILS_ANCHOR } from "src/sections/settings/BillingV2/billingDetailsLink";
import { useRawBillingSettings } from "src/sections/settings/BillingV2/useRawBillingSettings";

const ON_THE_INVOICE = ["company", "billing_address1", "tax_id"];

/** Before the payment: company and tax ID cannot be added to an invoice later. */
export default function InvoiceDetailsHint() {
  const { data: details } = useRawBillingSettings();
  if (!details || ON_THE_INVOICE.some((field) => details[field])) return null;

  return (
    <Typography
      variant="caption"
      color="text.secondary"
      data-testid="invoice-details-hint"
    >
      Your invoice will have no company name, address or tax ID.{" "}
      <Link
        component={RouterLink}
        to={`${paths.dashboard.settings.billing}#${DETAILS_ANCHOR}`}
      >
        Add them before you pay
      </Link>
    </Typography>
  );
}
