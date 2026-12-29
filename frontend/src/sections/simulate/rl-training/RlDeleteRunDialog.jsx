import PropTypes from "prop-types";
import { useRef } from "react";
import { enqueueSnackbar } from "notistack";
import { Button } from "@mui/material";
import { ConfirmDialog } from "src/components/custom-dialog";
import {
  useDeleteTrainingRun,
  useDeleteTrainingRuns,
} from "src/api/rl-training/trainingRuns";
import {
  rlErrorDetail,
  runTitle,
} from "src/sections/simulate/environments/workspace/rl/rl.constants";
import { RL_TRAINING_COPY } from "./rlTraining.constants";

const COPY = RL_TRAINING_COPY.delete;

export default function RlDeleteRunDialog({
  open,
  run,
  group,
  many,
  staying = 0,
  offPage = 0,
  onClose,
  onDeleted,
  onRunsChanged,
  onFocusLost,
}) {
  const deleteRun = useDeleteTrainingRun();
  const deleteRuns = useDeleteTrainingRuns();
  const sent = useRef(false);
  const openerLeaves = useRef(false);
  if (!run && !many) return null;
  const deleting = deleteRun.isPending || deleteRuns.isPending;
  const name = run ? runTitle(run) : RL_TRAINING_COPY.runCount(many.count);
  const body = [
    run ? COPY.body : COPY.bodyMany,
    offPage && (run ? COPY.offPageRun : COPY.offPage(offPage)),
    staying && COPY.staying(staying),
  ]
    .filter(Boolean)
    .join(" ");
  const finish = (message, variant) => {
    enqueueSnackbar(message, { variant });
    openerLeaves.current = true;
    onDeleted(run);
  };
  const outcome = {
    onError: (error) => {
      enqueueSnackbar(rlErrorDetail(error) ?? COPY.failed(name), {
        variant: "error",
      });
      if (error?.error !== "runs_changed") return;
      openerLeaves.current = true;
      onRunsChanged();
    },
    onSettled: onClose,
  };
  const confirm = () => {
    if (sent.current) return;
    sent.current = true;
    if (run)
      deleteRun.mutate(
        { envId: group.environmentId, runRef: run.id },
        { ...outcome, onSuccess: () => finish(COPY.done(name), "success") },
      );
    else
      deleteRuns.mutate(many.chosen, {
        ...outcome,
        onSuccess: ({ deleted }) =>
          deleted
            ? finish(COPY.done(RL_TRAINING_COPY.runCount(deleted)), "success")
            : finish(COPY.noneDone, "warning"),
      });
  };
  return (
    <ConfirmDialog
      open={open}
      onClose={() => !deleting && onClose()}
      closeDisabled={deleting}
      TransitionProps={{
        onEnter: () => {
          sent.current = false;
          openerLeaves.current = false;
        },
        onExited: (dialog) => {
          const focused = document.activeElement;
          if (
            openerLeaves.current ||
            focused === document.body ||
            dialog.contains(focused)
          )
            onFocusLost();
        },
      }}
      title={COPY.title(name)}
      content={body}
      action={
        <Button
          size="small"
          variant="contained"
          color="error"
          disabled={deleting}
          onClick={confirm}
        >
          {COPY.action}
        </Button>
      }
    />
  );
}

RlDeleteRunDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  run: PropTypes.object,
  group: PropTypes.object,
  many: PropTypes.shape({
    count: PropTypes.number.isRequired,
    chosen: PropTypes.object.isRequired,
  }),
  staying: PropTypes.number,
  offPage: PropTypes.number,
  onClose: PropTypes.func.isRequired,
  onDeleted: PropTypes.func.isRequired,
  onRunsChanged: PropTypes.func.isRequired,
  onFocusLost: PropTypes.func.isRequired,
};
