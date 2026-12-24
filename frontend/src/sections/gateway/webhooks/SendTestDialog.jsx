import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Button,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  MenuItem,
  TextField,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import { replayBlockProps } from "src/utils/replay-block";

import { GATEWAY_MONO } from "../utils/fonts";

// The test flow the empty Deliveries tile opens: pick the webhook (the first
// to start with) and send it a signed test event.
// Focus starts on the picker, so the keyboard lands in the flow it asked for.
// D4: an X at the top right, Cancel on the left and the action on the right.
export default function SendTestDialog({
  open,
  webhooks,
  isPending,
  onClose,
  onSend,
}) {
  const pickInitial = () => webhooks[0]?.id ?? "";
  const [picked, setPicked] = useState(pickInitial);
  const [wasOpen, setWasOpen] = useState(open);
  // Each opening starts again from the first webhook.
  if (open !== wasOpen) {
    setWasOpen(open);
    if (open) setPicked(pickInitial());
  }
  const webhook = webhooks.find((w) => String(w.id) === String(picked));

  return (
    <ClosableDialog
      open={open}
      onClose={onClose}
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 520 } }}
      fullWidth
      aria-describedby="webhook-send-test-description"
    >
      <DialogTitle>Send a test</DialogTitle>
      <DialogContent>
        <DialogContentText id="webhook-send-test-description" mb={2}>
          Sends a signed test event to the webhook&apos;s URL. Its delivery
          appears in Deliveries.
        </DialogContentText>
        <TextField
          select
          fullWidth
          size="small"
          label="Webhook"
          value={webhook ? webhook.id : ""}
          onChange={(event) => setPicked(event.target.value)}
          autoFocus
          helperText={webhook?.url}
          FormHelperTextProps={{
            ...replayBlockProps(),
            sx: { fontFamily: GATEWAY_MONO, overflowWrap: "anywhere", mx: 0 },
          }}
        >
          {webhooks.map((option) => (
            <MenuItem key={option.id} value={option.id}>
              {option.name}
            </MenuItem>
          ))}
        </TextField>
      </DialogContent>
      <DialogActions
        sx={{ "& > .MuiButton-root": { minHeight: { xs: 44, sm: 0 } } }}
      >
        <Button variant="outlined" onClick={onClose}>
          Cancel
        </Button>
        <Button
          variant="contained"
          color="primary"
          disabled={isPending || !webhook}
          onClick={() => webhook && onSend(webhook)}
        >
          {isPending ? "Sending…" : "Send test"}
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

SendTestDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  webhooks: PropTypes.array.isRequired,
  isPending: PropTypes.bool,
  onClose: PropTypes.func.isRequired,
  onSend: PropTypes.func.isRequired,
};
