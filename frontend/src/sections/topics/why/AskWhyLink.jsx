import React, { useState } from "react";
import PropTypes from "prop-types";
import { useLocation, useNavigate } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import { Link, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { askAnswered, askStep, askStepWords, askWhyAnswer } from "./askWhy";
import { askExplanationRequest, startExplanation } from "./whyApi";
import { useWhyExplainerFlag } from "./whyExplainerFlag";

// 'Why “No” rose' beside an Ask run's timeline, only when the answer's
// share stepped on a day inside the run (askStep). It explains that
// answer's share across the step the timeline found, over the run's days,
// and the explanation's first crumb leads back to this run. Only with the
// explainer on, for those who can start one.

export default function AskWhyLink({
  projectId,
  taskId,
  question,
  focusAnswer = null,
  summary,
  runWindow,
}) {
  const navigate = useNavigate();
  const location = useLocation();
  const flag = useWhyExplainerFlag();
  const canRun = useCanStartRuns();
  const [busy, setBusy] = useState(false);
  const answer = askWhyAnswer(question?.labels, focusAnswer);
  const step = answer
    ? askStep(summary?.timeline, question?.configId, answer)
    : null;
  const from = Date.parse(runWindow?.[0] ?? "");
  const to = Date.parse(runWindow?.[1] ?? "");
  const ready =
    flag.enabled &&
    canRun &&
    Boolean(step) &&
    Boolean(projectId && taskId && question?.configId) &&
    Number.isFinite(from) &&
    Number.isFinite(to);
  if (!ready) return null;
  const words = askStepWords(answer, step);
  const start = async () => {
    if (busy) return;
    setBusy(true);
    try {
      const started = await startExplanation(
        askExplanationRequest({
          projectId,
          taskId,
          configId: question.configId,
          answer,
          from,
          to,
          at: step.at,
          // A question answered only a few times an hour is read by day.
          rows: askAnswered(summary?.timeline, question.configId),
        }),
      );
      if (started?.id) {
        navigate(paths.dashboard.insightsHub.why(projectId, started.id), {
          state: {
            from: "ask",
            back: `${location.pathname}${location.search}`,
          },
        });
      }
    } catch (err) {
      enqueueSnackbar(
        actionErrorMessage(err, { fallback: "Couldn't explain this step." }),
        { variant: "error" },
      );
    } finally {
      setBusy(false);
    }
  };
  return (
    <Tooltip title={words.tip} arrow describeChild>
      <Link
        component="button"
        type="button"
        variant="s1"
        underline="hover"
        disabled={busy}
        onClick={start}
        data-testid="ask-why-link"
        sx={{ display: "inline-flex", alignItems: "center", gap: 0.5 }}
      >
        <Iconify icon="solar:question-circle-linear" width={14} />
        {words.label}
      </Link>
    </Tooltip>
  );
}

AskWhyLink.propTypes = {
  projectId: PropTypes.string,
  /** The run's task. */
  taskId: PropTypes.string,
  /** The question in view: `{ configId, labels }`. */
  question: PropTypes.object,
  /** The answer in focus, else the question's "No". */
  focusAnswer: PropTypes.string,
  /** The run's summary, with its timeline's bins. */
  summary: PropTypes.object,
  /** The run's days: `[isoStart, isoEnd]`. */
  runWindow: PropTypes.array,
};
