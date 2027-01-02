import React, { useId } from "react";
import PropTypes from "prop-types";
import { Button, DialogContentText } from "@mui/material";
import { ConfirmDialog } from "src/components/custom-dialog";

export default function DiscardConnectorDraft({
  kind,
  onKeepEditing,
  onDiscard,
}) {
  const messageId = useId();
  return (
    <ConfirmDialog
      open={Boolean(kind)}
      onClose={onKeepEditing}
      aria-describedby={messageId}
      title={
        kind === "key"
          ? "Discard your unsaved API key changes?"
          : "Discard your unsaved OAuth changes?"
      }
      content={
        <DialogContentText id={messageId}>
          Your changes have not been saved. If you leave now, you will need to
          enter them again.
        </DialogContentText>
      }
      cancelLabel="Keep editing"
      cancelAutoFocus
      action={
        <Button
          variant="contained"
          color="error"
          size="large"
          onClick={onDiscard}
        >
          Discard changes
        </Button>
      }
    />
  );
}

DiscardConnectorDraft.propTypes = {
  kind: PropTypes.oneOf(["key", "oauth"]),
  onKeepEditing: PropTypes.func.isRequired,
  onDiscard: PropTypes.func.isRequired,
};
