import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { Button, Chip, Stack, TextField, Typography } from "@mui/material";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import {
  creditCount,
  creditWords,
} from "src/sections/projects/LLMTracing/InstantEval/page/askFilter";
import { ANSWER_TYPES } from "src/sections/projects/LLMTracing/InstantEval/instantEvalPayloads";
import {
  estimateAsk,
  startAskRun,
} from "src/sections/projects/LLMTracing/InstantEval/useInstantEval";
import { useJevAvailability } from "src/sections/projects/LLMTracing/InstantEval/useJevAvailability";
import {
  CUSTOM,
  datePresetOf,
  makeScope,
  scopeApiFilters,
} from "src/sections/projects/observeScope";
import { isUUID } from "src/utils/utils";
import { useTopicSessions } from "../../api/topicSessionsApi";
import { createdNotice, sessionsText, stepError } from "../CloseLoop";
import ConfirmStepDrawer from "../ConfirmStepDrawer";
import { evalPlan } from "../closeLoopApi";
import { UNIT, createSessionTask, findSessionTask } from "../sessionTasks";
import { cancelEvalRuns, deleteEvalTask, loopKeys } from "./loopApi";
import {
  defaultPassesWhen,
  evalPrefix,
  evalQuestion,
  labelled,
  passesWhenOf,
  projectPerDay,
  seededPassesWhen,
} from "./loopModel";
import { CreatedDrawer, LoopStep } from "./LoopParts";
import { SplitBar } from "./LoopVisuals";

// Step 1, Create eval (topic.js:377-397, 522-563): a yes/no question,
// written from the topic's reported fix, asked of the topic's sessions in
// the window now, then of every new session by a live eval task. It is done
// when that task exists.

const taskPath = (id) => `/dashboard/tasks/${id}`;

function liveNotice(plan) {
  if (!plan) return null;
  if (!plan.population) return "No sessions in this topic in this window.";
  if (plan.creditLimited) return "Not enough credits left for this run.";
  if (!plan.allowed) return "This topic is larger than one run can read.";
  return null;
}

/** A failing and a passing session from the topic, as the eval would mark. */
function Preview({ rows }) {
  const fail = rows.find((row) => row.outcome && row.outcome !== "resolved");
  const pass = rows.find((row) => row.outcome === "resolved");
  const shown = [
    fail && { ...fail, mark: "Fail" },
    pass && { ...pass, mark: "Pass" },
  ].filter(Boolean);
  if (!shown.length) return null;
  return (
    <Stack spacing={0.75} data-testid="eval-preview">
      <Typography variant="s3" color="text.secondary" fontWeight={500}>
        Preview
      </Typography>
      {shown.map((row) => (
        <Stack key={row.unit_id} direction="row" alignItems="center" gap={1}>
          <Chip
            size="small"
            label={row.mark}
            color={row.mark === "Pass" ? "success" : "error"}
            variant="outlined"
          />
          <Typography variant="s1" color="text.secondary" noWrap>
            {row.ask || row.summary || row.unit_id}
          </Typography>
        </Stack>
      ))}
    </Stack>
  );
}
Preview.propTypes = { rows: PropTypes.array.isRequired };

export default function EvalStep({
  n,
  projectId,
  topic,
  lens,
  window,
  units,
  task,
  open,
  onOpen,
  onClose,
  flash = false,
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { user } = useSafeAuthContext();
  // An explanation's Create eval seeds "Passes when" with the line its
  // cause changed (?passes=); otherwise the topic's own default.
  const [params] = useSearchParams();
  const [passesWhen, setPassesWhen] = useState(
    () => seededPassesWhen(params) || defaultPassesWhen(topic, lens),
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [view, setView] = useState(false);
  // A run this drawer started whose live task wasn't saved: trying again
  // only saves the live task, so the sessions aren't read twice.
  const [started, setStarted] = useState(null);
  const saved = task.data;
  const labels = labelled(topic);
  // It answers every new session, so it runs at the project's rate.
  const daily = projectPerDay(topic, window);
  const scope = useMemo(
    () =>
      makeScope({
        unit: UNIT,
        dateOption: CUSTOM,
        window: [window.start, window.end],
      }),
    [window.start, window.end],
  );
  const filters = useMemo(() => scopeApiFilters(scope), [scope]);
  const topicRef = { lens, topic_id: topic.id };
  const estimate = useQuery({
    queryKey: ["topics-live-loop", "estimate", projectId, topic.id, filters],
    enabled: open && Boolean(projectId),
    queryFn: ({ signal }) =>
      estimateAsk({
        projectId,
        unit: UNIT,
        filters,
        topic: topicRef,
        datePreset: datePresetOf(scope.dateOption),
        label: topic.name,
        signal,
      }),
    staleTime: 60_000,
    retry: 1,
    meta: { errorHandled: true },
  });
  const plan = evalPlan(estimate.data);
  // The eval answers on Jev, which runs on the organization's own key: as
  // the Ask composer does, say so before Create eval rather than after.
  const jev = useJevAvailability();
  const keyMissing = !jev.isLoading && !jev.available;
  const examples = useTopicSessions(projectId, topic.id, {
    ...window,
    kind: "examples",
    enabled: open,
  });
  const readKey = loopKeys.eval(projectId, topic.name);
  const question = evalQuestion(topic.name, passesWhen);

  const openView = () => setView(true);
  const confirm = async () => {
    setBusy(true);
    setError(null);
    let phase = "check";
    try {
      // An eval saved since the page read it: nothing new is started.
      const existing = await findSessionTask({
        projectId,
        prefix: evalPrefix(topic.name),
        scopeFilters: [],
        userId: user?.id,
      });
      if (existing) {
        onClose();
        enqueueSnackbar("This topic already has an eval.", {
          variant: "info",
          action: () => (
            <Button color="inherit" size="small" onClick={openView}>
              View in Evals
            </Button>
          ),
        });
        return;
      }
      phase = "start";
      let ran = started;
      if (!ran) {
        ran = await startAskRun({
          projectId,
          unit: UNIT,
          questions: [{ question, answerType: ANSWER_TYPES.YES_NO }],
          topic: topicRef,
          filters,
          sampleSize: plan.size,
          confirm: true,
          confirmedRows: plan.rows,
          datePreset: datePresetOf(scope.dateOption),
          label: topic.name,
        });
        setStarted(ran);
      }
      phase = "find";
      const sessionTask = {
        projectId,
        items: ran.questions,
        scopeFilters: [],
        userId: user?.id,
      };
      const found = await findSessionTask(sessionTask);
      let notice = createdNotice(found?.status);
      if (!found) {
        phase = "create";
        const created = await createSessionTask(sessionTask);
        if (typeof created?.id !== "string" || !isUUID(created.id)) {
          setError(
            "Creation unconfirmed. Check Evals before creating another.",
          );
          return;
        }
        notice = createdNotice(created.matchedStatus);
      }
      onClose();
      setStarted(null);
      const text =
        notice.variant === "success"
          ? `Eval created: “${topic.name}”. It now answers every new ${units.one}.`
          : notice.text;
      enqueueSnackbar(text, {
        variant: notice.variant,
        action: () => (
          <Button color="inherit" size="small" onClick={openView}>
            View in Evals
          </Button>
        ),
      });
    } catch (failure) {
      if (failure?.name === "AskNeedsConfirm") estimate.refetch();
      setError(stepError(failure, phase));
    } finally {
      setBusy(false);
      // Done or not is whatever the task list now says.
      queryClient.invalidateQueries({ queryKey: readKey });
    }
  };

  const undo = async () => {
    await deleteEvalTask(saved);
    // The run it started on the topic's sessions stops too.
    await cancelEvalRuns(projectId, saved);
    await queryClient.invalidateQueries({ queryKey: readKey });
    enqueueSnackbar(
      `Undone. The eval for “${topic.name}” was removed from Evals.`,
      { variant: "success" },
    );
  };

  let meta = `${formatCount(labels.total)} ${units.many}`;
  let tip = `“${topic.name}”, written from ${formatCount(labels.total)} ${units.many} in this topic that Topics labelled pass or fail. Lands in Evals and answers every new ${units.one}.`;
  let onClick = onOpen;
  if (task.isLoading) meta = "Checking…";
  else if (task.isError) {
    meta = "Couldn't check";
    tip = "Click to check again.";
    onClick = () => task.refetch();
  } else if (saved) {
    tip = "Done. Click to view it. Lands in Evals.";
    onClick = openView;
  }

  const rows = [
    { label: "Name", value: topic.name },
    {
      label: "Answers now",
      value: started ? "Started" : plan ? sessionsText(plan) : "–",
    },
    {
      label: "Credits",
      value: started
        ? "Started"
        : !plan
          ? "–"
          : plan.credits == null
            ? "Not billed"
            : creditWords(plan.credits),
    },
    {
      label: "Then",
      value:
        plan?.perAnswer != null
          ? `Every new ${units.one} · ${creditCount(plan.perAnswer)} each`
          : `Every new ${units.one}`,
    },
  ];

  return (
    <>
      <LoopStep
        n={n}
        title="Create eval"
        meta={meta}
        done={Boolean(saved)}
        tip={tip}
        onClick={onClick}
        unavailable={task.isLoading}
        flash={flash}
      />
      {open && (
        <ConfirmStepDrawer
          open
          onClose={onClose}
          title="Create eval"
          subtitle={topic.name}
          projectId={projectId}
          visual={
            labels.total > 0 ? (
              <SplitBar
                label={`${formatCount(labels.total)} labelled ${units.many}`}
                fail={labels.fail}
                pass={labels.pass}
              />
            ) : null
          }
          rows={rows}
          loading={estimate.isLoading}
          loadError={
            estimate.isError ? "The count and credits couldn't be read." : null
          }
          onRetry={() => estimate.refetch()}
          notice={keyMissing ? jev.reason : started ? null : liveNotice(plan)}
          error={error}
          busy={busy}
          confirmLabel="Create eval"
          confirmTip={`It sits in Evals as “${topic.name}” and answers every new ${units.one}.`}
          confirmDisabled={
            keyMissing ||
            !plan ||
            (!started && !plan.allowed) ||
            !passesWhen.trim()
          }
          extraAction={
            keyMissing && jev.settingsPath ? (
              <Button
                size="small"
                color="inherit"
                sx={{ mr: "auto" }}
                onClick={() => navigate(jev.settingsPath)}
              >
                Open AI Providers
              </Button>
            ) : null
          }
          onConfirm={confirm}
          footNote={
            daily != null
              ? `Runs on ~${formatCount(daily)} ${units.many}/day`
              : null
          }
        >
          <TextField
            label="Passes when"
            size="small"
            multiline
            minRows={2}
            value={passesWhen}
            disabled={Boolean(started) || busy}
            inputProps={{ maxLength: 160 }}
            onChange={(event) => setPassesWhen(event.target.value)}
            helperText={`Asked of each ${units.one}: “${question}”`}
          />
          <Preview rows={examples.data?.rows ?? []} />
        </ConfirmStepDrawer>
      )}
      {view && saved && (
        <CreatedDrawer
          open
          onClose={() => setView(false)}
          title={`Eval “${topic.name}”`}
          where="Evals"
          rows={[
            { label: "Name", value: topic.name },
            {
              label: "Passes when",
              value: passesWhenOf(saved.name) || "–",
            },
            { label: "Runs on", value: `Every new ${units.one}` },
            { label: "Status", value: saved.status || "–" },
          ]}
          openLabel="Open in Evals"
          onOpen={() => navigate(taskPath(saved.id))}
          onUndo={undo}
        />
      )}
    </>
  );
}

EvalStep.propTypes = {
  n: PropTypes.number.isRequired,
  projectId: PropTypes.string.isRequired,
  topic: PropTypes.object.isRequired,
  lens: PropTypes.string.isRequired,
  window: PropTypes.object.isRequired,
  units: PropTypes.object.isRequired,
  task: PropTypes.object.isRequired,
  open: PropTypes.bool.isRequired,
  onOpen: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
  flash: PropTypes.bool,
};
