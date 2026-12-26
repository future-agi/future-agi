import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { enqueueSnackbar } from "notistack";
import {
  Box,
  Button,
  Checkbox,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import {
  useDeleteTopicAlert,
  useSaveTopicAlert,
  useTopicAlerts,
} from "../api/alertsApi";
import { DetailChart } from "../TopicDetailSummary";
import ConfirmStepDrawer from "./ConfirmStepDrawer";
import {
  trackForm,
  trackPlan,
  trackValid,
  trackWarning,
  trackedAlerts,
} from "./trackModel";

// Alert me on a topic (topic.js:661-714): its measure over the last 14 days
// with the alert's line and the releases, then up to three conditions, each
// saved as one alert listed under Alerts. Editing opens with the topic's
// alerts; Stop tracking removes them.

const HTTPS = /^https:\/\/\S+$/i;
const EMAILS = /[\s,;]+/;

const emailsOf = (text) =>
  String(text ?? "")
    .split(EMAILS)
    .map((part) => part.trim())
    .filter(Boolean);

function Condition({ label, checked, onCheck, value, onValue, unit, note }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={1}
      sx={{
        px: 1.5,
        py: 1,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
      }}
    >
      <Checkbox
        size="small"
        checked={checked}
        onChange={(event) => onCheck(event.target.checked)}
        inputProps={{ "aria-label": label }}
        sx={{ p: 0.5 }}
      />
      <Typography variant="s1">{label}</Typography>
      <TextField
        type="number"
        size="small"
        value={Number.isFinite(value) ? String(value) : ""}
        onChange={(event) => onValue(Number(event.target.value))}
        inputProps={{ min: 0, max: 100, "aria-label": `${label} (${unit})` }}
        disabled={!checked}
        sx={{ width: 76 }}
      />
      <Typography variant="s1">{unit}</Typography>
      {note && (
        <Typography variant="s3" color="text.secondary">
          {note}
        </Typography>
      )}
    </Stack>
  );
}
Condition.propTypes = {
  label: PropTypes.string.isRequired,
  checked: PropTypes.bool.isRequired,
  onCheck: PropTypes.func.isRequired,
  value: PropTypes.number,
  onValue: PropTypes.func.isRequired,
  unit: PropTypes.string.isRequired,
  note: PropTypes.string,
};

export default function TopicTrackDrawer({
  projectId,
  topic,
  lens,
  measure = "resolution_rate",
  measureLabel = "Resolution rate",
  higherIsBetter = true,
  now,
  goal,
  behind,
  units = "sessions",
  series = [],
  marker = null,
  onView,
  onClose,
}) {
  const { user } = useSafeAuthContext();
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const query = useTopicAlerts(projectId, topic.id);
  const existing = trackedAlerts(query.data?.alerts, measure, higherIsBetter);
  const editing = Boolean(existing.drop || existing.up || existing.grow);
  const [form, setForm] = useState(null);
  // The form opens once the topic's alerts are read, with what they hold.
  const loading = query.isLoading && !query.data;
  const opened = loading
    ? null
    : trackForm({
        now,
        goal,
        behind,
        higherIsBetter,
        existing,
        email: user?.email || "",
      });
  const shown = form ?? opened;
  const [pending, setPending] = useState(false);
  const [error, setError] = useState(null);
  const saveAlert = useSaveTopicAlert();
  const deleteAlert = useDeleteTopicAlert();
  const set = (patch) => setForm({ ...shown, ...patch });

  const nowPct = Number.isFinite(now) ? Math.round(now * 100) : null;
  const word = higherIsBetter ? "drops below" : "rises above";
  const backWord = higherIsBetter ? "is back above" : "is back below";
  const unitsWord = units.charAt(0).toUpperCase() + units.slice(1);
  const warning = shown ? trackWarning(shown, now, higherIsBetter) : null;
  const emails = shown ? emailsOf(shown.email) : [];
  const webhook = shown ? shown.slack.trim() : "";
  const webhookBad = Boolean(webhook) && !HTTPS.test(webhook);
  const send = {
    ...(emails.length ? { emails } : {}),
    ...(webhook ? { slack_webhook_url: webhook } : {}),
  };
  const plan = shown
    ? trackPlan(shown, existing, {
        projectId,
        topicId: topic.id,
        lens,
        measure,
        higherIsBetter,
        send,
      })
    : { saves: [], removes: [] };
  // A new alert needs somewhere to go; a changed one keeps its own.
  const creates = plan.saves.some((call) => !call.alertId);
  const noDestination = creates && !emails.length && !webhook;
  const invalid =
    !shown || !trackValid(shown) || webhookBad || noDestination || loading;
  const destination =
    [emails.join(", "), webhook && "Slack"].filter(Boolean).join(" and ") ||
    (editing ? "its recipients" : "you");

  const close = () => {
    if (pending) return;
    onClose();
  };

  const submit = async () => {
    if (invalid || pending) return;
    setPending(true);
    setError(null);
    try {
      for (const call of plan.saves) {
        const result = await saveAlert.mutateAsync(call);
        if (!result?.alert?.id) throw new Error("No alert");
      }
      for (const alertId of plan.removes) {
        await deleteAlert.mutateAsync({ alertId, project_id: projectId });
      }
      if (!mounted.current) return;
      onClose();
      enqueueSnackbar(
        `${editing ? "Alert updated" : "Alert created"} · ${topic.name} → ${destination}`,
        {
          variant: "success",
          action: onView
            ? () => (
                <Button color="inherit" size="small" onClick={onView}>
                  View in Alerts
                </Button>
              )
            : undefined,
        },
      );
    } catch {
      if (mounted.current)
        setError("Could not save. Check permissions and the selected data.");
    } finally {
      if (mounted.current) setPending(false);
    }
  };

  const stop = async () => {
    if (pending) return;
    setPending(true);
    setError(null);
    try {
      const ids = [existing.drop, existing.up, existing.grow]
        .filter(Boolean)
        .map((alert) => alert.id);
      for (const alertId of ids) {
        await deleteAlert.mutateAsync({ alertId, project_id: projectId });
      }
      if (!mounted.current) return;
      onClose();
      enqueueSnackbar(
        `Stopped tracking ${topic.name}. The alert was removed from Alerts.`,
        { variant: "success" },
      );
    } catch {
      if (mounted.current) setError("Could not remove the alert. Try again.");
    } finally {
      if (mounted.current) setPending(false);
    }
  };

  const line =
    shown?.useDrop && Number.isFinite(shown.drop)
      ? {
          value: shown.drop / 100,
          label: `Alert ${higherIsBetter ? "below" : "above"} ${shown.drop}%`,
        }
      : null;
  const chart =
    series.length > 1 ? (
      <Box>
        <Typography variant="s1" fontWeight={500} sx={{ mb: 0.5 }}>
          {measureLabel}, last 14 days
        </Typography>
        <DetailChart
          series={series}
          marker={marker}
          title={`${measureLabel} over time`}
          lineName={measureLabel}
          threshold={line}
          endpoints={false}
          volumeName={unitsWord}
          plotHeight={140}
          fit
          smooth
        />
      </Box>
    ) : null;

  return (
    <ConfirmStepDrawer
      open
      onClose={close}
      title={`${editing ? "Alert on" : "Alert me on"} ${topic.name}`}
      subtitle="Get told when this topic changes. The alert lives under Alerts."
      projectId={projectId}
      loading={loading}
      visual={chart}
      notice={warning}
      error={error}
      busy={pending}
      confirmLabel={
        pending ? "Saving…" : editing ? "Save alert" : "Create alert"
      }
      confirmTip="Listed under Observe › Alerts"
      confirmDisabled={invalid}
      onConfirm={submit}
      footNote={editing ? null : "Lands in Alerts"}
      extraAction={
        editing ? (
          <Button
            size="small"
            color="error"
            disabled={pending}
            onClick={stop}
            sx={{ mr: "auto" }}
          >
            Stop tracking
          </Button>
        ) : null
      }
    >
      {shown && (
        <Stack spacing={1.5}>
          <Typography variant="s3" color="text.secondary" fontWeight={500}>
            Alert me when
          </Typography>
          <Condition
            label={`${measureLabel} ${word}`}
            checked={shown.useDrop}
            onCheck={(useDrop) => set({ useDrop })}
            value={shown.drop}
            onValue={(drop) => set({ drop })}
            unit="%"
            note={nowPct != null ? `now ${nowPct}%` : undefined}
          />
          <Condition
            label={`${measureLabel} ${backWord}`}
            checked={shown.useUp}
            onCheck={(useUp) => set({ useUp })}
            value={shown.up}
            onValue={(up) => set({ up })}
            unit="%"
            note={Number.isFinite(goal) ? "the goal" : undefined}
          />
          <Condition
            label={`${unitsWord} grow more than`}
            checked={shown.useGrow}
            onCheck={(useGrow) => set({ useGrow })}
            value={shown.grow}
            onValue={(grow) => set({ grow })}
            unit="% in a day"
            // A day busier for every topic sends nothing (alerts.day_growth).
            note={`also against other ${unitsWord.toLowerCase()}`}
          />
          <TextField
            label="Email recipient"
            type="email"
            size="small"
            value={shown.email}
            onChange={(event) => set({ email: event.target.value })}
            helperText="Checked every hour. A rate is past its line once it is further from it than chance moves it. At most one message a day for each condition."
          />
          <TextField
            label="Slack webhook URL"
            type="url"
            size="small"
            placeholder="https://hooks.slack.com/services/…"
            value={shown.slack}
            onChange={(event) => set({ slack: event.target.value })}
            error={webhookBad || noDestination}
            helperText={
              webhookBad
                ? "Use the webhook's https:// address."
                : noDestination
                  ? "Add an email or a Slack webhook to send it to."
                  : editing
                    ? "Blank keeps the Slack it already sends to."
                    : "Optional. Send it to a Slack channel as well as, or instead of, email."
            }
          />
        </Stack>
      )}
    </ConfirmStepDrawer>
  );
}

TopicTrackDrawer.propTypes = {
  projectId: PropTypes.string.isRequired,
  topic: PropTypes.object.isRequired,
  lens: PropTypes.string.isRequired,
  // The rate the measure conditions watch, its name and direction.
  measure: PropTypes.string,
  measureLabel: PropTypes.string,
  higherIsBetter: PropTypes.bool,
  // The rate now and the goal, as fractions.
  now: PropTypes.number,
  goal: PropTypes.number,
  // Whether the topic is behind, as the server says; undefined when unknown.
  behind: PropTypes.bool,
  units: PropTypes.string,
  // The page's 14 days of the rate ({day, sessions, resolution}) and its
  // release marker, for the chart.
  series: PropTypes.array,
  marker: PropTypes.object,
  onView: PropTypes.func,
  onClose: PropTypes.func.isRequired,
};
