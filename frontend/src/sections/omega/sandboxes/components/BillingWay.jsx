import PropTypes from "prop-types";
import Link from "@mui/material/Link";

import { RouterLink } from "src/routes/components";

import { useBillingWay } from "../lib/usePlanPath";

/** After a refusal of billing: the way to put it right, for who may take it. */
export default function BillingWay({ error, testId }) {
  const way = useBillingWay()(error);
  if (!way) return null;
  return (
    <>
      {" "}
      <Link component={RouterLink} href={way.path} data-testid={testId}>
        {way.label}
      </Link>
    </>
  );
}

BillingWay.propTypes = {
  error: PropTypes.object,
  testId: PropTypes.string.isRequired,
};
