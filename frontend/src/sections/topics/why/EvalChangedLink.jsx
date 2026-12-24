import React, { useState } from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import { Link, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { startExplanation } from "./whyApi";
import { evalChangeRequest, evalChangeTip, savedEvalChange } from "./whyEntry";
import { fetchExplanations, useWhyInTopics } from "./whyList";

// "Why did the eval change?" beside Evals vs users' answer, when the eval
// picked changed its definition inside the view's days (the server's
// `eval_changed`, `{ label, at }`, from the why eval lane). It opens the
// saved explanation of the eval's change; without one, it explains the
// eval's own number over the view's days and a week before the change, so
// the explainer finds the step and names the version change. Only with
// explanations on; starting one is for those who can start runs.

const isText = (value) => typeof value === "string" && value.trim() !== "";
// Said to someone who cannot start an explanation when none is saved.
const NO_SAVED = "No explanation of this eval's change is saved yet.";

export default function EvalChangedLink({ scope, evalId, changed }) {
  const navigate = useNavigate();
  const why = useWhyInTopics();
  const canRun = useCanStartRuns();
  const [busy, setBusy] = useState(false);
  const body = evalChangeRequest({
    projectId: scope?.project_id,
    evalId,
    start: scope?.start,
    end: scope?.end,
    changedAt: changed?.at,
  });
  if (!why.on || !body || !isText(changed?.at)) return null;
  const go = (id) =>
    navigate(paths.dashboard.insightsHub.why(body.project_id, id), {
      state: { from: "topics" },
    });
  // The saved explanation of the eval's change opens; only without one is
  // another started, over days that hold a week before the change.
  const start = async () => {
    if (busy) return;
    setBusy(true);
    try {
      const rows = await fetchExplanations(body.project_id);
      const saved = savedEvalChange(rows, evalId);
      if (saved) {
        go(saved.id);
        return;
      }
      if (!canRun) {
        enqueueSnackbar(NO_SAVED, { variant: "info" });
        return;
      }
      const started = await startExplanation(body);
      if (started?.id) go(started.id);
    } catch (err) {
      enqueueSnackbar(
        actionErrorMessage(err, {
          fallback: "Couldn't explain the eval's change.",
        }),
        { variant: "error" },
      );
    } finally {
      setBusy(false);
    }
  };
  return (
    <Tooltip title={evalChangeTip(changed)} arrow describeChild>
      <Link
        component="button"
        type="button"
        variant="s1"
        underline="hover"
        disabled={busy}
        onClick={start}
        data-testid="why-eval-changed"
        sx={{ display: "inline-flex", alignItems: "center", gap: 0.5 }}
      >
        <Iconify icon="solar:question-circle-linear" width={13} />
        Why did the eval change?
      </Link>
    </Tooltip>
  );
}

EvalChangedLink.propTypes = {
  /** The view's scope: `{ project_id, start, end }`. */
  scope: PropTypes.object,
  /** The eval picked: its config id. */
  evalId: PropTypes.string,
  /** The server's `eval_changed`: `{ label, at }`, or null. */
  changed: PropTypes.object,
};
