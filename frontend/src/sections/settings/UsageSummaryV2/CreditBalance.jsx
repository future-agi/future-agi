import PropTypes from "prop-types";
import { Link, Typography } from "@mui/material";
import { paths } from "src/routes/paths";
import {
  balanceTooltip,
  formatBalance,
} from "../BillingV2/gateway-credits/format";
import { CREDITS_ANCHOR } from "../BillingV2/gateway-credits/links";
import { fMoney } from "./usage-pricing";

/**
 * The credit that is left, with a link to its place on Billing, where credit is
 * added. `setAsideUsd` is what the statement of this month already counts on.
 * Nothing is shown without a known balance, or where the
 * organization neither had credit nor uses managed models.
 */
export default function CreditBalance({ summary, setAsideUsd = 0 }) {
  const available = summary?.available_usd;
  if (available == null || available === "") return null;
  const everCredited = Number(available) > 0 || Number(summary.granted_usd) > 0;
  if (!summary.enabled && !everCredited) return null;
  return (
    <Typography
      variant="body2"
      color="text.secondary"
      mt={0.75}
      data-testid="usage-credit-balance"
    >
      Credit balance:{" "}
      <Link
        href={`${paths.dashboard.settings.billing}#${CREDITS_ANCHOR}`}
        underline="hover"
        title={balanceTooltip(available)}
      >
        {formatBalance(available)} available
      </Link>
      {setAsideUsd > 0 &&
        `, ${fMoney(setAsideUsd)} of it for this month's usage`}
    </Typography>
  );
}

CreditBalance.propTypes = {
  setAsideUsd: PropTypes.number,
  summary: PropTypes.shape({
    available_usd: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
    enabled: PropTypes.bool,
    granted_usd: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  }),
};
