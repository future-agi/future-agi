import React, { useId } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Button from "@mui/material/Button";
import CircularProgress from "@mui/material/CircularProgress";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogContentText from "@mui/material/DialogContentText";
import DialogTitle from "@mui/material/DialogTitle";
import IconButton from "@mui/material/IconButton";
import { ClosableDialog } from "src/components/custom-dialog";
import { GatewayIcon } from "../shell/gateway-icons";

// Asks before MCP is turned off for the organization. The page saves the
// same org config write "Turn on MCP" makes, with the off value. A failed
// save keeps this dialog open with the API's message, and MCP stays on.
export default function TurnOffMCPDialog({
  open,
  pending = false,
  error,
  onCancel,
  onConfirm,
}) {
  const titleId = useId();
  const bodyId = useId();
  return (
    <ClosableDialog
      open={open}
      onClose={pending ? undefined : onCancel}
      disableEscapeKeyDown={pending}
      aria-labelledby={titleId}
      aria-describedby={bodyId}
      maxWidth="xs"
      fullWidth
    >
      <DialogTitle id={titleId}>
        Turn off MCP?
      </DialogTitle>
      {pending && (
        <IconButton
          aria-label="Close"
          size="small"
          onClick={onCancel}
          disabled
          sx={{ position: "absolute", top: 12, right: 12, zIndex: 1 }}
        >
          <GatewayIcon name="close" size={16} />
        </IconButton>
      )}
      <DialogContent>
        <DialogContentText id={bodyId}>
          Agents and MCP clients lose their tools until MCP is turned on again,
          but servers, credentials and virtual servers are kept.
        </DialogContentText>
        {error && (
          <Alert severity="error" sx={{ mt: 2 }}>
            {error}
          </Alert>
        )}
      </DialogContent>
      <DialogActions>
        <Button
          variant="outlined"
          color="inherit"
          onClick={onCancel}
          disabled={pending}
        >
          Cancel
        </Button>
        {/* The verb stays on the button while it saves; a spinner shows the
            wait. */}
        <Button
          variant="contained"
          color="error"
          onClick={onConfirm}
          disabled={pending}
          startIcon={
            pending ? <CircularProgress size={14} color="inherit" /> : undefined
          }
        >
          Turn off MCP
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

TurnOffMCPDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  pending: PropTypes.bool,
  error: PropTypes.string,
  onCancel: PropTypes.func.isRequired,
  onConfirm: PropTypes.func.isRequired,
};
