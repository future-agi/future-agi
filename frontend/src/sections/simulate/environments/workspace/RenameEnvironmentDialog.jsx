import PropTypes from "prop-types";
import { Dialog, DialogTitle } from "@mui/material";
import RenameEnvironmentForm from "./RenameEnvironmentForm";

/**
 * §8 rename dialog. Shared by the workspace header (pencil affordance). The
 * response is the full §6 detail body, so the mutation seeds the detail cache;
 * the form only validates, submits, and surfaces the error inline. It mounts
 * each time the dialog opens, so it always starts from the current name.
 */
export default function RenameEnvironmentDialog({
  open,
  env,
  onClose,
  onSave,
}) {
  return (
    <Dialog open={open} onClose={onClose} fullWidth maxWidth="xs">
      <DialogTitle sx={{ typography: "m2", fontWeight: "fontWeightSemiBold" }}>
        Rename environment
      </DialogTitle>
      <RenameEnvironmentForm env={env} onClose={onClose} onSave={onSave} />
    </Dialog>
  );
}

RenameEnvironmentDialog.propTypes = {
  open: PropTypes.bool,
  env: PropTypes.shape({ id: PropTypes.string, name: PropTypes.string }),
  onClose: PropTypes.func,
  // (name) saves a name that isn't on the server yet, instead of renaming.
  onSave: PropTypes.func,
};
