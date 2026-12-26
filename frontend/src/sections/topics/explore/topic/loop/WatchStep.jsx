import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { enqueueSnackbar } from "notistack";
import { Button, Stack, TextField, Typography } from "@mui/material";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import {
  useDeleteTopicAlert,
  useSaveTopicAlert,
  useTopicAlerts,
} from "../../api/alertsApi";
import ConfirmStepDrawer from "../ConfirmStepDrawer";
import {
  COUNT_KIND,
  capital,
  watchCondition,
  watchKind,
  watchStart,
} from "./loopModel";
import { CreatedDrawer, LoopStep } from "./LoopParts";
import { GoalBullet } from "./LoopVisuals";

// Step 4, Watch after release (topic.js:453-468): an alert that tells you
// when the topic is back above its goal, or, for one doing well, when it
// drops, checked hourly, sent by email or to Slack. On the falls-short lens, whose goal counts units a day, it
// tells you when the topic is back under that count. It is done while the
// topic's alert is on; the page reads that alert back on every request.

const HTTPS = /^https:\/\/\S+$/i;
// The topic alerts this step saves, and so the ones it can change in place.
// A growth alert on the topic is a different condition.
const WATCH_KINDS = new Set(["measure_below", "measure_above", COUNT_KIND]);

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
  countGoal = null,
  alert,
  filtered = false,
  open,
  onOpen,
  onClose,
  flash = false,
}) {
  // A goal of fewer units a day (the falls-short lens): the alert counts.
  const counts = !basic && Number.isFinite(countGoal?.goal);
  const { user } = useSafeAuthContext();
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const targetMeasure = basic ? "error_share" : "resolution_rate";
  const ours = counts
    ? alert?.kind === COUNT_KIND
    : alert?.measure === targetMeasure && alert?.kind !== COUNT_KIND;
  const alarm = ours ? alert : null;
  // The alert a save changes rather than adds to. Its condition may flip
  // (an older one watched for a drop below), so it is matched by id, not
  // by kind, or the old one would stay and keep firing.
  const editing = alarm && WATCH_KINDS.has(alarm.kind) ? alarm : null;
  const startThreshold = () => {
    if (counts) return String(Math.round(editing?.threshold ?? countGoal.goal));
    const share =
      editing?.threshold ?? (basic ? 0.05 : watchStart({ now, goal, behind }));
    return String(Math.round(100 * share));
  };
  const [threshold, setThreshold] = useState(startThreshold);
  // The alert this step saved, until the topic reads back with it: a second
  // save changes it too, rather than add another.
  const [savedAlertId, setSavedAlertId] = useState(null);
  // The alert this step removed, until the topic reads back without it.
  const [removedAlertId, setRemovedAlertId] = useState(null);
  const shownAlert = editing && editing.id !== removedAlertId ? editing : null;
  const alertId = shownAlert?.id ?? savedAlertId;
  // The goal belongs to the window it came with, so when the window moves
  // and the goal (or whether the topic is behind) changes or goes, an
  // unsaved threshold follows it.
  const [goalSeen, setGoalSeen] = useState({ goal, behind });
  if (!Object.is(goalSeen.goal, goal) || goalSeen.behind !== behind) {
    setGoalSeen({ goal, behind });
    if (!alertId) setThreshold(startThreshold());
  }
  // An alert already on the topic keeps where it goes: the form shows its
  // saved recipients, and saving it untouched leaves them as they are. A
  // new alert starts with the signed-in person.
  const saved = useTopicAlerts(projectId, topic.id, {
    enabled: Boolean(open && shownAlert),
  });
  const savedTo =
    (saved.data?.alerts ?? []).find((item) => item.id === shownAlert?.id)
      ?.send_to ?? null;
  const [typed, setTyped] = useState(null);
  const savedEmails = (savedTo?.emails ?? []).join(", ");
  const startRecipient = shownAlert ? savedEmails : user?.email || "";
  const recipient = typed === null ? startRecipient : typed;
  const setRecipient = (text) => setTyped(text);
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
  const watching = !filtered && Boolean(alertId) && !alertOff;

  const value = Number(threshold);
  const kind = counts
    ? COUNT_KIND
    : watchKind({ basic, now, threshold: value });
  const condition = watchCondition({
    name: topic.name,
    basic,
    kind,
    threshold: value,
    many: units.many,
  });
  const watchNote =
    kind === COUNT_KIND
      ? "The alert sends once it is back under this."
      : kind === "measure_above"
        ? "The alert sends once it is back above this."
        : "The alert sends if it drops below this.";
  const countNow = counts && Number.isFinite(countGoal.now);
  const rateNow = !counts && !basic && Number.isFinite(now);
  const nowText = countNow
    ? `${formatCount(Math.round(countGoal.now))} a day now.`
    : rateNow
      ? `${formatPercent(now)} resolved now.`
      : null;
  const watchHelp = nowText ? `${nowText} ${watchNote}` : undefined;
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
              View in Alerts
            </Button>
          ),
        },
      );
    } catch {
      if (mounted.current)
        setError("Could not save. Check permissions and the selected data.");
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
  const savedValue = counts
    ? Math.round(shownAlert?.threshold ?? value)
    : Math.round(100 * (shownAlert?.threshold ?? value / 100));
  const savedCondition = watchCondition({
    name: topic.name,
    basic,
    kind: shownAlert?.kind ?? kind,
    threshold: savedValue,
    many: units.many,
  });
  const tip = filtered
    ? "Alerts watch the whole topic. Clear filters to create one."
    : watching
      ? "Done. Click to view it. Lands in Alerts."
      : alertId
        ? "This topic’s alert is off. Save it to turn it back on."
        : `Tell me when ${condition}. Lands in Alerts.`;
  const meta = filtered
    ? "Whole topic only"
    : alertId && !watching
      ? "Alert off"
      : `${measureWord}, hourly`;

  return (
    <>
      <LoopStep
        n={n}
        title="Watch after release"
        meta={meta}
        done={watching}
        tip={tip}
        unavailable={filtered}
        onClick={watching ? openView : onOpen}
        flash={flash}
      />
      {open && !filtered && (
        <ConfirmStepDrawer
          open
          onClose={close}
          title="Watch after release"
          subtitle={topic.name}
          projectId={projectId}
          visual={
            !counts && !basic && Number.isFinite(now) ? (
              <Stack spacing={0.5}>
                <Typography variant="s1" fontWeight={500}>
                  Tell me when {condition}
                </Typography>
                <GoalBullet now={now} goal={goal} behind={behind} />
              </Stack>
            ) : (
              <Typography variant="s1" fontWeight={500}>
                Tell me when {condition}
              </Typography>
            )
          }
          rows={[
            { label: "When", value: condition },
            { label: "Checks", value: `${measureWord}, hourly` },
            { label: "Send to", value: sendTo || "–" },
          ]}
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
            onChange={(event) => setRecipient(event.target.value)}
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
            !counts && !basic && Number.isFinite(now) ? (
              <GoalBullet now={now} goal={savedValue / 100} />
            ) : null
          }
          rows={[
            { label: "When", value: savedCondition },
            { label: "Checks", value: `${measureWord}, hourly` },
            { label: "Status", value: alertOff ? "Off" : "On" },
          ]}
          openLabel="Change alert"
          onOpen={() => {
            setView(false);
            onOpen();
          }}
          onUndo={undo}
        />
      )}
    </>
  );
}

WatchStep.propTypes = {
  n: PropTypes.number.isRequired,
  projectId: PropTypes.string.isRequired,
  topic: PropTypes.object.isRequired,
  lens: PropTypes.string.isRequired,
  units: PropTypes.object,
  basic: PropTypes.bool,
  now: PropTypes.number,
  goal: PropTypes.number,
  // Whether the topic is behind, as the server says; undefined when unknown.
  behind: PropTypes.bool,
  // The falls-short lens's goal, units a day ({now, goal}): the alert
  // tells you when the topic is back under it.
  countGoal: PropTypes.object,
  alert: PropTypes.object,
  filtered: PropTypes.bool,
  open: PropTypes.bool.isRequired,
  onOpen: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
  flash: PropTypes.bool,
};
