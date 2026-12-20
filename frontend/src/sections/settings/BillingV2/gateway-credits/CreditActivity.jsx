import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Divider from "@mui/material/Divider";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";

import { useDeploymentMode } from "src/hooks/useDeploymentMode";

import { hasVisibleWallet } from "../useCentralBilling";
import { useGatewayCreditSummary } from "./api";
import CreditLedger from "./CreditLedger";
import CreditStatement from "./CreditStatement";
import { formatAmount } from "./format";

function Total({ label, value, caption }) {
  return (
    <Box sx={{ minWidth: 0 }}>
      <Typography typography="s2" color="text.secondary">
        {label}
      </Typography>
      <Typography typography="m3" color="text.primary" noWrap>
        {value}
      </Typography>
      {caption && (
        <Typography typography="s3" color="text.secondary">
          {caption}
        </Typography>
      )}
    </Box>
  );
}

Total.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  caption: PropTypes.string,
};

// The cloud Billing page's Credit activity tab: what was credited and spent,
// the ledger and the monthly statement. It reads the credit summary from the
// cache the Credits column already filled, and owns no checkout return.
export default function CreditActivity() {
  const { isCloud } = useDeploymentMode();
  const { data: summary } = useGatewayCreditSummary();
  const pending = Number(summary?.pending_settlement_usd || 0);
  const showTotals = hasVisibleWallet(summary, isCloud);

  return (
    <Stack spacing={2.5} data-testid="credit-activity">
      {showTotals && (
        <Stack direction="row" spacing={4} flexWrap="wrap" useFlexGap>
          <Total
            label="Credited"
            value={formatAmount(summary.granted_usd)}
            caption="Grants and top-ups, after any adjustments"
          />
          <Total label="Spent" value={formatAmount(summary.settled_spend_usd)} />
          {pending > 0 && (
            <Total
              label="Spent, settling"
              value={formatAmount(pending)}
              caption="Charged at the gateway, not yet in the ledger"
            />
          )}
        </Stack>
      )}
      <CreditLedger />
      <Divider />
      <CreditStatement />
    </Stack>
  );
}
