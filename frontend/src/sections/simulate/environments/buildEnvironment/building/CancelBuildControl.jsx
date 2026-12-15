import PropTypes from "prop-types";
import { useState } from "react";
import { Button, Typography } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import { ConfirmDialog } from "src/components/custom-dialog";
import { useCancelHarnessJob } from "src/api/simulate-environments/cancelBuild";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import ViewerLock from "../../components/ViewerLock";
import { WORKSPACE_COPY } from "../../workspace/workspace.constants";
import { refusalText } from "../../workspace/evals/refusalText";

/**
 * Cancel an in-progress environment build, from the build pane.
 *
 * A build can only be cancelled while it is actually building; once it has
 * failed or finished there is nothing to stop. `building` carries that gate
 * (running && !failure) from BuildingPane, so this renders nothing otherwise —
 * the whole reason the control isn't always on screen.
 *
 * The confirm's dismiss button reads "Cancel" (ConfirmDialog's fixed label), so
 * the destructive action says "Stop build" to keep the two apart.
 */
// Before the design is approved nothing is being built, so the copy names the design.
const COPY = {
  run: {
    button: "Cancel preparation",
    title: "Stop preparing this run?",
    body: "Preparation will stop and no scenarios will run. You can start again from the ready environment.",
    action: "Stop preparation",
    done: "Run preparation cancelled",
  },
  build: {
    button: "Cancel build",
    title: "Stop this build?",
    body: "This build will be cancelled and the environment won't be created. You can start a new build afterwards.",
    action: "Stop build",
    done: "Build canceled",
  },
  design: {
    button: "Cancel design",
    title: "Stop this design?",
    body: "The builder stops and the environment won't be created. You can start a new build afterwards.",
    action: "Stop design",
    done: "Design canceled",
  },
};

export default function CancelBuildControl({
  envId,
  building = false,
  designing = false,
  resumable = false,
  preparingRun = false,
}) {
  const copy = preparingRun ? COPY.run : designing ? COPY.design : COPY.build;
  const [confirming, setConfirming] = useState(false);
  const cancel = useCancelHarnessJob(envId);
  const { canEdit } = useSimulationAccess();

  if (!building || !envId) return null;

  const onConfirm = () => {
    setConfirming(false);
    cancel.mutate(undefined, {
      onSuccess: () => enqueueSnackbar(copy.done, { variant: "success" }),
      // A cancel that fails quietly reads as a dead button, so surface it.
      onError: (error) =>
        enqueueSnackbar(
          refusalText(error, "Couldn't cancel the build. Try again"),
          { variant: "error" },
        ),
    });
  };

  return (
    <>
      <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.cancel}>
        <Button
          size="small"
          variant="outlined"
          color="error"
          disabled={!canEdit || cancel.isPending}
          onClick={() => setConfirming(true)}
          startIcon={<Iconify icon="solar:close-circle-linear" width={15} />}
          sx={{ typography: "s2" }}
        >
          {cancel.isPending ? "Canceling…" : copy.button}
        </Button>
      </ViewerLock>
      <ConfirmDialog
        open={confirming}
        onClose={() => setConfirming(false)}
        title={copy.title}
        content={
          <Typography component="span" sx={{ typography: "s2" }}>
            {resumable && !designing
              ? "The build stops where it is. Try again picks it up in this environment, so you don't need to start a new build."
              : copy.body}
          </Typography>
        }
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            onClick={onConfirm}
            sx={{ paddingX: "24px" }}
          >
            {copy.action}
          </Button>
        }
      />
    </>
  );
}

CancelBuildControl.propTypes = {
  envId: PropTypes.string,
  building: PropTypes.bool,
  designing: PropTypes.bool,
  resumable: PropTypes.bool,
  preparingRun: PropTypes.bool,
};
