import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import {
  Alert,
  Button,
  Chip,
  Link,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { HUB_TABS, hubPath } from "src/sections/insights-hub/insightsHubLinks";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import {
  creditCount,
  creditWords,
} from "src/sections/projects/LLMTracing/InstantEval/page/askFilter";
import { ANSWER_TYPES } from "src/sections/projects/LLMTracing/InstantEval/instantEvalPayloads";
import {
  estimateAsk,
  resumeLiveTask,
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
import { createdNotice, stepError } from "../CloseLoop";
import ConfirmStepDrawer from "../ConfirmStepDrawer";
import { evalPlan } from "../closeLoopApi";
import { createSessionTask } from "../sessionTasks";
import {
  cancelEvalRun,
  deleteEvalTask,
  replaceEvalTask,
  useProjectWeek,
  useRefreshLoop,
} from "./loopApi";
import {
  SHORT,
  VIEW_MS,
  answeredWords,
  capital,
  caseCounts,
  caseResult,
  counted,
  defaultPassesWhen,
  evalName,
  evalQuestion,
  makerWords,
  passesWhenOf,
  projectPerDay,
  seededPassesWhen,
  underADay,
} from "./loopModel";
import { CreatedDrawer, LoopStep, useTile } from "./LoopParts";
import { SplitBar } from "./LoopVisuals";

// Step 1, Create eval (topic.js:377-397, 522-563): a yes/no question, asked
// of the topic's sessions in the window now, then of every new session by a live eval task. It is done
// while that task answers. On a project that counts runs or calls it asks
// each trace. It watches the whole topic from now on, so a filter on the
// page closes the step, as it closes Track.

const taskPath = (id) => `/dashboard/tasks/${id}`;
const answersPath = (projectId, runId, unit) =>
  `${hubPath(projectId, HUB_TABS.ASK)}?${new URLSearchParams({ run: runId, unit })}`;
const PASSES_CHARS = 160;

function liveNotice(plan, units) {
  if (!plan) return null;
  if (!plan.population) return `No ${units.many} in this topic in this window.`;
  if (plan.creditLimited) return "Not enough credits left for this run.";
  if (!plan.allowed) return "This topic is larger than one run can read.";
  return null;
}

const answersNow = (plan, units) =>
  plan.size != null && plan.population > plan.rows
    ? `${formatCount(plan.rows)} of ${counted(plan.population, units)}`
    : counted(plan.rows, units);

/** "8 answers it gave to new runs", of a live eval that gave some. */
const givenWords = (answers, units) =>
  `${counted(answers, { one: "answer", many: "answers" })} it gave to new ${units.many}`;

/**
 * ", with the 8 answers it gave to new runs and the Error Feed issue made of
 * them (E-BFBE86BA)": what goes with a live eval that is removed. Of many
 * issues the server names the first: "the 35 Error Feed issues made of them
 * (E-1, E-2, … and 15 more)".
 */
function goesWith({ answers = 0, issues = [], issue_count, status }, units) {
  if (!answers) return "";
  const given = givenWords(answers, units);
  const all = issue_count ?? issues.length;
  const more = all - issues.length;
  const names = `${issues.join(", ")}${more > 0 ? ` and ${formatCount(more)} more` : ""}`;
  const named = !issues.length
    ? ""
    : ` and the ${all === 1 ? "Error Feed issue" : `${formatCount(all)} Error Feed issues`} made of them (${names})`;
  const instead = status === "paused" ? "Leave it paused" : "Pause it in Tasks";
  return `, with the ${given}${named}. ${instead} to keep them`;
}

/**
 * Why the eval wasn't saved, by how far it got. `replaced`: the one it takes
 * the place of is paused by then.
 */
function failureText(failure, phase, replaced) {
  if (phase === "check")
    return "Couldn't check whether this topic has an eval. Nothing was created.";
  // The server's own words name the runs by their whole questions.
  if (phase === "start" && failure?.name === "AskBusy")
    return "Your organization already answers as many runs as it can at once, so this topic's eval waits its turn. Try again when one is done, or stop one in Ask. Nothing was started.";
  if (phase === "start") return stepError(failure, "start");
  if (phase === "replace")
    return "The eval there is couldn't be paused, so it goes on answering new ones and the new one wasn't saved. Try again: nothing is read twice.";
  return replaced
    ? "The old eval is paused, but the new one wasn't saved, so nothing answers new ones now. Try again: nothing is read twice."
    : "Its answers for this topic are on their way, but the eval that answers new ones wasn't saved. Try again: nothing is read twice.";
}

/** Whether two questions are one evaluator's, as a saved one is found again. */
const sameQuestion = (one, other) =>
  String(one ?? "")
    .trim()
    .toLowerCase() ===
  String(other ?? "")
    .trim()
    .toLowerCase();

/**
 * A failing and a passing session from the topic, as the eval would mark
 * them. Every session of a falls-short topic fails it, so there is no
 * passing one here.
 */
function Preview({ rows, lens }) {
  const marked = rows.map((row) => ({
    ...row,
    result: caseResult(lens, row.outcome),
  }));
  const fail = marked.filter((row) => row.result === "wrong");
  const pass = marked.filter((row) => row.result === "right");
  const shown = lens === SHORT ? fail.slice(0, 2) : [fail[0], pass[0]];
  const kept = shown.filter(Boolean);
  if (!kept.length) return null;
  return (
    <Stack spacing={0.75} data-testid="eval-preview">
      <Typography variant="s3" color="text.secondary" fontWeight={500}>
        Preview
      </Typography>
      {kept.map((row) => (
        <Stack key={row.unit_id} direction="row" alignItems="center" gap={1}>
          <Chip
            size="small"
            label={row.result === "right" ? "Pass" : "Fail"}
            color={row.result === "right" ? "success" : "error"}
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
Preview.propTypes = {
  rows: PropTypes.array.isRequired,
  lens: PropTypes.string.isRequired,
};

export default function EvalStep({
  n,
  projectId,
  topic,
  lens,
  window,
  unit = "sessions",
  units,
  loop,
  filtered = false,
  open,
  onOpen,
  onClose,
  flash = false,
}) {
  const navigate = useNavigate();
  const [tile, fromTile] = useTile();
  const refresh = useRefreshLoop(projectId, topic.id);
  const { user } = useSafeAuthContext();
  // An explanation's Create eval seeds "Passes when" with the line its
  // cause changed (?passes=); otherwise the topic's own default.
  const [params] = useSearchParams();
  const seed = seededPassesWhen(params).slice(0, PASSES_CHARS);
  const [passesWhen, setPassesWhen] = useState(
    () => seed || defaultPassesWhen(topic, lens, units.one),
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  // A new "Passes when" for the eval there is: the new one takes its place.
  const [changing, setChanging] = useState(false);
  // How far a press got that failed, so trying again goes on from there:
  // `run`, the run it started, for the sessions aren't read twice, and
  // `replaced`, once the eval there was is paused.
  const [attempt, setAttempt] = useState(null);
  const started = attempt?.run ?? null;
  const made = loop.data?.eval ?? null;
  const paused = made?.status === "paused";
  const answered = answeredWords(made, units);
  const sampled = answered !== answeredWords(null, units);
  // A sampling rule reads from its own start: such an eval can't go on from now.
  const ruled = made?.sampling_rate === null;
  const cases = caseCounts(topic, lens);
  const confirming = open && loop.isSuccess && (!made || changing);
  // It answers every new session, so it runs at the project's rate: the page's
  // own, or, where it shows less than a day, that of the past week.
  const short = underADay(window);
  const week = useProjectWeek({
    projectId,
    lens,
    enabled: confirming && short,
  });
  const daily = short
    ? week.data > 0
      ? week.data / 7
      : null
    : projectPerDay(topic, window);
  const scope = useMemo(
    () =>
      makeScope({
        unit,
        dateOption: CUSTOM,
        window: [window.start, window.end],
      }),
    [unit, window.start, window.end],
  );
  const filters = useMemo(() => scopeApiFilters(scope), [scope]);
  const topicRef = { lens, topic_id: topic.id };
  const estimate = useQuery({
    queryKey: ["topics-live-loop", "estimate", projectId, topic.id, filters],
    // A paused one says what an answer costs before it is resumed.
    enabled: (confirming || (open && paused)) && Boolean(projectId),
    queryFn: ({ signal }) =>
      estimateAsk({
        projectId,
        unit,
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
    enabled: confirming,
  });
  const question = evalQuestion(topic.name, passesWhen, lens, units.one);
  // Nothing to change yet: the eval there is asks this already.
  const unchanged =
    changing && !started && sameQuestion(question, made?.question);

  const close = () => {
    setChanging(false);
    setError(null);
    onClose();
  };
  const change = (text) => {
    setPassesWhen(text);
    setError(null);
    setAttempt(null);
    setChanging(true);
  };
  const view = () => (
    <Button color="inherit" size="small" onClick={fromTile(onOpen)}>
      View eval
    </Button>
  );
  const confirm = async () => {
    setBusy(true);
    setError(null);
    const got = { ...attempt };
    const reached = (more) => {
      Object.assign(got, more);
      setAttempt({ ...got });
    };
    let phase = "check";
    try {
      let existing = null;
      if (!got.replaced) {
        // An eval saved since the page read it: nothing new is started.
        const read = await loop.refetch();
        if (read.isError) throw read.error;
        existing = read.data?.eval ?? null;
        if (
          existing &&
          (!changing || sameQuestion(existing.question, question))
        ) {
          close();
          enqueueSnackbar("This topic already has an eval.", {
            variant: "info",
            autoHideDuration: VIEW_MS,
            action: view,
          });
          return;
        }
      }
      phase = "start";
      if (!got.run) {
        const run = await startAskRun({
          projectId,
          unit,
          questions: [
            {
              question,
              answerType: ANSWER_TYPES.YES_NO,
              name: evalName(topic.name, lens),
              // Yes passes, whatever words the topic's name brings in.
              problemAnswer: "No",
              forTopic: true,
            },
          ],
          topic: topicRef,
          filters,
          sampleSize: plan.size,
          confirm: true,
          confirmedRows: plan.rows,
          datePreset: datePresetOf(scope.dateOption),
          label: topic.name,
          reuseExisting: true,
        });
        reached({ run });
      }
      // The old one stops before the new one is saved: wherever this ends, a
      // closed tab too, two never answer (and bill) the same sessions, and
      // the page shows the one that is paused. One that was asked outside the
      // topic too goes on for whoever reads it there.
      if (existing && !existing.shared) {
        phase = "replace";
        await replaceEvalTask(existing);
        reached({ replaced: true });
        await cancelEvalRun(projectId, existing.run_id);
      }
      phase = "create";
      const created = await createSessionTask({
        projectId,
        items: got.run.questions,
        scopeFilters: [],
        userId: user?.id,
        unit,
      });
      if (typeof created?.id !== "string" || !isUUID(created.id))
        throw new Error("Creation unconfirmed");
      // One that asked this before, and was replaced since, answers again:
      // from now on, as a new one would. What came while it was stopped was
      // the other's to answer, and is not billed a second time.
      const again = created.matchedStatus === "paused";
      if (again) await resumeLiveTask(created.id, { fromNow: true });
      close();
      setAttempt(null);
      const notice = createdNotice(again ? undefined : created.matchedStatus);
      const text = changing
        ? `Eval changed: “${topic.name}”. The new one answers from now on.`
        : `Eval created: “${topic.name}”. It now answers every new ${units.one}.`;
      enqueueSnackbar(notice.variant === "success" ? text : notice.text, {
        variant: notice.variant,
        autoHideDuration: VIEW_MS,
        action: view,
      });
    } catch (failure) {
      if (failure?.name === "AskNeedsConfirm") estimate.refetch();
      setError(failureText(failure, phase, got.replaced));
    } finally {
      setBusy(false);
      // Done or not is whatever the server now finds.
      refresh();
    }
  };

  const undo = async () => {
    // Since the page read it somebody may have asked its question elsewhere,
    // or removed it: then nothing goes.
    const read = await loop.refetch();
    if (read.isError) throw read.error;
    const now = read.data?.eval;
    if (now?.id !== made.id || now.shared) {
      enqueueSnackbar(
        now?.id === made.id
          ? "Not undone: its question was asked outside this topic too by now, so others may read this eval’s answers. Stop it in Tasks if nobody needs it."
          : "Not undone: the topic’s eval has changed since this page was opened. Open Create eval to see how it is now.",
        { variant: "info", autoHideDuration: VIEW_MS },
      );
      return;
    }
    await deleteEvalTask(now);
    // The run it was made with stops too.
    await cancelEvalRun(projectId, now.run_id);
    await refresh();
    // One that it had taken the place of, or that a merged topic brought, is
    // the topic's again: paused, or answering all along.
    const { data } = await loop.refetch();
    const before = data?.eval?.status;
    const gone = `Undone. New ${units.many} are no longer answered for “${topic.name}”.`;
    const text = !before
      ? gone
      : before === "paused"
        ? `${gone} The eval before it is still there, paused.`
        : `Undone. Another eval of “${topic.name}” is still there and goes on answering ${answeredWords(data.eval, units)}.`;
    enqueueSnackbar(text, { variant: "success", autoHideDuration: VIEW_MS });
  };
  const resume = async () => {
    setBusy(true);
    setError(null);
    try {
      // As the drawer says: what came while it was paused stays unanswered.
      await resumeLiveTask(made.id, { fromNow: true });
      await refresh();
      enqueueSnackbar(`Resumed. It answers ${answered} again.`, {
        variant: "success",
      });
    } catch {
      setError("The eval couldn't be resumed. Try again.");
    } finally {
      setBusy(false);
    }
  };

  let meta = cases.total
    ? counted(cases.total, units)
    : `No ${units.many} in this window`;
  let tip = `Asks a yes/no question of this topic's ${units.many} now, then of every new ${units.one}. Lands in Tasks.`;
  let onClick = onOpen;
  if (loop.isLoading) meta = "Checking…";
  else if (loop.isError) {
    meta = "Couldn't check";
    tip = "Click to check again.";
    onClick = () => loop.refetch();
  } else if (made) {
    meta = "Paused";
    tip = paused
      ? `Paused: new ${units.many} are not answered. Click to resume it.`
      : `Done. It answers ${answered}${sampled ? ", as set in Tasks" : ""}. Click to view it.`;
  } else if (filtered) {
    meta = "Whole topic only";
    tip = "An eval watches the whole topic. Clear filters to create one.";
  }
  const suggested =
    seed && made && seed !== passesWhenOf(made.question) ? seed : null;
  const saysPasses = passesWhenOf(made?.question);

  const priced = (words) =>
    plan?.perAnswer != null
      ? `${words} · ${creditCount(plan.perAnswer)} each`
      : words;

  const rows = [
    { label: "Name", value: topic.name },
    {
      label: "Answers now",
      value: started ? "Started" : plan ? answersNow(plan, units) : "–",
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
    { label: "Then", value: priced(`Every new ${units.one}`) },
    ...(changing
      ? [
          {
            label: "The old eval",
            value:
              made?.shared && !paused
                ? "Goes on: it was asked outside this topic too"
                : `Stays in Tasks, paused${made?.answers > 0 ? `, with the ${givenWords(made.answers, units)}` : ""}`,
          },
        ]
      : []),
  ];

  return (
    <>
      <LoopStep
        ref={tile}
        n={n}
        title="Create eval"
        meta={meta}
        done={Boolean(made) && !paused}
        doneText={sampled ? `Answers ${answered}` : undefined}
        tip={tip}
        onClick={onClick}
        unavailable={loop.isLoading || (filtered && !made && !loop.isError)}
        flash={flash}
      />
      {confirming && !(filtered && !made) && (
        <ConfirmStepDrawer
          open
          onClose={close}
          title={changing ? "Change eval" : "Create eval"}
          subtitle={topic.name}
          projectId={projectId}
          visual={
            cases.total > 0 ? (
              <SplitBar
                label={`${counted(cases.total, units)} in this topic`}
                fail={cases.wrong}
                pass={cases.right}
                unclear={cases.unclear}
              />
            ) : null
          }
          rows={rows}
          loading={estimate.isLoading}
          loadError={
            estimate.isError ? "The count and credits couldn't be read." : null
          }
          onRetry={() => estimate.refetch()}
          notice={
            keyMissing ? jev.reason : started ? null : liveNotice(plan, units)
          }
          error={error}
          busy={busy}
          confirmLabel={
            changing
              ? busy
                ? "Changing…"
                : "Change eval"
              : busy
                ? "Creating…"
                : "Create eval"
          }
          confirmTip={
            unchanged
              ? "The eval asks this already. Reword it to change the eval."
              : changing
                ? made?.shared && !paused
                  ? "The one there is was asked outside this topic too, so it goes on. The new one answers for this topic."
                  : "The new one takes the place of the one there is, which stays in Tasks, paused, with its answers."
                : `It sits in Tasks and answers every new ${units.one}. Its answers for this topic are in Ask.`
          }
          confirmDisabled={
            keyMissing ||
            !plan ||
            (!started && !plan.allowed) ||
            unchanged ||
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
              ? `Runs on ~${counted(Math.max(1, Math.round(daily)), units)} a day`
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
            inputProps={{ maxLength: PASSES_CHARS }}
            onChange={(event) => setPassesWhen(event.target.value)}
            helperText={`Asked of each ${units.one}: “${question}”`}
          />
          {topic.root_cause?.fix && (
            <Typography variant="s1" color="text.secondary">
              {`Suggested fix for the agent: ${topic.root_cause.fix}`}
            </Typography>
          )}
          <Preview rows={examples.data?.rows ?? []} lens={lens} />
        </ConfirmStepDrawer>
      )}
      {open && made && !changing && (
        <CreatedDrawer
          open
          onClose={close}
          title={`Eval “${topic.name}”`}
          where="Tasks"
          rows={[
            { label: "Passes when", value: saysPasses || "–" },
            {
              label: "Runs on",
              value: paused
                ? `Nothing while paused; then ${priced(answered)}`
                : capital(answered),
            },
            { label: "Status", value: paused ? "Paused" : "Answering" },
            ...(made.answers_id
              ? [
                  {
                    label: "This topic",
                    value: (
                      <Link
                        component="button"
                        type="button"
                        variant="s1"
                        color="text.primary"
                        underline="always"
                        onClick={() =>
                          navigate(
                            answersPath(projectId, made.answers_id, unit),
                          )
                        }
                        sx={{ textAlign: "left", verticalAlign: "baseline" }}
                      >
                        See its answers in Ask
                      </Link>
                    ),
                  },
                ]
              : []),
          ]}
          openLabel="Open in Tasks"
          onOpen={() => navigate(taskPath(made.id))}
          action={
            <>
              {!filtered && (
                <Button
                  size="small"
                  variant="outlined"
                  disabled={busy}
                  // A change that stopped half way goes on with what was typed.
                  onClick={() =>
                    change(
                      suggested ??
                        (attempt?.replaced ? passesWhen : saysPasses),
                    )
                  }
                >
                  Change
                </Button>
              )}
              {paused && !ruled && (
                <Button
                  size="small"
                  variant="contained"
                  color="primary"
                  disabled={busy}
                  onClick={resume}
                >
                  {busy ? "Resuming…" : "Resume"}
                </Button>
              )}
            </>
          }
          onUndo={made.shared ? undefined : undo}
          undoText={`${makerWords(made.made_by, user)}This stops it for new ${units.many} and removes it from Tasks${goesWith(made, units)}. Its first answers, on this topic, stay in Ask${
            made.run_id ? ", and stop where they are" : ""
          }; the run that gave them stays in Tasks too, as “Instant eval”, and its question in Evals.`}
        >
          {suggested && !filtered && (
            <Alert
              severity="info"
              action={
                <Button
                  size="small"
                  color="inherit"
                  onClick={() => change(suggested)}
                >
                  Use it
                </Button>
              }
            >
              {`Suggested instead: “${suggested}”`}
            </Alert>
          )}
          {paused && (
            <Typography variant="s1" color="text.secondary">
              {ruled
                ? `A sampling rule set in Tasks says what it answers, so it is resumed there, and answers the ${units.many} that came while it was paused too.`
                : `Resumed here, it goes on from now: the ${units.many} that came while it was paused stay unanswered. To have it answer those too, resume it in Tasks.`}
            </Typography>
          )}
          {made.shared && (
            <Typography variant="s1" color="text.secondary">
              This question was also asked outside this topic, of another one or
              in Ask, so others may read this eval’s answers. Stop it in Tasks
              if nobody needs it.
            </Typography>
          )}
          {error && <Alert severity="error">{error}</Alert>}
        </CreatedDrawer>
      )}
    </>
  );
}

EvalStep.propTypes = {
  n: PropTypes.number,
  projectId: PropTypes.string.isRequired,
  topic: PropTypes.object.isRequired,
  lens: PropTypes.string.isRequired,
  window: PropTypes.object.isRequired,
  // What the project counts: "sessions" or "traces".
  unit: PropTypes.string,
  units: PropTypes.object.isRequired,
  // What the loop made for the topic (useTopicLoop).
  loop: PropTypes.object.isRequired,
  filtered: PropTypes.bool,
  open: PropTypes.bool.isRequired,
  onOpen: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
  flash: PropTypes.bool,
};
