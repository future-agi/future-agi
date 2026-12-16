import React, { useState } from "react";
import PropTypes from "prop-types";
import { Button } from "@mui/material";
import { ConfirmDialog } from "src/components/custom-dialog";
import { enqueueSnackbar } from "src/components/snackbar";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import { revertEval } from "./whyApi";

// "Revert eval", from the page's ⋯ menu when the eval itself changed how
// the number is measured: scoring goes back to the version before the
// change, from now on, and past scores stay as they are. The confirmation
// says where it lands first.

export const REVERT_LABEL = "Revert eval";

export function revertContent(name) {
  return `Lands in Evals › ${name}. Scoring goes back to the earlier version from now on. Past scores stay as they are.`;
}

// The toast once the server has pinned the earlier version.
export function revertedToast(done) {
  if (done?.version && done?.lands) {
    return `Scoring went back to ${done.version} in ${done.lands}. Past scores stay as they are.`;
  }
  return "Scoring went back to the earlier version. Past scores stay as they are.";
}

export default function RevertEvalDialog({
  open,
  offer,
  explanationId,
  onClose,
  onReverted,
}) {
  const [busy, setBusy] = useState(false);
  const revert = async () => {
    if (busy) return;
    setBusy(true);
    try {
      const done = await revertEval(explanationId);
      enqueueSnackbar(revertedToast(done), { variant: "success" });
      onReverted?.();
      onClose();
    } catch (err) {
      enqueueSnackbar(
        actionErrorMessage(err, { fallback: "Couldn't revert the eval." }),
        { variant: "error" },
      );
    } finally {
      setBusy(false);
    }
  };
  return (
    <ConfirmDialog
      open={open}
      onClose={busy ? undefined : onClose}
      title={`Revert ${offer.name}?`}
      content={revertContent(offer.name)}
      action={
        <Button
          variant="contained"
          color="primary"
          disabled={busy}
          onClick={revert}
          data-testid="why-revert-eval-confirm"
        >
          Revert
        </Button>
      }
    />
  );
}

RevertEvalDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  /** revertEvalOffer(result): `{ name, label }`. */
  offer: PropTypes.shape({
    name: PropTypes.string.isRequired,
    label: PropTypes.string,
  }).isRequired,
  explanationId: PropTypes.string.isRequired,
  onClose: PropTypes.func.isRequired,
  /** Called once scoring has gone back, so the page reads it again. */
  onReverted: PropTypes.func,
};
