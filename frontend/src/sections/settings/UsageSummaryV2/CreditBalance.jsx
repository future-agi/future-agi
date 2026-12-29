import PropTypes from "prop-types";
import { Link, Typography } from "@mui/material";
import { paths } from "src/routes/paths";
import {
  balanceTooltip,
  formatBalance,
} from "../BillingV2/gateway-credits/format";
import { CREDITS_ANCHOR } from "../BillingV2/gateway-credits/links";

/**
 * The AI Gateway credit that is left, with a link to its place on Billing,
 * where credit is added. Nothing is shown without a known balance, or at zero
 * where the organization neither had credit nor uses managed models.
 */
export default function CreditBalance({ summary }) {
  const available = summary?.available_usd;
  if (available == null || available === "") return null;
  // Below zero it is a debt, as after a refund of credit that was used.
  const everCredited =
    Number(available) !== 0 || Number(summary.granted_usd) > 0;
  if (!summary.enabled && !everCredited) return null;
  return (
    <Typography
      variant="body2"
      color="text.secondary"
      mt={0.75}
      data-testid="usage-credit-balance"
    >
      AI Gateway credits:{" "}
      <Link
        href={`${paths.dashboard.settings.billing}#${CREDITS_ANCHOR}`}
        underline="hover"
        title={balanceTooltip(available)}
      >
        {formatBalance(available)} available
      </Link>
    </Typography>
  );
}

CreditBalance.propTypes = {
  summary: PropTypes.shape({
    available_usd: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
    enabled: PropTypes.bool,
    granted_usd: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  }),
};
