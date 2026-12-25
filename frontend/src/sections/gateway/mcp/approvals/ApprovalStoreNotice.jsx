import React from "react";
import PropTypes from "prop-types";
import { Alert, Link } from "@mui/material";

import { APPROVAL_STORE_DOCS_URL } from "./approvalStore";

export function ApprovalStoreLink() {
  return (
    <Link
      href={APPROVAL_STORE_DOCS_URL}
      target="_blank"
      rel="noopener noreferrer"
      color="text.link"
      underline="always"
    >
      How to set it up
    </Link>
  );
}

export default function ApprovalStoreNotice({ severity = "info", children }) {
  return (
    <Alert severity={severity} data-testid="approval-store-missing">
      {children} <ApprovalStoreLink />
    </Alert>
  );
}
ApprovalStoreNotice.propTypes = {
  severity: PropTypes.string,
  children: PropTypes.node,
};
