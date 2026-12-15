import React from "react";
import PropTypes from "prop-types";

import ActionDialog from "./ActionDialog";

export default function StopDialog({ deployment, onClose }) {
  return <ActionDialog kind="stop" deployment={deployment} onClose={onClose} />;
}

StopDialog.propTypes = {
  deployment: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
};
