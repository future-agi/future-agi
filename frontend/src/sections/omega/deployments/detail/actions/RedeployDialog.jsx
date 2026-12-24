import React, { useId, useRef } from "react";
import PropTypes from "prop-types";
import Button from "@mui/material/Button";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import Typography from "@mui/material/Typography";
import { useSnackbar } from "notistack";

import { ClosableDialog } from "src/components/custom-dialog";

import ActionError from "./ActionError";
import KeepTrafficChoice from "./KeepTrafficChoice";
import { useDeploymentAction } from "./useDeploymentAction";
import { useSwitchover } from "./useSwitchover";

/** Start the live revision again from its own files and settings. */
export default function RedeployDialog({ deployment, onClose }) {
  const { enqueueSnackbar } = useSnackbar();
  const textId = useId();
  const revision = deployment.liveRevision;
  const withSecondCopy = useRef(false);
  const action = useDeploymentAction(deployment, "redeploy", {
    onSuccess: () => {
      enqueueSnackbar(`Redeploying revision ${revision}`, { variant: "info" });
      onClose();
    },
  });
  const switchover = useSwitchover(deployment, revision, action.isPending);

  const submit = () => {
    withSecondCopy.current = switchover.keep;
    action.start({
      revisionId: revision,
      expectedRevision: revision,
      ...switchover.body,
    });
  };

  return (
    <ClosableDialog
      open
      onClose={action.isPending ? undefined : onClose}
      maxWidth="xs"
      fullWidth
      aria-describedby={textId}
    >
      <DialogTitle sx={{ typography: "m1", fontWeight: 600 }}>
        Redeploy revision {revision}?
      </DialogTitle>
      <DialogContent
        sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
      >
        <Typography id={textId} typography="s1" color="text.secondary">
          Revision {revision} starts again with the same files and settings.{" "}
          <span data-testid="switchover-note">{switchover.sentence}</span>
        </Typography>
        {switchover.offered && (
          <KeepTrafficChoice
            checked={switchover.keep}
            disabled={action.isPending}
            onChange={(next) => {
              // A new decision: the failed send's error goes away.
              if (action.error) action.reset();
              switchover.setWanted(next);
            }}
          />
        )}
        {action.error && (
          <ActionError
            error={action.error}
            kind="redeploy"
            withSecondCopy={withSecondCopy.current}
            canSwitchOff={switchover.offered}
            onRetry={action.retry}
            onRefresh={async () => {
              await action.refresh();
              onClose();
            }}
          />
        )}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={onClose}
          disabled={action.isPending}
        >
          Cancel
        </Button>
        <Button
          size="small"
          variant="contained"
          color="primary"
          onClick={submit}
          disabled={action.isPending}
          data-testid="confirm-redeploy"
        >
          {!action.isPending && `Redeploy revision ${revision}`}
          {action.isPending &&
            (switchover.keep ? "Starting a second copy…" : "Redeploying…")}
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

RedeployDialog.propTypes = {
  deployment: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
};
