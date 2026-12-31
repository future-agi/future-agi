import React from "react";
import PropTypes from "prop-types";
import { Link } from "@mui/material";
import { Link as RouterLink } from "react-router-dom";

// A saved run is on the page behind the open drawer, so its link opens a new
// tab and the draft stays. The tab is opened with an opener so it starts with a
// copy of this tab's sessionStorage, which pins the organization and workspace.
// The opener link is then cut, as noopener would.
const openInNewTab = (event) => {
  event.preventDefault();
  const tab = window.open(event.currentTarget.href, "_blank");
  if (tab) tab.opener = null;
};

const OpenRunLink = ({ datasetId, runId, children }) => (
  <Link
    component={RouterLink}
    to={`/dashboard/develop/${datasetId}?tab=experiments&run=${runId}`}
    target="_blank"
    onClick={openInNewTab}
  >
    {children}
  </Link>
);
OpenRunLink.propTypes = {
  datasetId: PropTypes.string,
  runId: PropTypes.string.isRequired,
  children: PropTypes.node.isRequired,
};

export default OpenRunLink;
