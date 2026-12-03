import PropTypes from "prop-types";
import {
  Button,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
} from "@mui/material";

import { ClosableDialog } from "src/components/custom-dialog";

/*
  Confirms stopping an ask part way; the answers so far are kept. Red is used
  here only, not on the Stop button that opens it. While `answering` is false
  the dialog is closed, so one left open when answering ends closes itself
  and never comes back on its own.
*/
export default function StopAnswerDialog({
  open,
  answering = true,
  stopping = false,
  onCancel,
  onConfirm,
}) {
  return (
    <ClosableDialog
      open={!!open && answering}
      onClose={onCancel}
      maxWidth={false}
      fullWidth
      PaperProps={{ sx: { maxWidth: 400 } }}
    >
      <DialogTitle sx={{ typography: "m2", fontWeight: 600 }}>
        Stop answering?
      </DialogTitle>
      <DialogContent>
        <DialogContentText sx={{ typography: "s2" }}>
          Trials already answered are kept, and those being answered now still
          finish. Trials not started yet are left unread.
        </DialogContentText>
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button onClick={onCancel} sx={{ color: "text.secondary" }}>
          Keep going
        </Button>
        <Button
          variant="contained"
          color="error"
          onClick={onConfirm}
          disabled={stopping}
        >
          {stopping ? "Stopping…" : "Stop"}
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}
StopAnswerDialog.propTypes = {
  open: PropTypes.bool,
  answering: PropTypes.bool,
  stopping: PropTypes.bool,
  onCancel: PropTypes.func.isRequired,
  onConfirm: PropTypes.func.isRequired,
};
