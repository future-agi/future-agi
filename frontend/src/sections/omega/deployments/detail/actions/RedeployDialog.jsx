import React from "react";
import PropTypes from "prop-types";

import ActionDialog from "./ActionDialog";

export default function RedeployDialog({ deployment, onClose }) {
  return (
    <ActionDialog kind="redeploy" deployment={deployment} onClose={onClose} />
  );
}

RedeployDialog.propTypes = {
  deployment: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
};
