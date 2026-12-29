import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import { Button, Link, Stack, TextField, Typography } from "@mui/material";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { useDebounce } from "src/hooks/use-debounce";
import { paths } from "src/routes/paths";
import { formatPercent } from "src/sections/projects/Insights/insightsFormat";
import {
  useAlertLevel,
  useDeleteTopicAlert,
  useSaveTopicAlert,
} from "../../api/alertsApi";
import ConfirmStepDrawer from "../ConfirmStepDrawer";
import {
  COUNT_KIND,
  JUDGED_UNITS,
  VIEW_MS,
  capital,
  counted,
  dailyCount,
  daysWords,
  emailsOf,
  errorStart,
  isEmail,
  isOver,
  lineProblem,
  makerWords,
  pastLine,
  quietLine,
  reaches,
  tellsWhen,
  tooFewWords,
  watchCondition,
  watchKind,
  watchStart,
  watches,
} from "./loopModel";
import { CreatedDrawer, LoopStep, useTile } from "./LoopParts";
import { GoalBullet } from "./LoopVisuals";

// Step 3, Track (topic.js:453-468): an alert that tells you when the topic is
// back above its goal, or, for one doing well, when it drops, checked hourly,
// sent by email or to Slack. A topic of what goes wrong is counted instead:
// it tells you when fewer a day show it. It is done while the alert is on;
// where the topic is too small to be judged, it says so. The numbers in the
// form are the ones the hourly check reads, not the page's, so a line is not
// met before anything changed. An alert that is there is worded by what it
// watches, whatever the page measures now.

const HTTPS = /^https:\/\/\S+$/i;
const OTHERS = { one: "other alert", many: "other alerts" };

/** Why the alert wasn't saved, in the server's words where it has some. */
function saveError(failure) {
  const data = failure?.response?.data ?? failure;
  const said = [data?.message, data?.result, data?.detail].find(
    (text) => typeof text === "string" && text.trim() && text.length <= 200,
  );
  if (/^emails\b/i.test(said ?? ""))
    return "The alert wasn't saved: an email address isn't right.";
  if (/^slack_webhook_url\b/i.test(said ?? ""))
    return "The alert wasn't saved: that is no Slack webhook. It starts with https://hooks.slack.com/services/.";
  return said
    ? `The alert wasn't saved: ${said.trim().replace(/\.?$/, ".")}`
    : "The alert wasn't saved. Try again.";
}

export default function WatchStep({
  n,
  projectId,
  topic,
  lens,
  units = { one: "session", many: "sessions" },
  basic = false,
  now,
  goal,
  behind,
  count = null,
  alert = null,
  muted = null,
  others = null,
  filtered = false,
  open,
  onOpen,
  onClose,
  flash = false,
}) {
  const navigate = useNavigate();
  const [tile, fromTile] = useTile();
  const { user } = useSafeAuthContext();
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  // The alert this step saved, until the topic reads back with it: a second
  // save changes it too, rather than add another.
  const [savedAlertId, setSavedAlertId] = useState(null);
  // The alert this step removed, until the topic reads back without it.
  const [removedAlertId, setRemovedAlertId] = useState(null);
  // A save changes the alert there is, whose condition may flip with the
  // threshold, so it is matched by id: the old one never stays and fires.
  const shownAlert = alert && alert.id !== removedAlertId ? alert : null;
  const alertId = shownAlert?.id ?? savedAlertId;

  // What is watched: what the alert that is there watches, else what the page
  // measures.
  const pageShows = count ? "count" : basic ? "errors" : "resolution";
  const shows = (shownAlert && watches(shownAlert)) ?? pageShows;
  const counts = shows === "count";
  const errors = shows === "errors";
  const targetMeasure = errors ? "error_share" : "resolution_rate";

  // A goal worked out from a page of a few sessions says nothing: it starts
  // from the one of the days the check reads. So does an alert on errors, of
  // which the page may have more than its usual line already, and one on a
  // count, whose days a page of another week tells nothing of.
  const start = useAlertLevel(
    counts
      ? {
          projectId,
          topicId: topic.id,
          kind: COUNT_KIND,
          measure: "topic_volume",
          threshold: count?.goal ?? 1,
        }
      : {
          projectId,
          topicId: topic.id,
          kind: "measure_above",
          measure: targetMeasure,
        },
    {
      enabled:
        open &&
        !filtered &&
        !shownAlert &&
        (counts ||
          errors ||
          (shows === "resolution" && topic.sessions < JUDGED_UNITS)),
    },
  );
  const errorLine = errors ? errorStart(start.data?.value) : null;
  const from = Number.isFinite(start.data?.goal)
    ? {
        now: start.data.value,
        goal: start.data.goal,
        behind: start.data.behind ?? undefined,
      }
    : counts
      ? { now: count?.now, goal: count?.goal }
      : { now, goal, behind };
  // The card shows the page's own goal beside it: say why this one is another.
  const cardGoal = counts ? count?.why && count.goal : goal;
  const goalWords = (value) =>
    counts ? `${dailyCount(value)} a day` : formatPercent(value);
  const otherGoal =
    !errors &&
    !shownAlert &&
    Number.isFinite(cardGoal) &&
    goalWords(from.goal) !== goalWords(cardGoal);
  const startThreshold = () => {
    if (counts)
      return String(Math.round(shownAlert?.threshold ?? from.goal ?? 1));
    const share = shownAlert?.threshold ?? errorLine ?? watchStart(from);
    return String(Math.round(100 * share));
  };
  const [threshold, setThreshold] = useState(startThreshold);
  // The threshold follows what it starts from until somebody saves it: the
  // alert once it is read, and the goal, which belongs to its window.
  const startsFrom = [
    shownAlert?.id,
    shownAlert?.threshold,
    from.goal,
    from.behind,
    errorLine,
  ];
  const [startSeen, setStartSeen] = useState(startsFrom);
  if (startsFrom.some((value, i) => !Object.is(value, startSeen[i]))) {
    setStartSeen(startsFrom);
    if (!savedAlertId) setThreshold(startThreshold());
  }
  // An alert already on the topic keeps where it goes: the form shows its
  // saved recipients, and saving it untouched leaves them as they are. A
  // new alert starts with the signed-in person.
  const savedTo = shownAlert?.send_to ?? null;
  const [typed, setTyped] = useState(null);
  const savedEmails = (savedTo?.emails ?? []).join(", ");
  const startRecipient = shownAlert ? savedEmails : user?.email || "";
  const recipient = typed === null ? startRecipient : typed;
  // Untouched, a saved alert's recipients (and its Slack) stay as they are,
  // where it has any.
  const keepRecipients =
    Boolean(shownAlert) && typed === null && reaches(shownAlert);
  const [slack, setSlack] = useState("");
  const [error, setError] = useState(null);
  const [pending, setPending] = useState(false);
  // A new alert is read back while its save goes on: it was not there before.
  const [making, setMaking] = useState(false);
  const wasThere = Boolean(alertId) && !making;
  const [view, setView] = useState(false);
  const saveAlert = useSaveTopicAlert();
  const deleteAlert = useDeleteTopicAlert();
  // An alert muted (or off while its topic is hidden) watches nothing, so
  // it is not done; one this step just saved is back on.
  const alertOff =
    !savedAlertId && Boolean(shownAlert?.status) && shownAlert.status !== "on";
  // One that is on but has nobody left to tell is not done either.
  const unheard =
    !savedAlertId && !alertOff && Boolean(shownAlert) && !reaches(shownAlert);
  const watching = Boolean(alertId) && !alertOff && !unheard;

  const value = Number(threshold);
  const problem = lineProblem(threshold, counts);
  // What the check reads of the topic for this line: a saved alert's row says
  // it of its own, and the server is asked about any other.
  const line = useDebounce(problem ? null : value, 300);
  const savedLine = shownAlert ? Number(startThreshold()) : null;
  const another = !shownAlert || (open && line !== null && line !== savedLine);
  const probe = useAlertLevel(
    {
      projectId,
      topicId: topic.id,
      kind: counts ? COUNT_KIND : "measure_above",
      measure: counts ? "topic_volume" : targetMeasure,
      threshold: counts ? line ?? value : (line ?? value) / 100,
    },
    { enabled: open && !filtered && another && line !== null },
  );
  const read = (another && probe.data) || {
    value: shownAlert?.last_value,
    level: shownAlert?.level,
  };
  const level = read.level ?? null;
  // How the line is held is of the line that was asked about alone.
  const settled = !another || Boolean(probe.data && !probe.isPlaceholderData);
  const judgedOn = level?.judged ? level.days : null;
  // The page's own number stands in until the check's is read, where both
  // are of the same measure. A count's does not while it is read: it is of
  // other days, and can be twice the check's.
  const reading = counts && (start.isLoading || probe.isLoading);
  const pageCount = reading ? undefined : count?.now;
  const pageNow = shows === pageShows ? (counts ? pageCount : now) : undefined;
  const reads = read.value ?? pageNow;
  const hasNow = Number.isFinite(reads);

  const fits = counts
    ? COUNT_KIND
    : !errors && !hasNow && shownAlert
      ? shownAlert.kind
      : watchKind({ basic: errors, now: reads, threshold: value });
  // Where another alert of the topic tells of the other side already, this one
  // keeps to its own: two would tell the same, and one side would be lost.
  const taken =
    Boolean(shownAlert) &&
    fits !== shownAlert.kind &&
    (others ?? []).some(
      (other) => other.kind === fits && watches(other) === shows,
    );
  const kind = taken ? shownAlert.kind : fits;
  const crossed =
    taken && value !== savedLine
      ? `It is at ${formatPercent(reads)} now, and another alert tells you ${fits === "measure_below" ? "when it drops" : "when it is back above"}. Keep this one ${fits === "measure_below" ? "above" : "below"} ${formatPercent(reads)}.`
      : null;
  const condition = watchCondition({
    name: topic.name,
    basic: errors,
    kind,
    threshold: value,
    units,
  });
  // A count is held against less than its line on days quiet for every topic,
  // and a rate must pass its line by more than chance moves it.
  const lineOf = another ? line ?? value : savedLine;
  const held = settled ? level : null;
  const quiet = counts ? quietLine(held, lineOf) : null;
  // The alert that is there waits on its own side, until another is saved.
  const above = (open ? kind : shownAlert?.kind ?? kind) === "measure_above";
  const past = counts ? null : pastLine(held, lineOf, above);
  const outOfReach = past !== null && !past.within;
  const tooFew = level !== null && (!level.judged || outOfReach);
  // One made while the rate is clearly over its line waits for the next rise.
  const over = above && !counts && isOver(held, lineOf, reads);
  // So does a count that is under its line from the first look.
  const under =
    counts &&
    !shownAlert &&
    Boolean(held?.judged) &&
    hasNow &&
    reads < (held.line ?? lineOf);
  // A few sessions tell a rate from its line only so far from it: the form, the
  // message and the alert's view name the rate it is told from.
  const tellsAt =
    !over && past?.within && Math.abs(past.percent - lineOf) > 1
      ? `from ${past.percent}% ${above ? "on" : "down"}`
      : null;
  const lineNote = quiet
    ? `All ${units.many} are down, so the line counts as ${dailyCount(quiet)} now.`
    : tellsAt
      ? `It tells you ${tellsAt}: with ${counted(level.units, units)} over ${daysWords(level.days)}, a rate closer to ${lineOf}% could be chance.`
      : over
        ? `It is over ${lineOf}% already, so it tells you once it was under that and rises above it again.`
        : null;
  // The same promise as the button's tooltip: it tells each time, not once.
  const watchNote =
    kind === COUNT_KIND
      ? [
          lineNote,
          under
            ? "It is under this already, so the alert sends after it went over this and then stayed under it for a day."
            : "The alert sends when it stayed under this for a day, and again each time it goes over and comes back.",
        ]
          .filter(Boolean)
          .join(" ")
      : tellsAt || over
        ? null
        : kind === "measure_above"
          ? errors
            ? "The alert sends when it rises above this, and again each time it does."
            : "The alert sends when it is back above this, and again each time it drops and comes back."
          : "The alert sends if it drops below this.";
  const when = judgedOn ? `over ${daysWords(judgedOn)}` : "now";
  const nowText = !hasNow
    ? reading
      ? "Reading how many a day there are now…"
      : null
    : counts
      ? `${dailyCount(reads)} a day ${when}.`
      : `${formatPercent(reads)} ${errors ? "had an error" : "resolved"} ${when}.`;
  const watchHelp =
    problem ?? crossed ?? [nowText, watchNote].filter(Boolean).join(" ");
  const rateNow = !counts && !errors && hasNow;

  const emails = keepRecipients ? [] : emailsOf(recipient);
  const emailBad = emails.some((one) => !isEmail(one));
  const webhook = slack.trim();
  const webhookBad = Boolean(webhook) && !HTTPS.test(webhook);
  const sendTo = [
    keepRecipients ? savedEmails : emails.join(", "),
    (webhook || (keepRecipients && savedTo?.slack)) && "Slack",
  ]
    .filter(Boolean)
    .join(" and ");
  const nowhere = !emails.length && !webhook && !keepRecipients;
  // The line a count starts from is not there yet.
  const starting = counts && Boolean(start.isLoading);
  const invalid =
    starting ||
    Boolean(problem ?? crossed) ||
    nowhere ||
    emailBad ||
    webhookBad;
  // A refusal is of what was sent: it goes once that is corrected.
  const type = (set) => (event) => {
    setError(null);
    set(event.target.value);
  };
  const close = () => {
    if (pending) return;
    setError(null);
    // What was typed and not saved goes with the form.
    if (shownAlert || !savedAlertId) setThreshold(startThreshold());
    setTyped(null);
    setSlack("");
    onClose();
  };
  const openView = () => setView(true);

  const submit = async () => {
    if (invalid || pending || filtered) return;
    setPending(true);
    setMaking(!alertId);
    setError(null);
    try {
      const body = {
        project_id: projectId,
        topic_id: topic.id,
        lens,
        kind,
        // A count goal watches the topic's volume, not a rate.
        measure: kind === COUNT_KIND ? "topic_volume" : targetMeasure,
        // A count goal is units a day; a rate is a share.
        threshold: counts ? value : value / 100,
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
              ...(emails.length ? { emails } : {}),
            },
          }
        : { body: { ...body, emails } };
      const result = await saveAlert.mutateAsync(variables);
      if (!result?.alert?.id) throw new Error("No alert");
      if (!mounted.current) return;
      setSavedAlertId(result.alert.id);
      setRemovedAlertId(null);
      onClose();
      enqueueSnackbar(
        `Alert saved: we will tell ${sendTo || "you"} when ${condition}${tellsAt ? `, ${tellsAt}` : ""}.`,
        {
          variant: "success",
          autoHideDuration: VIEW_MS,
          action: () => (
            <Button color="inherit" size="small" onClick={fromTile(openView)}>
              View alert
            </Button>
          ),
        },
      );
    } catch (failure) {
      if (mounted.current) setError(saveError(failure));
    } finally {
      if (mounted.current) {
        setPending(false);
        setMaking(false);
      }
    }
  };

  // Removes the topic's alert (the prototype's "Stop tracking", and Undo).
  const remove = async () => {
    await deleteAlert.mutateAsync({ alertId, project_id: projectId });
    if (!mounted.current) return;
    setRemovedAlertId(alertId);
    setSavedAlertId(null);
  };
  const removeFromDrawer = async () => {
    if (!alertId || pending) return;
    setPending(true);
    setError(null);
    try {
      await remove();
      if (!mounted.current) return;
      enqueueSnackbar("Alert removed", { variant: "success" });
      onClose();
    } catch {
      if (mounted.current) setError("Could not remove the alert. Try again.");
    } finally {
      if (mounted.current) setPending(false);
    }
  };
  const undo = async () => {
    await remove();
    enqueueSnackbar(`Undone. The alert on “${topic.name}” was removed.`, {
      variant: "success",
    });
  };

  const measureWord = counts
    ? `${capital(units.many)} a day`
    : errors
      ? "Error share"
      : "Resolution";
  const checks = {
    label: "Checks",
    value:
      judgedOn > 1
        ? `${measureWord}, hourly, over ${daysWords(judgedOn)}`
        : `${measureWord}, hourly`,
  };
  const few = tooFewWords(units, {
    counts,
    level,
    line: outOfReach ? lineOf : null,
    above,
  });
  const savedValue = counts
    ? Math.round(shownAlert?.threshold ?? value)
    : Math.round(100 * (shownAlert?.threshold ?? value / 100));
  const savedCondition = watchCondition({
    name: topic.name,
    basic: errors,
    kind: shownAlert?.kind ?? kind,
    threshold: savedValue,
    units,
  });
  // Another alert, of whatever it watches, in the same words.
  const conditionOf = (other) =>
    watchCondition({
      name: topic.name,
      basic: watches(other) === "errors",
      kind: other.kind,
      threshold:
        watches(other) === "count"
          ? Math.round(other.threshold)
          : Math.round(100 * other.threshold),
      units,
    });
  // The line in the picture is the goal only while the alert keeps to it.
  const lineAt = (percent) => ({
    goal: percent / 100,
    goalLabel:
      Number.isFinite(from.goal) && Math.round(100 * from.goal) === percent
        ? "Goal"
        : "Alert at",
  });
  // Under a filter an alert that is on can be looked at; none is made or
  // turned back on.
  const closed = filtered && !watching;
  const tip = closed
    ? "Alerts watch the whole topic. Clear filters to create one."
    : watching
      ? tooFew
        ? `${few} Click to view it.`
        : "Done. Click to view it. It is in Alerts."
      : unheard
        ? "This topic’s alert is on, but has nobody to tell. Click to say who."
        : alertId
          ? "This topic’s alert is off. Save it to turn it back on."
          : `Tell me when ${condition}. Lands in Alerts.`;
  const meta = closed
    ? "Whole topic only"
    : unheard
      ? "Sends to nobody"
      : alertId && !watching
        ? "Alert off"
        : `${measureWord}, hourly`;

  return (
    <>
      <LoopStep
        ref={tile}
        n={n}
        title="Track"
        meta={meta}
        done={watching}
        doneText={
          !tooFew
            ? "On · hourly"
            : level.judged_from
              ? "On · too early to judge"
              : "On · too few to judge yet"
        }
        quiet={tooFew}
        tip={tip}
        unavailable={closed}
        onClick={watching ? openView : onOpen}
        flash={flash}
      />
      {open && !filtered && (
        <ConfirmStepDrawer
          open
          onClose={close}
          title="Track"
          subtitle={topic.name}
          projectId={projectId}
          visual={
            <Stack spacing={0.5}>
              <Typography variant="s1" fontWeight={500}>
                {problem
                  ? `Tell me about ${topic.name}`
                  : `Tell me when ${condition}`}
              </Typography>
              {(tellsAt || over) && !problem && !crossed && (
                <Typography variant="s1" color="text.secondary">
                  {lineNote}
                  {over &&
                    ` To be told of a rise from here, set a line above ${formatPercent(reads)}.`}
                </Typography>
              )}
              {rateNow && !problem && (
                <GoalBullet now={reads} behind={behind} {...lineAt(value)} />
              )}
            </Stack>
          }
          rows={[checks, { label: "Send to", value: sendTo || "–" }]}
          notice={tooFew ? few : null}
          noticeSeverity="info"
          error={error}
          busy={pending}
          confirmLabel={pending ? "Saving…" : "Save alert"}
          confirmTip={tellsWhen(kind, judgedOn, targetMeasure)}
          confirmDisabled={invalid}
          onConfirm={submit}
          extraAction={
            wasThere ? (
              <Button
                size="small"
                color="error"
                disabled={pending}
                onClick={removeFromDrawer}
                sx={{ mr: "auto" }}
              >
                Remove alert
              </Button>
            ) : null
          }
        >
          <TextField
            label={
              counts
                ? `${capital(units.many)} a day back under`
                : errors
                  ? "Error rate above (%)"
                  : kind === "measure_above"
                    ? "Resolution back above (%)"
                    : "Resolution drops below (%)"
            }
            type="number"
            size="small"
            value={threshold}
            disabled={starting}
            inputProps={counts ? { min: 1 } : { min: 1, max: 99 }}
            onChange={type(setThreshold)}
            error={Boolean(problem ?? crossed)}
            helperText={watchHelp}
          />
          <TextField
            label="Email recipient"
            size="small"
            value={recipient}
            onChange={type(setTyped)}
            error={emailBad}
            helperText={
              emailBad
                ? "Use a full address, like name@company.com. Separate several with commas."
                : nowhere
                  ? "Add an email or a Slack webhook to send it to."
                  : undefined
            }
          />
          <TextField
            label="Slack webhook URL"
            type="url"
            size="small"
            placeholder="https://hooks.slack.com/services/…"
            value={slack}
            onChange={type(setSlack)}
            error={webhookBad}
            helperText={
              webhookBad
                ? "Use the webhook's https:// address."
                : "Optional. Send it to a Slack channel as well as, or instead of, email."
            }
          />
          {otherGoal && (
            <Typography variant="s1" color="text.secondary">
              {`The card’s goal, ${goalWords(cardGoal)}, is of the days this page shows. The alert reads ${daysWords(start.data.level?.days)}: their goal is ${goalWords(from.goal)}.`}
            </Typography>
          )}
          {wasThere && (
            <Typography variant="s1" color="text.secondary">
              Saving changes the alert already on this topic.
            </Typography>
          )}
          {muted && !alertId && (
            <Typography variant="s1" color="text.secondary">
              {`This topic has an alert that is muted: ${conditionOf(muted)}. This one is saved beside it. `}
              <Link
                component="button"
                type="button"
                variant="s1"
                color="text.primary"
                underline="always"
                onClick={() => navigate(paths.dashboard.alerts)}
                sx={{ fontFamily: "inherit", verticalAlign: "baseline" }}
              >
                Turn it on in Alerts
              </Link>
            </Typography>
          )}
        </ConfirmStepDrawer>
      )}
      {view && alertId && (
        <CreatedDrawer
          open
          onClose={() => setView(false)}
          title={`Alert: ${savedCondition}`}
          where="Alerts"
          visual={
            rateNow ? <GoalBullet now={reads} {...lineAt(savedValue)} /> : null
          }
          rows={[
            { label: "When", value: savedCondition },
            checks,
            { label: "Status", value: alertOff ? "Off" : "On" },
          ]}
          openLabel="Open in Alerts"
          onOpen={() => navigate(paths.dashboard.alerts)}
          action={
            filtered ? null : (
              <Button
                size="small"
                variant="outlined"
                onClick={() => {
                  setView(false);
                  onOpen();
                }}
              >
                Change alert
              </Button>
            )
          }
          onUndo={undo}
          undoText={`${makerWords(shownAlert?.made_by, user)}${
            others?.length
              ? `This removes this alert from Alerts. ${counted(others.length, OTHERS)} on “${topic.name}” ${others.length === 1 ? "stays" : "stay"} on.`
              : `This removes it from Alerts.${others ? ` Nobody is told about “${topic.name}” any more.` : ""}`
          }`}
        >
          {(tooFew || lineNote) && (
            <Typography variant="s1" color="text.secondary">
              {tooFew ? few : lineNote}
            </Typography>
          )}
        </CreatedDrawer>
      )}
    </>
  );
}

WatchStep.propTypes = {
  n: PropTypes.number,
  projectId: PropTypes.string.isRequired,
  topic: PropTypes.object.isRequired,
  lens: PropTypes.string.isRequired,
  units: PropTypes.object,
  basic: PropTypes.bool,
  now: PropTypes.number,
  goal: PropTypes.number,
  // Whether the topic is behind, as the server says; undefined when unknown.
  behind: PropTypes.bool,
  // A topic of what goes wrong is counted: units a day now and the goal, or
  // null where its rate is watched.
  count: PropTypes.shape({
    now: PropTypes.number.isRequired,
    goal: PropTypes.number.isRequired,
    // Why that goal: only of one the card shows.
    why: PropTypes.string,
  }),
  // The alert this step saves and changes (`ourAlert`), or null.
  alert: PropTypes.object,
  // Another of the topic's that is muted (`mutedAlert`), or null.
  muted: PropTypes.object,
  // The topic's other alerts that are on (`othersOn`); null until read.
  others: PropTypes.array,
  filtered: PropTypes.bool,
  open: PropTypes.bool.isRequired,
  onOpen: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
  flash: PropTypes.bool,
};
