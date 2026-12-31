import React, { lazy, Suspense, useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import ClosableDialog from "src/components/custom-dialog/closable-dialog";
import { useNavigate, useSearchParams } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import axios, { endpoints } from "src/utils/axios";
import { replayBlockProps } from "src/utils/replay-block";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { useLinkedEnvironments } from "src/api/simulate-environments/evidenceReview";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { useRunUnits } from "../useRunUnits";
import { useTopicSessions } from "../api/topicSessionsApi";
import { useDeleteTopicAlert, useSaveTopicAlert } from "../api/alertsApi";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import { CLOSE_LOOP_ID, CreateEvalStep, StepTile } from "./CloseLoop";
import { useEvalStep, evalQuestion } from "./closeLoopApi";
import { ChoiceList } from "./loop/LoopParts";
import { useLeadBack } from "./loop/useLeadBack";

const ObserveHandoff = lazy(
  () => import("src/sections/simulate/environments/evidence/ObserveHandoff"),
);
const COLUMNS = [
  { col_name: "input", data_type: "json", span_field: "input" },
  { col_name: "output", data_type: "json", span_field: "output" },
  { col_name: "model", data_type: "text", span_field: "model" },
];
const UUID = /^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/i;
const FAILED = new Set([
  "escalated",
  "unresolved",
  "abandoned",
  "partially_resolved",
  "partial",
]);
const LIMIT = 50;
const HTTPS = /^https:\/\/\S+$/i;
const NOT_SAVED = "Could not save. Check permissions and the selected data.";
// The server takes only a Slack incoming-webhook address and a valid email,
// and names the one it refused in `details` (tfc/utils/api_errors.py).
const refusedDestination = (failure) => {
  if (failure?.details?.slack_webhook_url)
    return "Slack webhook URL: enter the incoming-webhook address Slack gave you (https://hooks.slack.com/services/…).";
  if (failure?.details?.emails)
    return "Email recipient: enter a valid email address.";
  return null;
};
// The topic alerts the Watch step saves, and so the ones it can change in
// place. A growth alert on the topic is a different condition.
const WATCH_KINDS = new Set(["measure_below", "measure_above"]);
// The address actions that open a step's dialog, and leave with it.
const DIALOG_ACTIONS = new Set(["simulate", "watch"]);
// An environment takes the cases as the Simulate hand-off reads it: built,
// or with no status. One still building or stopped does not.
const READY_ENVIRONMENT = new Set(["completed", "ready"]);
const takesCases = (env) => !env.status || READY_ENVIRONMENT.has(env.status);

// The alert a live resolution step saves: "back above" while the topic is
// under the threshold, so it is not met before anything changes; "drops
// below" once it is at or over it. Error alerts always watch for a climb.
export function watchKind({ basic, now, threshold }) {
  if (basic) return "measure_above";
  return Number.isFinite(now) && now * 100 < threshold
    ? "measure_above"
    : "measure_below";
}

/** "Resolution now 61%" on a 0-100% bar, with the goal marked on it. */
function GoalBar({ now, goal }) {
  const hasGoal = Number.isFinite(goal);
  const below = hasGoal && now < goal;
  const at = (value) => `${Math.max(0, Math.min(1, value)) * 100}%`;
  return (
    <Box data-testid="close-loop-goal-bar">
      <Stack
        direction="row"
        alignItems="baseline"
        justifyContent="space-between"
        gap={1}
        sx={{ mb: 0.75, fontVariantNumeric: "tabular-nums" }}
      >
        <Typography variant="s1">
          Resolution now{" "}
          <Box
            component="span"
            sx={{ fontWeight: 600, color: below ? "error.main" : "inherit" }}
          >
            {formatPercent(now)}
          </Box>
        </Typography>
        {hasGoal && (
          <Typography variant="s1" color="text.secondary">
            Goal {formatPercent(goal)}
          </Typography>
        )}
      </Stack>
      <Box
        aria-hidden="true"
        sx={{
          position: "relative",
          height: 8,
          borderRadius: "4px",
          bgcolor: "action.hover",
        }}
      >
        <Box
          sx={{
            width: at(now),
            height: "100%",
            borderRadius: "4px",
            // Red under the goal, green at or over it; with no goal there is
            // nothing to be under, so it takes the data colour.
            bgcolor: !hasGoal
              ? "primary.main"
              : below
                ? "error.main"
                : "success.main",
          }}
        />
        {hasGoal && (
          <Box
            sx={{
              position: "absolute",
              top: -4,
              bottom: -4,
              left: at(goal),
              borderLeft: "2px dashed",
              borderColor: "text.primary",
            }}
          />
        )}
      </Box>
    </Box>
  );
}
GoalBar.propTypes = {
  now: PropTypes.number.isRequired,
  goal: PropTypes.number,
};

export function caseIds(rows, topicId, live) {
  const ids = new Set();
  for (const row of rows ?? []) {
    if (!live && row.category_id !== topicId && row.sub_category_id !== topicId)
      continue;
    if (!FAILED.has(live ? row.outcome : row.facets?.outcome)) continue;
    const id = row.unit_id;
    if (UUID.test(id)) ids.add(id);
    if (ids.size === LIMIT) break;
  }
  return [...ids];
}

export default function TopicFixPlan({
  projectId,
  topic,
  lens,
  run,
  sample,
  unit = "sessions",
  window,
  goal,
  alert,
  basic = false,
  askDenied,
  onEval,
}) {
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const canRun = useCanStartRuns();
  const { user } = useSafeAuthContext();
  const card = useRef(null);
  const simulator = useRef(null);
  const live = !run;
  const filtered = live && Boolean(window?.filters?.length);
  const targetMeasure = basic ? "error_share" : "resolution_rate";
  const alarm = alert?.measure === targetMeasure ? alert : null;
  // The alert a save changes rather than adds to. Its condition may flip
  // (an older one watched for a drop below), so it is matched by id, not
  // by kind, or the old one would stay and keep firing.
  const editing = alarm && WATCH_KINDS.has(alarm.kind) ? alarm : null;
  const startThreshold = () =>
    String(
      Math.round(100 * (editing?.threshold ?? (basic ? 0.05 : goal ?? 0.9))),
    );
  const [active, setActive] = useState(
    params.get("action") === "simulate" ? "simulate" : null,
  );
  const [handoff, setHandoff] = useState(null);
  const [name, setName] = useState(() =>
    `${topic.name} · Review cases`.slice(0, 170),
  );
  const [threshold, setThreshold] = useState(startThreshold);
  // The alert this card saved, until the topic reads back with it: a second
  // save changes it too, rather than add another.
  const [savedAlertId, setSavedAlertId] = useState(null);
  // The alert this card removed, until the topic reads back without it.
  const [removedAlertId, setRemovedAlertId] = useState(null);
  const shownAlert = editing && editing.id !== removedAlertId ? editing : null;
  const alertId = shownAlert?.id ?? savedAlertId;
  // The goal belongs to the window it came with, so when the window moves
  // and the goal changes or goes, an unsaved threshold follows it.
  const [goalSeen, setGoalSeen] = useState(goal);
  if (!Object.is(goalSeen, goal)) {
    setGoalSeen(goal);
    if (!alertId) setThreshold(startThreshold());
  }
  // A new alert goes to the person adding it. One already saved keeps its own
  // recipients, who may be other people, until an address is typed here.
  const [typedRecipient, setRecipient] = useState(null);
  const recipient = typedRecipient ?? (alertId ? "" : user?.email ?? "");
  const [slack, setSlack] = useState("");
  const [error, setError] = useState(null);
  const [pending, setPending] = useState(false);
  const [created, setCreated] = useState(null);
  const mounted = useRef(true);
  const step = useEvalStep({
    projectId,
    question: evalQuestion(topic.name),
    run,
    enabled: canRun && !live && !askDenied,
  });
  const saveAlert = useSaveTopicAlert();
  const deleteAlert = useDeleteTopicAlert();
  // The days a report read.
  const [from, to] = Array.isArray(run?.scope?.window) ? run.scope.window : [];
  // The environment a report's cases are taken to leads back to this page.
  const leadBack = useLeadBack({ topic, units: { many: unit } });
  const picking = canRun && (active === "dataset" || active === "simulate");
  const saved = useRunUnits(run?.id, { enabled: picking && !live });
  const fresh = useTopicSessions(projectId, topic.id, {
    ...window,
    kind: "ended_badly",
    page_size: LIMIT,
    enabled: picking && live,
  });
  const read = live ? fresh : saved;
  const ids = caseIds(live ? fresh.data?.rows : saved.data, topic.id, live);
  // Read while Simulate fix is open, so it can say before the hand-off that
  // nothing can take the cases yet, and the hand-off reads the same list.
  const environments = useLinkedEnvironments(projectId, {
    enabled: canRun && active === "simulate",
  });
  const noEnvironment =
    environments.isSuccess && !(environments.data ?? []).some(takesCases);
  const sampleRate = live
    ? topic.outcomes?.resolved
    : topic.stats?.outcomes?.resolved;
  const total = live ? topic.sessions : topic.stats?.count;
  const now =
    Number.isFinite(sampleRate) && total > 0 ? sampleRate / total : null;
  const hasGoal = Number.isFinite(goal);
  // An alert muted (or off while its topic is hidden) watches nothing, so
  // it is not done; one this card just saved is back on.
  const alertOff =
    !savedAlertId && Boolean(shownAlert?.status) && shownAlert.status !== "on";
  const watching = live && !filtered && Boolean(alertId) && !alertOff;
  // Only the steps that save something here can be read back, so only they
  // are counted: Build dataset, and Watch after release on the whole topic.
  // Check in Ask and Simulate fix hand off to another page.
  const savingSteps = filtered ? 1 : 2;
  const done = [created, watching].filter(Boolean).length;
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  useEffect(() => {
    const action = params.get("action");
    if (action === "fix" || action === "simulate") {
      card.current?.scrollIntoView?.({ block: "center" });
      card.current?.focus?.({ preventScroll: true });
    }
    // Alert me, Edit alert and the Alert on chip ask for the Watch dialog
    // by address, whenever they are used; an alert watches the whole topic,
    // so not with filters on.
    if (action === "watch" && live && !filtered && canRun) setActive("watch");
  }, [params, live, filtered, canRun]);
  if (!canRun) return null;
  // The dialog leaves the address it was opened by, so moving on (opening
  // a conversation, a new time range) never opens it again.
  const leaveAction = () => {
    if (!DIALOG_ACTIONS.has(params.get("action"))) return;
    setParams(
      (current) => {
        const next = new URLSearchParams(current);
        next.delete("action");
        return next;
      },
      { replace: true },
    );
  };
  const close = () => {
    if (pending) return;
    setError(null);
    setActive(null);
    leaveAction();
  };
  const title = {
    dataset: live ? "Build dataset" : "Build tests",
    simulate: live ? "Simulate fix" : "Build tests",
    watch: "Watch after release",
  }[active];
  const openDataset = () => navigate(`/dashboard/develop/${created}?tab=data`);
  const value = Number(threshold);
  const kind = watchKind({ basic, now, threshold: value });
  const watchNote =
    kind === "measure_above"
      ? "The alert sends once it is back above this."
      : "The alert sends if it drops below this.";
  const watchHelp =
    !basic && now != null
      ? `${formatPercent(now)} resolved now. ${watchNote}`
      : undefined;
  // An email, a Slack webhook (https) or both.
  const email = recipient.trim();
  const webhook = slack.trim();
  const webhookBad = Boolean(webhook) && !HTTPS.test(webhook);
  const disabled =
    pending ||
    (picking && (read.isLoading || read.isError || !ids.length)) ||
    (active === "dataset" && !name.trim()) ||
    (active === "watch" &&
      (topic.hidden ||
        !Number.isFinite(value) ||
        value <= 0 ||
        value > 100 ||
        (!alertId && !email && !webhook) ||
        webhookBad));
  const submit = async () => {
    if (disabled) return;
    if (active === "simulate") {
      setHandoff(ids);
      close();
      return;
    }
    setPending(true);
    setError(null);
    try {
      if (active === "dataset") {
        const response = await axios.post(endpoints.project.addNewDataset, {
          project: projectId,
          new_dataset_name: name.trim(),
          mapping_config: COLUMNS,
          ...(unit === "sessions" ? { session_ids: ids } : { trace_ids: ids }),
        });
        const id =
          response.data?.result?.dataset_id ?? response.data?.result?.datasetId;
        if (!id) throw new Error("No dataset");
        if (!mounted.current) return;
        setCreated(id);
        enqueueSnackbar("Dataset created. Check row processing in Datasets.", {
          variant: "success",
        });
      } else if (active === "watch" && !filtered) {
        const body = {
          project_id: projectId,
          topic_id: topic.id,
          lens,
          kind,
          measure: targetMeasure,
          threshold: value / 100,
          ...(webhook ? { slack_webhook_url: webhook } : {}),
        };
        // An alert already on the topic is changed in place, as a save over
        // the same condition is: turned back on, and a blank email keeps its
        // recipients.
        const variables = alertId
          ? {
              alertId,
              body: {
                ...body,
                is_mute: false,
                ...(email ? { emails: [email] } : {}),
              },
            }
          : { body: { ...body, emails: email ? [email] : [] } };
        const result = await saveAlert.mutateAsync(variables);
        if (!result?.alert?.id) throw new Error("No alert");
        if (!mounted.current) return;
        setSavedAlertId(result.alert.id);
        setRemovedAlertId(null);
        enqueueSnackbar("Topic alert saved", { variant: "success" });
      }
      setActive(null);
      leaveAction();
    } catch (failure) {
      if (mounted.current)
        setError(
          refusedDestination(failure) ??
            actionErrorMessage(failure, {
              fallback: NOT_SAVED,
              retry: NOT_SAVED,
            }),
        );
    } finally {
      if (mounted.current) setPending(false);
    }
  };
  // Removes the topic's alert (the prototype's "Stop tracking").
  const removeAlert = async () => {
    if (!alertId || pending) return;
    setPending(true);
    setError(null);
    try {
      await deleteAlert.mutateAsync({ alertId, project_id: projectId });
      if (!mounted.current) return;
      setRemovedAlertId(alertId);
      setSavedAlertId(null);
      enqueueSnackbar("Alert removed", { variant: "success" });
      setActive(null);
      leaveAction();
    } catch {
      if (mounted.current) setError("Could not remove the alert. Try again.");
    } finally {
      if (mounted.current) setPending(false);
    }
  };
  return (
    <Stack
      component="section"
      aria-label="Close the loop"
      id={CLOSE_LOOP_ID}
      ref={card}
      tabIndex={-1}
      spacing={1.5}
      sx={{
        // On the live page the card sits in the page's own spacing, edge
        // to edge with the cards around it; the report page indents it.
        m: live ? 0 : 2,
        p: 2,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        outline: "none",
        // The page's Fix plan button brings the focus here.
        "&:focus": { borderColor: "primary.main" },
      }}
    >
      <Stack direction="row" alignItems="center" flexWrap="wrap" gap={1}>
        <Typography variant="m3" component="h3" fontWeight={600}>
          Close the loop
        </Typography>
        {live ? (
          <>
            {!basic && now != null && hasGoal && (
              <Typography variant="s1" color="text.secondary">
                {now < goal
                  ? `Get ${topic.name} back above ${formatPercent(goal)}`
                  : `Keep ${topic.name} above ${formatPercent(goal)}`}
              </Typography>
            )}
            <Box sx={{ flex: 1 }} />
            <Tooltip
              arrow
              describeChild
              title="Counts the steps that save something here. Check in Ask and Simulate fix open another page."
            >
              <Typography variant="s3" color="text.secondary">
                {`${done}/${savingSteps} saved`}
              </Typography>
            </Tooltip>
          </>
        ) : (
          !basic &&
          now != null && (
            <Typography variant="s1" color="text.secondary">
              {formatPercent(now)} resolved
              {hasGoal ? ` · goal ${formatPercent(goal)}` : ""}
            </Typography>
          )
        )}
      </Stack>
      {live && !basic && now != null && <GoalBar now={now} goal={goal} />}
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: "repeat(auto-fit,minmax(min(100%,220px),1fr))",
          gridAutoRows: "1fr",
          alignItems: "stretch",
          gap: 1,
        }}
      >
        {/* The live step opens a question in Ask and saves no eval, so it
            is not named as if it created one. */}
        {!askDenied &&
          onEval &&
          (live ? (
            <StepTile
              n={1}
              title="Check in Ask"
              meta="Opens in Ask"
              tip="Opens a yes/no question over this topic’s sessions in Ask. No eval is saved until you run it there."
              onClick={onEval}
            />
          ) : (
            <StepTile
              n={1}
              title="Create eval"
              meta="Review in Ask"
              tip="Review a question over this topic’s sessions in Ask."
              onClick={onEval}
            />
          ))}
        {live ? (
          <>
            <StepTile
              n={2}
              title={created ? "Open dataset" : "Build dataset"}
              meta={created ? "Done · in Datasets" : "Lands in Datasets"}
              done={Boolean(created)}
              tip={
                created
                  ? "Open the dataset to check row processing."
                  : "Review failed cases before creating a dataset."
              }
              onClick={() => (created ? openDataset() : setActive("dataset"))}
            />
            <StepTile
              ref={simulator}
              n={3}
              title="Simulate fix"
              meta="Lands in Simulate"
              tip="Review failed cases before choosing an environment."
              onClick={() => setActive("simulate")}
            />
          </>
        ) : (
          // One step with two ways, as on a live topic's page.
          <StepTile
            ref={simulator}
            n={2}
            title="Build tests"
            meta={created ? "Dataset built" : "Dataset or environment"}
            done={Boolean(created)}
            tip="Up to 50 failed cases as a dataset, or as tests in an environment."
            onClick={() => setActive("dataset")}
          />
        )}
        {live ? (
          <StepTile
            n={4}
            title="Watch after release"
            unavailable={filtered}
            done={watching}
            tip={
              filtered
                ? "Alerts watch the whole topic. Clear filters to create one."
                : watching
                  ? "An alert watches this topic. Click to change it."
                  : topic.hidden
                    ? "This topic is hidden, so no alert can watch it. Show the topic first."
                    : alertId
                      ? "This topic’s alert is off. Save it to turn it back on."
                      : "Review the threshold and where it is sent before saving an alert."
            }
            meta={
              filtered
                ? "Whole topic only"
                : watching
                  ? "Done · alert on"
                  : alertId
                    ? "Alert off"
                    : "Lands in Alerts"
            }
            onClick={() => setActive("watch")}
          />
        ) : (
          !askDenied && (
            <CreateEvalStep
              n={3}
              title="Watch after release"
              projectId={projectId}
              topic={topic}
              run={run}
              sample={sample}
              step={step}
            />
          )
        )}
      </Box>
      {handoff && (
        <Suspense fallback={null}>
          <ObserveHandoff
            anchorEl={simulator.current}
            projectId={projectId}
            kind={unit === "sessions" ? "session" : "trace"}
            ids={handoff}
            topic={live ? undefined : { name: topic.name }}
            window={from && to ? { start: from, end: to } : undefined}
            onLeave={live ? undefined : leadBack}
            onClose={() => setHandoff(null)}
          />
        </Suspense>
      )}
      <ClosableDialog
        open={Boolean(active)}
        onClose={close}
        aria-labelledby="topic-step"
        fullWidth
        maxWidth="xs"
      >
        <DialogTitle id="topic-step">{title}</DialogTitle>
        <DialogContent>
          <Stack spacing={2} pt={0.5}>
            <Typography variant="m3" sx={{ overflowWrap: "anywhere" }}>
              {topic.name}
            </Typography>
            {picking && !live && (
              <ChoiceList
                label="Build tests as"
                value={active}
                onChange={setActive}
                disabled={pending}
                options={[
                  {
                    value: "dataset",
                    title: "Dataset",
                    text: "The cases as rows, for experiments and prompts.",
                    made: Boolean(created),
                    state: created ? "Built" : "Free",
                  },
                  {
                    value: "simulate",
                    title: "Environment",
                    text: "The cases as tests your agent is run against.",
                    state: "Uses credits",
                  },
                ]}
              />
            )}
            {picking &&
              (read.isError ? (
                <Alert
                  severity="error"
                  action={<Button onClick={() => read.refetch()}>Retry</Button>}
                >
                  Could not load cases.
                </Alert>
              ) : read.isLoading ? (
                <Typography variant="s1">Loading cases…</Typography>
              ) : ids.length ? (
                <Typography variant="s1">
                  {formatCount(ids.length)} selected {unit} · up to {LIMIT}{" "}
                  failed or escalated cases
                </Typography>
              ) : (
                <Alert severity="info">No eligible cases in this window.</Alert>
              ))}
            {active === "dataset" && created && !live && (
              <Typography variant="s1" color="text.secondary">
                The dataset is in Datasets, where its rows are filled in.
              </Typography>
            )}
            {active === "dataset" && !(created && !live) && (
              <>
                <TextField
                  label="Dataset name"
                  size="small"
                  value={name}
                  inputProps={{ maxLength: 170 }}
                  onChange={(e) => setName(e.target.value)}
                />
                <Typography variant="s1" color="text.secondary">
                  Copy root inputs, outputs and model names into this workspace.
                </Typography>
              </>
            )}
            {active === "simulate" && (
              <Typography variant="s1" color="text.secondary">
                Choose an environment to create scenarios from these
                conversations. Exact playback requires recorded tool responses
                and a replay engine.
              </Typography>
            )}
            {active === "simulate" && noEnvironment && (
              <Alert severity="info" data-testid="simulate-no-environment">
                No environment can take this project yet. The next step shows
                what to set up.
              </Alert>
            )}
            {picking && !live && (
              <Typography variant="s1" color="text.secondary">
                A saved report keeps no list of what is made from it: look for
                it in Datasets or in Simulate.
              </Typography>
            )}
            {active === "watch" && (
              <>
                <TextField
                  label={
                    basic
                      ? "Error rate above (%)"
                      : kind === "measure_above"
                        ? "Resolution back above (%)"
                        : "Resolution drops below (%)"
                  }
                  type="number"
                  size="small"
                  value={threshold}
                  inputProps={{ min: 1, max: 100 }}
                  onChange={(e) => setThreshold(e.target.value)}
                  helperText={watchHelp}
                />
                <TextField
                  label="Email recipient"
                  type="email"
                  size="small"
                  value={recipient}
                  onChange={(e) => setRecipient(e.target.value)}
                  helperText={
                    alertId
                      ? "Leave empty to keep the saved recipients. An address here replaces them."
                      : undefined
                  }
                />
                <TextField
                  {...replayBlockProps()}
                  label="Slack webhook URL"
                  type="url"
                  size="small"
                  placeholder="https://hooks.slack.com/services/…"
                  value={slack}
                  onChange={(e) => setSlack(e.target.value)}
                  error={webhookBad}
                  helperText={
                    webhookBad
                      ? "Use the webhook's https:// address."
                      : "Optional. Send it to a Slack channel as well as, or instead of, email."
                  }
                />
                <Typography variant="s1" color="text.secondary">
                  {/* The server saves no alert that is on for a hidden topic. */}
                  {topic.hidden
                    ? "This topic is hidden, so no alert can watch it. Show the topic first."
                    : alertOff && shownAlert.status === "muted"
                      ? "This topic’s alert is off. Saving changes it and turns it back on."
                      : alertId
                        ? "Watch future readings. Saving changes the alert already on this topic."
                        : "Watch future readings."}
                </Typography>
              </>
            )}
            {error && <Alert severity="error">{error}</Alert>}
          </Stack>
        </DialogContent>
        <DialogActions>
          {active === "watch" && live && alertId && (
            <Button
              color="error"
              disabled={pending}
              onClick={removeAlert}
              sx={{ mr: "auto" }}
            >
              Remove alert
            </Button>
          )}
          <Button disabled={pending} onClick={close} color="inherit">
            Cancel
          </Button>
          {active === "dataset" && created && !live ? (
            <Button variant="contained" onClick={openDataset}>
              Open dataset
            </Button>
          ) : (
            <Button variant="contained" disabled={disabled} onClick={submit}>
              {pending
                ? "Saving…"
                : active === "dataset"
                  ? "Create dataset"
                  : active === "simulate"
                    ? "Choose environment"
                    : "Save alert"}
            </Button>
          )}
        </DialogActions>
      </ClosableDialog>
    </Stack>
  );
}
TopicFixPlan.propTypes = {
  projectId: PropTypes.string.isRequired,
  topic: PropTypes.object.isRequired,
  lens: PropTypes.string.isRequired,
  run: PropTypes.object,
  sample: PropTypes.object,
  unit: PropTypes.string,
  window: PropTypes.object,
  goal: PropTypes.number,
  alert: PropTypes.object,
  basic: PropTypes.bool,
  askDenied: PropTypes.bool,
  onEval: PropTypes.func,
};
