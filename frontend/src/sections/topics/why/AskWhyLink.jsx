import React, { useState } from "react";
import PropTypes from "prop-types";
import { useLocation, useNavigate } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import { Link, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import { ANSWER_TYPES } from "src/sections/projects/LLMTracing/InstantEval/instantEvalPayloads";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import {
  ASK_MIN_ANSWERS,
  askAnswered,
  askSinceWords,
  askStep,
  askStepWords,
  askWhyAnswer,
  resolutionAnswer,
  resolutionExplanationOf,
  sinceLevels,
} from "./askWhy";
import { useWhyExplanations } from "./whyList";
import {
  CONFIDENCE_WORD,
  askExplanationRequest,
  changeOf,
  startExplanation,
  unitOf,
  useWhyExplanation,
} from "./whyApi";
import { useWhyExplainerFlag } from "./whyExplainerFlag";

// 'Why “No” rose' beside an Ask run's timeline, only when the answer's
// share stepped on a day inside the run (askStep). It explains that
// answer's share across the step the timeline found, over the run's days,
// and the explanation's first crumb leads back to this run. Only with the
// explainer on, for those who can start one.
//
// When no day inside the run stands out, a yes/no question about whether
// the issue was resolved, with 60 or more answers, still links to the
// project's own explanation of its resolution rate, when one found a move
// over the run's last week: "since last week", as the design's fallback
// does, always about the question's "No". That only opens a saved
// explanation.

const DAY_MS = 24 * 3600 * 1000;
const WEEK_MS = 7 * DAY_MS;

// The saved explanation's cause and how sure, from its list row:
// "Cancel subscription · Likely".
function causeLine(row) {
  const cause = String(row?.headline ?? "")
    .split(" · ")[0]
    .trim();
  const sure = CONFIDENCE_WORD[row?.confidence] ?? "";
  return [cause, sure].filter(Boolean).join(" · ");
}

function SinceLastWeekLink({ projectId, answer, row }) {
  const navigate = useNavigate();
  const location = useLocation();
  const detail = useWhyExplanation(row.id);
  const result = detail.data?.result;
  const move = changeOf(result);
  const words = move
    ? askSinceWords(
        answer,
        move,
        sinceLevels(move, unitOf(result)),
        causeLine(row),
      )
    : null;
  if (!words) return null;
  return (
    <Tooltip title={words.tip} arrow describeChild>
      <Link
        component="button"
        type="button"
        variant="s1"
        underline="hover"
        onClick={() =>
          navigate(paths.dashboard.insightsHub.why(projectId, row.id), {
            state: {
              from: "ask",
              back: `${location.pathname}${location.search}`,
            },
          })
        }
        data-testid="ask-why-since"
        sx={{ display: "inline-flex", alignItems: "center", gap: 0.5 }}
      >
        <Iconify icon="solar:question-circle-linear" width={13} />
        {words.label}
      </Link>
    </Tooltip>
  );
}

SinceLastWeekLink.propTypes = {
  projectId: PropTypes.string.isRequired,
  answer: PropTypes.string.isRequired,
  /** The saved explanation's list row. */
  row: PropTypes.object.isRequired,
};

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
  // Of a category question only an answer in focus is asked about.
  const unwanted =
    question?.answerType === ANSWER_TYPES.CATEGORY
      ? null
      : question?.problemAnswer;
  const answer = askWhyAnswer(question?.labels, focusAnswer, unwanted);
  const step = answer
    ? askStep(summary?.timeline, question?.configId, answer)
    : null;
  const from = Date.parse(runWindow?.[0] ?? "");
  const to = Date.parse(runWindow?.[1] ?? "");
  // Without a step, a resolution question reads the project's saved
  // explanations for its own resolution rate.
  const sinceAnswer = resolutionAnswer(question);
  const sinceAsked =
    flag.enabled &&
    !step &&
    Boolean(sinceAnswer && projectId) &&
    Number.isFinite(to) &&
    askAnswered(summary?.timeline, question?.configId) >= ASK_MIN_ANSWERS;
  const saved = useWhyExplanations(projectId, { enabled: sinceAsked });
  // Only one whose days end in the run's last week.
  const since = sinceAsked
    ? resolutionExplanationOf(saved.data, {
        since: to - WEEK_MS,
        until: to + DAY_MS,
      })
    : null;
  const ready =
    flag.enabled &&
    canRun &&
    Boolean(step) &&
    Boolean(projectId && taskId && question?.configId) &&
    Number.isFinite(from) &&
    Number.isFinite(to);
  if (!ready) {
    return since ? (
      <SinceLastWeekLink
        projectId={projectId}
        answer={sinceAnswer}
        row={since}
      />
    ) : null;
  }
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
        <Iconify icon="solar:question-circle-linear" width={13} />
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
