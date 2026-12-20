import React from "react";
import PropTypes from "prop-types";
import Link from "@mui/material/Link";
import { Link as RouterLink } from "react-router-dom";
import { paths } from "src/routes/paths";

import { approvalHrefOf } from "./toolCalls";

export default function ReviewApprovalLink({ call }) {
  const href = approvalHrefOf(call, paths.dashboard.gateway.mcp);
  if (!href) return null;
  return (
    <Link
      component={RouterLink}
      to={href}
      onClick={(event) => event.stopPropagation()}
      color="text.link"
      typography="s2"
    >
      Review approval
    </Link>
  );
}

ReviewApprovalLink.propTypes = { call: PropTypes.object.isRequired };
