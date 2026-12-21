import React from "react";
import PropTypes from "prop-types";

import GatewayEmptyState from "../../components/GatewayEmptyState";

// A tab whose deployment switch is off: the tab stays in the bar and opens
// this, with the reason and no action (the page cannot turn a deployment
// switch on, and a write must not be offered).
export default function NotAvailableState({ reason }) {
  return (
    <GatewayEmptyState
      icon="lock"
      title="Not available in this deployment"
      description={reason}
    />
  );
}

NotAvailableState.propTypes = { reason: PropTypes.string.isRequired };
