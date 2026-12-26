import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import { Button, Stack, TextField, Typography } from "@mui/material";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { paths } from "src/routes/paths";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import { useDeleteTopicAlert, useSaveTopicAlert } from "../../api/alertsApi";
import ConfirmStepDrawer from "../ConfirmStepDrawer";
import {
  COUNT_KIND,
  capital,
  daysWords,
  judgedDays,
  perDay,
  tooFewWords,
  watchCondition,
  watchKind,
  watchStart,
} from "./loopModel";
import { CreatedDrawer, LoopStep } from "./LoopParts";
import { GoalBullet } from "./LoopVisuals";

// Step 3, Track (topic.js:453-468): an alert that tells you when the topic is
// back above its goal, or, for one doing well, when it drops, checked hourly,
// sent by email or to Slack. A topic of what goes wrong is counted instead:
// it tells you when fewer a day show it. It is done while the alert is on;
// where the topic is too small for a rate to be judged, it says so.

const HTTPS = /^https:\/\/\S+$/i;

/** Why the alert wasn't saved, in the server's words where it has some. */
function saveError(failure) {
  const data = failure?.response?.data ?? failure;
  const said = [data?.message, data?.result, data?.detail].find(
    (text) => typeof text === "string" && text.trim() && text.length <= 200,
  );
  return said
    ? `The alert wasn't saved: ${said.trim().replace(/\.?$/, ".")}`
    : "The alert wasn't saved. Try again.";
}

export default function WatchStep({
  n,
  projectId,
  topic,
  lens,
  window,
  units = { one: "session", many: "sessions" },
  basic = false,
  now,
  goal,
  behind,
  count = null,
  alert = null,
  filtered = false,
  open,
  onOpen,
  onClose,
  flash = false,
}) {
  const navigate = useNavigate();
  const counts = Boolean(count);
  const { user } = useSafeAuthContext();
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const targetMeasure = basic ? "error_share" : "resolution_rate";
  const startThreshold = () => {
    if (counts) return String(Math.round(alert?.threshold ?? count.goal));
    const share =
      alert?.threshold ?? (basic ? 0.05 : watchStart({ now, goal, behind }));
    return String(Math.round(100 * share));
  };
  const [threshold, setThreshold] = useState(startThreshold);
  // The alert this step saved, until the topic reads back with it: a second
  // save changes it too, rather than add another.
  const [savedAlertId, setSavedAlertId] = useState(null);
  // The alert this step removed, until the topic reads back without it.
  const [removedAlertId, setRemovedAlertId] = useState(null);
  // A save changes the alert there is, whose condition may flip with the
  // threshold, so it is matched by id: the old one never stays and fires.
  const shownAlert = alert && alert.id !== removedAlertId ? alert : null;
  const alertId = shownAlert?.id ?? savedAlertId;
  // The threshold follows what it starts from until somebody saves it: the
  // alert once it is read, and the goal, which belongs to its window.
  const startsFrom = [alert?.id, alert?.threshold, goal, behind, count?.goal];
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
  // Untouched, a saved alert's recipients (and its Slack) stay as they are.
  const keepRecipients = Boolean(shownAlert) && typed === null;
  const [slack, setSlack] = useState("");
  const [error, setError] = useState(null);
  const [pending, setPending] = useState(false);
  const [view, setView] = useState(false);
  const saveAlert = useSaveTopicAlert();
  const deleteAlert = useDeleteTopicAlert();
  // An alert muted (or off while its topic is hidden) watches nothing, so
  // it is not done; one this step just saved is back on.
  const alertOff =
    !savedAlertId && Boolean(shownAlert?.status) && shownAlert.status !== "on";
  const watching = Boolean(alertId) && !alertOff;

  // A rate needs enough sessions to be judged. The check says how many days
  // it judges a saved alert on; before that, the topic's size tells.
  const level = shownAlert?.level ?? null;
  const judgedOn = counts
    ? null
    : level
      ? level.judged
        ? level.days
        : null
      : judgedDays(perDay(Number(topic.sessions), window));
  const tooFew = !counts && judgedOn === null;

  const value = Number(threshold);
  const kind = counts
    ? COUNT_KIND
    : watchKind({ basic, now, threshold: value });
  const condition = watchCondition({
    name: topic.name,
    basic,
    kind,
    threshold: value,
    units,
  });
  const watchNote =
    kind === COUNT_KIND
      ? "The alert sends once it is back under this."
      : kind === "measure_above"
        ? "The alert sends once it is back above this."
        : "The alert sends if it drops below this.";
  const rateNow = !counts && !basic && Number.isFinite(now);
  const nowText = counts
    ? `${formatCount(Math.round(count.now))} a day now.`
    : rateNow
      ? `${formatPercent(now)} resolved now.`
      : null;
  const watchHelp = nowText ? `${nowText} ${watchNote}` : watchNote;
  const email = keepRecipients ? "" : recipient.trim();
  const webhook = slack.trim();
  const webhookBad = Boolean(webhook) && !HTTPS.test(webhook);
  const sendTo = [
    keepRecipients ? savedEmails : email,
    (webhook || (keepRecipients && savedTo?.slack)) && "Slack",
  ]
    .filter(Boolean)
    .join(" and ");
  const invalid =
    !Number.isFinite(value) ||
    (counts ? value < 1 : value <= 0 || value > 100) ||
    (!email && !webhook && !keepRecipients) ||
    webhookBad;
  const close = () => {
    if (pending) return;
    setError(null);
    onClose();
  };
  const openView = () => setView(true);

  const submit = async () => {
    if (invalid || pending || filtered) return;
    setPending(true);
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
              ...(email ? { emails: [email] } : {}),
            },
          }
        : { body: { ...body, emails: email ? [email] : [] } };
      const result = await saveAlert.mutateAsync(variables);
      if (!result?.alert?.id) throw new Error("No alert");
      if (!mounted.current) return;
      setSavedAlertId(result.alert.id);
      setRemovedAlertId(null);
      onClose();
      enqueueSnackbar(
        `Alert saved: we will tell ${sendTo || "you"} when ${condition}.`,
        {
          variant: "success",
          action: () => (
            <Button color="inherit" size="small" onClick={openView}>
              View alert
            </Button>
          ),
        },
      );
    } catch (failure) {
      if (mounted.current) setError(saveError(failure));
    } finally {
      if (mounted.current) setPending(false);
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
    : basic
      ? "Error share"
      : "Resolution";
  const checks = {
    label: "Checks",
    value:
      judgedOn > 1
        ? `${measureWord}, hourly, over ${daysWords(judgedOn)}`
        : `${measureWord}, hourly`,
  };
  const savedValue = counts
    ? Math.round(shownAlert?.threshold ?? value)
    : Math.round(100 * (shownAlert?.threshold ?? value / 100));
  const savedCondition = watchCondition({
    name: topic.name,
    basic,
    kind: shownAlert?.kind ?? kind,
    threshold: savedValue,
    units,
  });
  // The line in the picture is the goal only while the alert keeps to it.
  const lineAt = (percent) => ({
    goal: percent / 100,
    goalLabel:
      Number.isFinite(goal) && Math.round(100 * goal) === percent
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
        ? `${tooFewWords(units)} Click to view it.`
        : "Done. Click to view it. It is in Alerts."
      : alertId
        ? "This topic’s alert is off. Save it to turn it back on."
        : `Tell me when ${condition}. Lands in Alerts.`;
  const meta = closed
    ? "Whole topic only"
    : alertId && !watching
      ? "Alert off"
      : tooFew
        ? `Too few ${units.many} to judge yet`
        : `${measureWord}, hourly`;

  return (
    <>
      <LoopStep
        n={n}
        title="Track"
        meta={meta}
        done={watching}
        doneText={tooFew ? "On · too few to judge yet" : "On · hourly"}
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
                Tell me when {condition}
              </Typography>
              {rateNow && value > 0 && value <= 100 && (
                <GoalBullet now={now} behind={behind} {...lineAt(value)} />
              )}
            </Stack>
          }
          rows={[checks, { label: "Send to", value: sendTo || "–" }]}
          notice={tooFew ? tooFewWords(units) : null}
          noticeSeverity="info"
          error={error}
          busy={pending}
          confirmLabel={pending ? "Saving…" : "Save alert"}
          confirmTip="It sits in Alerts and tells you once, then keeps watching."
          confirmDisabled={invalid}
          onConfirm={submit}
          extraAction={
            alertId ? (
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
                : basic
                  ? "Error rate above (%)"
                  : kind === "measure_above"
                    ? "Resolution back above (%)"
                    : "Resolution drops below (%)"
            }
            type="number"
            size="small"
            value={threshold}
            inputProps={counts ? { min: 1 } : { min: 1, max: 100 }}
            onChange={(event) => setThreshold(event.target.value)}
            helperText={watchHelp}
          />
          <TextField
            label="Email recipient"
            type="email"
            size="small"
            value={recipient}
            onChange={(event) => setTyped(event.target.value)}
          />
          <TextField
            label="Slack webhook URL"
            type="url"
            size="small"
            placeholder="https://hooks.slack.com/services/…"
            value={slack}
            onChange={(event) => setSlack(event.target.value)}
            error={webhookBad}
            helperText={
              webhookBad
                ? "Use the webhook's https:// address."
                : "Optional. Send it to a Slack channel as well as, or instead of, email."
            }
          />
          {alertId && (
            <Typography variant="s1" color="text.secondary">
              Saving changes the alert already on this topic.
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
            rateNow ? <GoalBullet now={now} {...lineAt(savedValue)} /> : null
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
          undoText={`This removes it from Alerts. Nobody is told about “${topic.name}” any more.`}
        >
          {tooFew && (
            <Typography variant="s1" color="text.secondary">
              {tooFewWords(units)}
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
  window: PropTypes.object.isRequired,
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
  }),
  // The alert this step saves and changes (`ourAlert`), or null.
  alert: PropTypes.object,
  filtered: PropTypes.bool,
  open: PropTypes.bool.isRequired,
  onOpen: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
  flash: PropTypes.bool,
};
