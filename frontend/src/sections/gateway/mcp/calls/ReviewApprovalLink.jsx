import React from "react";
import PropTypes from "prop-types";
import { paths } from "src/routes/paths";

import { approvalHrefOf } from "./toolCalls";
import { PageLink } from "../../components/frame";

export default function ReviewApprovalLink({ call }) {
  const href = approvalHrefOf(call, paths.dashboard.gateway.mcp);
  if (!href) return null;
  return (
    <PageLink
      color="text.link"
      to={href}
      onClick={(event) => event.stopPropagation()}
    >
      Review approval
    </PageLink>
  );
}

ReviewApprovalLink.propTypes = { call: PropTypes.object.isRequired };
