import PropTypes from "prop-types";
import Link from "@mui/material/Link";

import { RouterLink } from "src/routes/components";

import { usePlanPath } from "../lib/usePlanPath";

/** After a sentence about the plan: the way to the plans, for who may change it. */
export default function SeePlans({ testId }) {
  const path = usePlanPath();
  if (!path) return null;
  return (
    <>
      {" "}
      <Link component={RouterLink} href={path} data-testid={testId}>
        See plans
      </Link>
    </>
  );
}

SeePlans.propTypes = { testId: PropTypes.string.isRequired };
