import React, { useId } from "react";
import PropTypes from "prop-types";
import Button from "@mui/material/Button";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import Typography from "@mui/material/Typography";
import { useSnackbar } from "notistack";

import { ClosableDialog } from "src/components/custom-dialog";

import { deleteFailureOf } from "../../lib/holdState";
import { runsWhileStopped } from "../../lib/holdState";
import { isHostOnly } from "../../lib/reach";

import ActionError from "./ActionError";
import { useDeploymentAction } from "./useDeploymentAction";

function describe(kind, deployment) {
  const name = deployment.name;
  const n = deployment.liveRevision;
  // After a delete that failed nobody knows that.
  const kept = deleteFailureOf(deployment)
    ? ""
    : " Its settings, revisions, address and stored runs are kept.";
  switch (kind) {
    case "pause":
      return {
        title: `Pause ${name}?`,
        body: `${name} shuts down and answers no calls until you ${deployment.stopped ? "resume it and start it again" : "start it again"}. Work that is running now may be cut off.${kept}`,
        label: "Pause",
        pending: "Pausing…",
        done: `${name} is being paused`,
        color: "error",
      };
    case "start":
      return {
        title: `Start ${name} again?`,
        body: `Revision ${n} starts with the settings it had. It answers calls again when it is ready, usually in under a minute.`,
        label: "Start again",
        pending: "Starting…",
        done: `${name} is starting again`,
        color: "primary",
      };
    case "resume": {
      const lifted =
        isHostOnly(deployment) && runsWhileStopped(deployment)
        ? `The stop is lifted: the schedules of ${name} run again and it can be changed.`
        : `The stop is lifted and ${name} answers calls again.`;
      return {
        title: `Resume ${name}?`,
        body: deployment.suspended
          ? `The stop is lifted. ${name} stays paused until you start it again.`
          : lifted,
        label: "Resume",
        pending: "Resuming…",
        done: `${name} is resumed`,
        color: "primary",
      };
    }
    case "restart":
    default:
      return {
        title: `Restart revision ${n}?`,
        body: `Revision ${n} restarts with the same files and settings. ${name} may not answer for a short time, and work that is running now may be cut off.`,
        label: `Restart revision ${n}`,
        pending: "Restarting…",
        done: `Restarting revision ${n}`,
        color: "primary",
      };
  }
}

export default function ActionDialog({ kind, deployment, onClose }) {
  const { enqueueSnackbar } = useSnackbar();
  const copy = describe(kind, deployment);
  const expectedRevision = deployment.liveRevision;
  const bodyId = useId();

  const action = useDeploymentAction(deployment, kind, {
    onSuccess: () => {
      enqueueSnackbar(copy.done, { variant: "info" });
      onClose();
    },
  });

  const submit = () => {
    action.start(kind === "resume" ? {} : { expectedRevision });
  };

  return (
    <ClosableDialog
      open
      onClose={action.isPending ? undefined : onClose}
      maxWidth="xs"
      fullWidth
      aria-describedby={bodyId}
    >
      <DialogTitle sx={{ typography: "m1", fontWeight: 600 }}>
        {copy.title}
      </DialogTitle>
      <DialogContent
        sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}
      >
        <Typography id={bodyId} typography="s1" color="text.secondary">
          {copy.body}
        </Typography>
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
  kind: PropTypes.oneOf(["pause", "start", "resume", "restart"]).isRequired,
  deployment: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
};
