import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import {
  DialogTitle,
  DialogContent,
  DialogContentText,
  DialogActions,
  Button,
  CircularProgress,
  IconButton,
  TextField,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";

import { GatewayIcon } from "../shell/gateway-icons";

// The dialog is named by its title and described by its message, so a screen
// reader announces what the confirmation does when focus moves into it.
// Confirm shape (D4): an X at the top right closes (on by default;
// `showClose={false}` opts out), a ghost Cancel (DS ds-btn--ghost) on the left
// and a filled action on the right that keeps its verb label while pending.
// The action is primary by default; a destructive confirm (delete, remove,
// revoke, turn off) passes confirmColor="error" so red marks only real loss.
// `children` render under the message, for detail the message does not carry.
const ConfirmDialog = ({
  open,
  onClose,
  onConfirm,
  onExited,
  title = "Confirm action?",
  message,
  confirmLabel = "Confirm",
  cancelLabel = "Cancel",
  confirmColor = "primary",
  typeToConfirm,
  isLoading = false,
  showClose = true,
  children,
}) => {
  const [confirmText, setConfirmText] = useState("");
  const messageId = `${useId()}-message`;

  const needsTyping = Boolean(typeToConfirm);
  const canConfirm = needsTyping ? confirmText === typeToConfirm : true;

  const handleClose = () => {
    if (isLoading) return;
    setConfirmText("");
    onClose();
  };

  const handleConfirm = () => {
    if (isLoading || !canConfirm) return;
    onConfirm();
    setConfirmText("");
  };

  return (
    <ClosableDialog
      open={open}
      onClose={showClose && !isLoading ? handleClose : undefined}
      disableEscapeKeyDown={isLoading}
      TransitionProps={{ onExited }}
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 720 } }}
      fullWidth
      aria-describedby={message ? messageId : undefined}
    >
      {/* MUI names the dialog by this title; the Close button sits outside
          it so the name stays the title alone. */}
      <DialogTitle sx={showClose ? { pr: 7 } : undefined}>{title}</DialogTitle>
      {showClose && isLoading && (
        <IconButton
          aria-label="Close"
          size="small"
          onClick={handleClose}
          disabled
          sx={{ position: "absolute", top: 12, right: 12, zIndex: 1 }}
        >
          <GatewayIcon name="close" size={16} />
        </IconButton>
      )}
      <DialogContent sx={{ overflowWrap: "anywhere" }}>
        {message && (
          <DialogContentText id={messageId} mb={needsTyping ? 2 : 0}>
            {message}
          </DialogContentText>
        )}
        {needsTyping && (
          <TextField
            fullWidth
            label={`Type "${typeToConfirm}" to confirm`}
            value={confirmText}
            onChange={(e) => setConfirmText(e.target.value)}
            autoFocus
            size="small"
          />
        )}
        {children}
      </DialogContent>
      <DialogActions>
        <Button
          variant="text"
          color="inherit"
          onClick={handleClose}
          disabled={isLoading}
        >
          {cancelLabel}
        </Button>
        <Button
          color={confirmColor}
          variant="contained"
          onClick={handleConfirm}
          disabled={!canConfirm || isLoading}
          aria-busy={isLoading || undefined}
          startIcon={
            isLoading ? (
              <CircularProgress size={14} color="inherit" thickness={5} />
            ) : undefined
          }
        >
          {confirmLabel}
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
};

ConfirmDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  onConfirm: PropTypes.func.isRequired,
  onExited: PropTypes.func,
  title: PropTypes.string,
  message: PropTypes.string,
  confirmLabel: PropTypes.string,
  cancelLabel: PropTypes.string,
  confirmColor: PropTypes.string,
  typeToConfirm: PropTypes.string,
  isLoading: PropTypes.bool,
  showClose: PropTypes.bool,
  children: PropTypes.node,
};

export default ConfirmDialog;
