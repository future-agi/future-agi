import React from "react";
import PropTypes from "prop-types";

import ActionDialog from "./ActionDialog";

export default function ResumeDialog({ deployment, onClose }) {
  return (
    <ActionDialog kind="resume" deployment={deployment} onClose={onClose} />
  );
}

ResumeDialog.propTypes = {
  deployment: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
};
