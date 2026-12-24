import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { Button } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import axios, { endpoints } from "src/utils/axios";
import ConfirmDialog from "src/components/custom-dialog/confirm-dialog";
import { getRequestErrorMessage } from "src/utils/errorUtils";
import {
  deleteOutcomeUnknown,
  deleteOutcomeUnknownMessage,
  deleteTracesLabel,
} from "./traceDelete";

// A refusal (403 for a Viewer, 413 over the cap) shows the server's reason.
// The axios interceptor rejects with the response body spread onto the
// error; DRF puts a permission refusal in `detail`.
function refusalMessage(error) {
  const detail = error?.detail ?? error?.response?.data?.detail;
  if (typeof detail === "string" && detail) return detail;
  return getRequestErrorMessage(error, "Traces could not be deleted. Retry.");
}

/**
 * Confirms, then deletes, the given traces of one project. Nothing is sent
 * until the person presses the confirm button, which names the count; the
 * request carries that count so the server refuses a mismatch.
 * `onOutcomeUnknown` runs when the connection ended before the server's
 * answer: the delete may still be going on, so the caller reads its list again.
 */
export default function DeleteTracesDialog({
  open,
  onClose,
  projectId,
  traceIds,
  traceName,
  onDeleted,
  onOutcomeUnknown,
}) {
  const ids = useMemo(
    () => [...new Set((traceIds || []).filter(Boolean))],
    [traceIds],
  );
  const [deleting, setDeleting] = useState(false);
  const count = ids.length;
  const single = count === 1;
  const confirmLabel = single ? "Delete trace" : deleteTracesLabel(count);
  const subject = single
    ? traceName
      ? `the trace "${traceName}"`
      : "this trace"
    : `${count.toLocaleString()} traces`;
  const owner = single ? "Its" : "Their";

  const confirm = async () => {
    if (deleting || !projectId || count === 0) return;
    setDeleting(true);
    try {
      const { data } = await axios.post(
        endpoints.project.deleteTraces(projectId),
        { trace_ids: ids, confirm_count: count },
      );
      const deleted = data?.deleted_count ?? 0;
      const failed = data?.failed?.length ?? 0;
      let message = `${deleted.toLocaleString()} traces deleted`;
      let variant = "success";
      if (failed) {
        message = `Deleted ${deleted.toLocaleString()} of ${count.toLocaleString()} traces. ${failed.toLocaleString()} could not be deleted; retry them.`;
        variant = "warning";
      } else if (deleted === 0) {
        message = single
          ? "This trace was already deleted."
          : "These traces were already deleted.";
        variant = "info";
      } else if (deleted === 1) {
        message = "Trace deleted";
      }
      enqueueSnackbar(message, { variant });
      onDeleted?.(data);
    } catch (error) {
      if (deleteOutcomeUnknown(error)) {
        enqueueSnackbar(deleteOutcomeUnknownMessage(count), {
          variant: "warning",
        });
        onOutcomeUnknown?.();
        return;
      }
      enqueueSnackbar(refusalMessage(error), { variant: "error" });
    } finally {
      setDeleting(false);
    }
  };

  return (
    <ConfirmDialog
      open={open}
      onClose={deleting ? undefined : onClose}
      closeDisabled={deleting}
      title={single ? "Delete trace" : deleteTracesLabel(count)}
      content={`Delete ${subject}? ${owner} spans, evaluation results, scores and annotations are removed from Observe. This can't be undone.`}
      action={
        <Button
          size="small"
          variant="contained"
          color="error"
          disabled={deleting || count === 0}
          onClick={confirm}
        >
          {confirmLabel}
        </Button>
      }
    />
  );
}

DeleteTracesDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  projectId: PropTypes.string,
  traceIds: PropTypes.arrayOf(PropTypes.string).isRequired,
  traceName: PropTypes.string,
  onDeleted: PropTypes.func,
  onOutcomeUnknown: PropTypes.func,
};
