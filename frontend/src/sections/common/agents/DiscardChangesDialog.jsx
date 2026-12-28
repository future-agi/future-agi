import PropTypes from "prop-types";
import { Button, Typography } from "@mui/material";
import ConfirmDialog from "src/components/custom-dialog/confirm-dialog";

/** Asks before throwing away a kept upload or repository. Cancel has focus, so Enter keeps it. */
export default function DiscardChangesDialog({ open, onCancel, onDiscard }) {
  return (
    <ConfirmDialog
      open={open}
      onClose={onCancel}
      focusCancel
      title="Discard changes?"
      content={
        <Typography sx={{ typography: "s2_1", color: "text.secondary" }}>
          What you added here won&apos;t be kept. You&apos;ll start fresh next
          time.
        </Typography>
      }
      action={
        <Button
          size="small"
          variant="contained"
          color="error"
          onClick={onDiscard}
        >
          Discard
        </Button>
      }
    />
  );
}

DiscardChangesDialog.propTypes = {
  open: PropTypes.bool,
  onCancel: PropTypes.func.isRequired,
  onDiscard: PropTypes.func.isRequired,
};
