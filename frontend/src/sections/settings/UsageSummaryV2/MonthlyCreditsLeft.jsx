import PropTypes from "prop-types";
import { Link, Typography } from "@mui/material";
import { paths } from "src/routes/paths";
import { formatUsdCents } from "src/sections/common/format/money";
import { formatUtcMonth } from "../BillingV2/contractDates";

/** What the usage of the running month leaves of the monthly credits. The server
 * names the month only when it knows that. */
export default function MonthlyCreditsLeft({ credits }) {
  if (!credits?.month) return null;
  return (
    <Typography
      variant="body2"
      color="text.secondary"
      mt={0.75}
      data-testid="usage-monthly-credits"
    >
      Monthly credits:{" "}
      <Link href={paths.dashboard.settings.billing} underline="hover">
        {`${formatUsdCents(credits.left_in_month_usd, { grouping: true })} left for ${formatUtcMonth(credits.month)}`}
      </Link>
    </Typography>
  );
}

MonthlyCreditsLeft.propTypes = {
  credits: PropTypes.shape({
    month: PropTypes.string,
    left_in_month_usd: PropTypes.number,
  }),
};
