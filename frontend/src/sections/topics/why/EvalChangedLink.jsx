import React, { useState } from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import { Link, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { formatWhen, startExplanation } from "./whyApi";
import { useWhyInTopics } from "./whyList";

// "Why did the eval change?" beside Evals vs users' answer, when the eval
// picked changed its definition inside the view's days (the server's
// `eval_changed`, `{ label, at }`, from the why eval lane). It explains the
// eval's own number over the same days, so the explainer finds the step and
// names the version change. Only with explanations on, for those who can
// start one.

const isText = (value) => typeof value === "string" && value.trim() !== "";

/**
 * The body that explains the eval's number over the view's days, or null
 * without an eval, a change or a window.
 */
export function evalChangeRequest({ projectId, evalId, label, start, end }) {
  if (![projectId, evalId, start, end].every(isText)) return null;
  return {
    project_id: projectId,
    metric: {
      type: "eval_metric",
      id: evalId,
      ...(isText(label) ? { label } : {}),
    },
    start,
    end,
    bucket: "day",
  };
}

/** "Tone v4 started Nov 27. See why the eval changed." */
export function evalChangeTip(changed) {
  const day = formatWhen(changed?.at).split(",")[0];
  const name = isText(changed?.label) ? changed.label.trim() : "A new version";
  return `${name} started${day ? ` ${day}` : ""}. See why the eval changed.`;
}

export default function EvalChangedLink({ scope, evalId, label, changed }) {
  const navigate = useNavigate();
  const why = useWhyInTopics();
  const canRun = useCanStartRuns();
  const [busy, setBusy] = useState(false);
  const body = evalChangeRequest({
    projectId: scope?.project_id,
    evalId,
    label,
    start: scope?.start,
    end: scope?.end,
  });
  if (!why.on || !canRun || !body || !isText(changed?.at)) return null;
  const start = async () => {
    if (busy) return;
    setBusy(true);
    try {
      const started = await startExplanation(body);
      if (started?.id) {
        const page = paths.dashboard.insightsHub.why(
          body.project_id,
          started.id,
        );
        navigate(page, { state: { from: "topics" } });
      }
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
        <Iconify icon="solar:question-circle-linear" width={14} />
        Why did the eval change?
      </Link>
    </Tooltip>
  );
}

EvalChangedLink.propTypes = {
  /** The view's scope: `{ project_id, start, end }`. */
  scope: PropTypes.object,
  /** The eval picked (its config id) and its name. */
  evalId: PropTypes.string,
  label: PropTypes.string,
  /** The server's `eval_changed`: `{ label, at }`, or null. */
  changed: PropTypes.object,
};
