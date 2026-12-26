import React from "react";
import PropTypes from "prop-types";
import { Typography } from "@mui/material";
import { formatUsdCents } from "src/sections/common/format/money";
import { formatUtcDate } from "./contractDates";

/** What the total of the month holds of the price of a contract. A price for
 * several months counts in the month of its invoice only. */
export default function ContractPriceNote({ contract, ...props }) {
  const inTotal = contract?.price_in_total_usd;
  if (typeof inTotal !== "number" || !(contract.contract_price_usd > 0))
    return null;
  const nextInvoice = formatUtcDate(contract.next_invoice_date);
  return (
    <Typography
      variant="caption"
      color="text.secondary"
      display="block"
      data-testid="contract-price-note"
      {...props}
    >
      {inTotal > 0
        ? `Includes the contract price of ${formatUsdCents(inTotal, { grouping: true })}`
        : `Without the contract price${nextInvoice ? `, next invoice ${nextInvoice}` : ""}`}
    </Typography>
  );
}

ContractPriceNote.propTypes = {
  contract: PropTypes.shape({
    contract_price_usd: PropTypes.number,
    next_invoice_date: PropTypes.string,
    price_in_total_usd: PropTypes.number,
  }),
};
