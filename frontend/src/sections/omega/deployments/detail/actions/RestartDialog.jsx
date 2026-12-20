import React from "react";
import PropTypes from "prop-types";

import ActionDialog from "./ActionDialog";

export default function RestartDialog({ deployment, onClose }) {
  return (
    <ActionDialog kind="restart" deployment={deployment} onClose={onClose} />
  );
}

RestartDialog.propTypes = {
  deployment: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
};
