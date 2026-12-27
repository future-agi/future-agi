import React, { useId, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Button from "@mui/material/Button";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { useSnackbar } from "notistack";

import { ClosableDialog } from "src/components/custom-dialog";

import { newIdempotencyKey, useDeploymentMutation } from "../../api/queries";
import { forgetAccessToken } from "../../lib/accessTokens";
import { isDeploymentGone } from "../../lib/queryState";
import { DELETE_CONSEQUENCE } from "./manageActions";

/** Somebody else's delete is running: what was asked for is on its way. */
const isBeingDeleted = (error) =>
  error?.code === "deployment_busy" && error.detail?.lifecycle === "deleting";

/** Asks once, says what is lost, and wants the name typed before it acts. */
export default function DeleteDialog({ deployment, onClose, onDeleted }) {
  const { enqueueSnackbar } = useSnackbar();
  const [typed, setTyped] = useState("");
  const key = useRef(null);
  const sending = useRef(false);
  const { id, name } = deployment;
  const bodyId = useId();
  const remove = useDeploymentMutation(
    async (api) => {
      try {
        return await api.remove(id, { idempotencyKey: key.current });
      } catch (error) {
        // Somebody else deleted it a moment ago: what was asked for is done.
        if (isDeploymentGone(error)) return { finished: true };
        if (isBeingDeleted(error)) return { finished: false };
        throw error;
      }
    },
    {
      removes: id,
      onSuccess: ({ finished }) => {
        forgetAccessToken(id);
        enqueueSnackbar(
          finished ? `${name} is deleted` : `${name} is being deleted`,
          { variant: finished ? "success" : "info" },
        );
        onClose();
        onDeleted?.();
      },
      onSettled: () => {
        sending.current = false;
      },
    },
  );
  const submit = (event) => {
    event.preventDefault();
    // A double click is one press.
    if (typed !== name || sending.current) return;
    sending.current = true;
    // A failed delete answers the same key with the same failure, so every
    // press is a new request.
    key.current = newIdempotencyKey("delete");
    remove.mutate();
  };
  return (
    <ClosableDialog
      open
      onClose={remove.isPending ? undefined : onClose}
      maxWidth="xs"
      fullWidth
      aria-describedby={bodyId}
      PaperProps={{ component: "form", onSubmit: submit }}
    >
      <DialogTitle sx={{ typography: "m1", fontWeight: 600 }}>
        Delete {name}?
      </DialogTitle>
      <DialogContent
        sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
      >
        <Typography id={bodyId} typography="s1" color="text.secondary">
          {DELETE_CONSEQUENCE}
        </Typography>
        <TextField
          size="small"
          autoFocus
          label={`Type ${name} to confirm`}
          sx={{ mt: 0.5 }}
          value={typed}
          disabled={remove.isPending}
          onChange={(event) => setTyped(event.target.value)}
          inputProps={{
            "data-testid": "delete-confirm-name",
            autoComplete: "off",
            spellCheck: false,
          }}
        />
        {remove.error && (
          <Alert severity="error" variant="outlined" data-testid="delete-error">
            {remove.error.message}
          </Alert>
        )}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={onClose}
          disabled={remove.isPending}
        >
          Cancel
        </Button>
        <Button
          type="submit"
          size="small"
          variant="contained"
          color="error"
          disabled={typed !== name || remove.isPending}
          data-testid="confirm-delete"
        >
          {remove.isPending ? "Deleting…" : "Delete for good"}
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

DeleteDialog.propTypes = {
  deployment: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
  onDeleted: PropTypes.func,
};
