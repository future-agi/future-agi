import React from "react";
import PropTypes from "prop-types";

import ActionDialog from "../actions/ActionDialog";
import DeleteDialog from "./DeleteDialog";
import NewTokenDialog from "./NewTokenDialog";

/** The one dialog of a manage action (manageActions.js), or nothing. */
export default function ManageDialog({ kind, deployment, onClose, onDeleted }) {
  if (!kind) return null;
  if (kind === "token")
    return <NewTokenDialog deployment={deployment} onClose={onClose} />;
  if (kind === "delete")
    return (
      <DeleteDialog
        deployment={deployment}
        onClose={onClose}
        onDeleted={onDeleted}
      />
    );
  return <ActionDialog kind={kind} deployment={deployment} onClose={onClose} />;
}

ManageDialog.propTypes = {
  kind: PropTypes.string,
  deployment: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
  /** After a delete was accepted, once the dialog has closed. */
  onDeleted: PropTypes.func,
};
