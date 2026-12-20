import React, { useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import Typography from "@mui/material/Typography";
import { useSnackbar } from "notistack";

import { ClosableDialog } from "src/components/custom-dialog";
import { OMEGA_PART } from "src/sections/omega/shell/rollout";
import { switchoverSentence } from "src/sections/omega/shell/switches";
import { useOmegaPart } from "src/sections/omega/shell/useOmegaPart";

import ActionError from "./ActionError";
import ReasonField from "./ReasonField";
import { useDeploymentAction } from "./useDeploymentAction";

function describe(kind, deployment) {
  const name = deployment.name;
  const n = deployment.liveRevision;
  switch (kind) {
    case "stop":
      return {
        title: `Stop ${name}?`,
        body: `Revision ${n} of ${name} stops serving. Requests to its URL are refused until it is resumed.`,
        reason: true,
        label: "Stop deployment",
        pending: "Stopping…",
        done: `Stopped ${name}`,
        color: "error",
      };
    case "resume":
      return {
        title: `Resume ${name}?`,
        body: `${name} starts serving again.`,
        reason: true,
        label: "Resume deployment",
        pending: "Resuming…",
        done: `Resuming ${name}`,
        color: "primary",
      };
    case "restart":
      return {
        title: `Restart revision ${n}?`,
        body: `Revision ${n} restarts with the same bundle and settings.`,
        reason: false,
        label: `Restart revision ${n}`,
        pending: "Restarting…",
        done: `Restarting revision ${n}`,
        color: "primary",
      };
    default:
      return {
        title: `Redeploy revision ${n}?`,
        body: `Revision ${n} is built and deployed again from the same bundle and settings.`,
        reason: false,
        label: `Redeploy revision ${n}`,
        pending: "Redeploying…",
        done: `Redeploying revision ${n}`,
        color: "primary",
      };
  }
}

export default function ActionDialog({ kind, deployment, onClose }) {
  const { enqueueSnackbar } = useSnackbar();
  const [reason, setReason] = useState("");
  const noDowntime = useOmegaPart(OMEGA_PART.DEPLOY_NO_DOWNTIME);
  const copy = describe(kind, deployment);
  const expectedRevision = deployment.liveRevision;

  const action = useDeploymentAction(deployment, kind, {
    onSuccess: () => {
      enqueueSnackbar(copy.done, { variant: "info" });
      onClose();
    },
  });

  const submit = () => {
    if (kind === "stop" || kind === "resume") {
      const text = reason.trim();
      action.start(text ? { reason: text } : {});
    } else if (kind === "restart") {
      action.start({ expectedRevision });
    } else {
      action.start({ revisionId: expectedRevision, expectedRevision });
    }
  };

  return (
    <ClosableDialog
      open
      onClose={action.isPending ? undefined : onClose}
      maxWidth="xs"
      fullWidth
    >
      <DialogTitle sx={{ typography: "m1", fontWeight: 600 }}>
        {copy.title}
      </DialogTitle>
      <DialogContent
        sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
      >
        <Typography typography="s1" color="text.secondary">
          {copy.body}
          {kind === "redeploy" && (
            <>
              {" "}
              <span data-testid="switchover-note">
                {switchoverSentence(noDowntime, deployment.liveRevision)}
              </span>
            </>
          )}
        </Typography>
        {copy.reason && (
          <Box sx={{ pt: 0.5 }}>
            <ReasonField
              value={reason}
              onChange={(next) => {
                // An edited reason is a new decision: the failed send's
                // error (and its Try again with the old key) goes away.
                if (action.error) action.reset();
                setReason(next);
              }}
              disabled={action.isPending}
            />
          </Box>
        )}
        {action.error && (
          <ActionError
            error={action.error}
            kind={kind}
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
          color={copy.color}
          onClick={submit}
          disabled={action.isPending}
          data-testid={`confirm-${kind}`}
        >
          {action.isPending ? copy.pending : copy.label}
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

ActionDialog.propTypes = {
  kind: PropTypes.oneOf(["stop", "resume", "restart", "redeploy"]).isRequired,
  deployment: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
};
