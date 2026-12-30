import PropTypes from "prop-types";
import { Link, Typography } from "@mui/material";
import { paths } from "src/routes/paths";
import { formatUsdCents } from "src/sections/common/format/money";
import { formatUtcMonth } from "../BillingV2/contractDates";
import {
  isOneTime,
  leftUntil,
  oneTimeCreditName,
} from "../BillingV2/oneTimeCredits";

function wording(credits, contract) {
  const grants = credits.grants ?? [];
  if (!grants.some(isOneTime))
    return ["Monthly credits", `left for ${formatUtcMonth(credits.month)}`];
  if (!grants.every(isOneTime)) return ["Credits", "left"];
  return [oneTimeCreditName(contract), leftUntil(grants, contract)];
}

/** What the usage of the running month leaves of the credits. The server names the
 * month only when it knows that. */
export default function MonthlyCreditsLeft({ credits, contract }) {
  if (!credits?.month) return null;
  const [name, left] = wording(credits, contract);
  return (
    <Typography
      variant="body2"
      color="text.secondary"
      mt={0.75}
      data-testid="usage-monthly-credits"
    >
      {name}:{" "}
      <Link href={paths.dashboard.settings.billing} underline="hover">
        {`${formatUsdCents(credits.left_in_month_usd, { grouping: true })} ${left}`}
      </Link>
    </Typography>
  );
}

MonthlyCreditsLeft.propTypes = {
  credits: PropTypes.shape({
    month: PropTypes.string,
    left_in_month_usd: PropTypes.number,
    grants: PropTypes.arrayOf(PropTypes.object),
  }),
  contract: PropTypes.object,
};
