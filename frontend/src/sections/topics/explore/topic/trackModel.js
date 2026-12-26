// The topic's Track drawer (topic.js:661-714): up to three conditions on one
// topic, each saved as one topic alert (E40-E42) so it is listed under
// Alerts. The measure conditions read the page's rate; growth reads the
// topic's units a day. Nothing here reads the network.

// The conditions in the drawer's order, and what each saves as.
export const TRACK_CONDITIONS = ["drop", "up", "grow"];
export const GROW_KIND = "volume_jump";
const DEFAULT_GROW = 50;
// How far under "now", in points, a topic under its goal is watched for a
// drop (the design's nowV - 5).
export const FURTHER = 5;

const clampPct = (value) => Math.max(0, Math.min(100, value));
const pct = (fraction) =>
  Number.isFinite(fraction) ? Math.round(fraction * 100) : null;

/**
 * The kind each measure condition saves as. A higher-is-better rate fires
 * when it drops below its line and again once it is back above the goal; a
 * lower-is-better one (Ended badly, error share) when it rises above and
 * once it is back below.
 */
export function trackKinds(higherIsBetter = true) {
  return higherIsBetter
    ? { drop: "measure_below", up: "measure_above", grow: GROW_KIND }
    : { drop: "measure_above", up: "measure_below", grow: GROW_KIND };
}

/**
 * The topic's alerts this drawer manages, by condition: the measure ones on
 * this measure, and the topic's growth alert. Others (another measure, a
 * drop in points) are left as they are.
 */
export function trackedAlerts(alerts, measure, higherIsBetter = true) {
  const kinds = trackKinds(higherIsBetter);
  const out = { drop: null, up: null, grow: null };
  (alerts ?? []).forEach((alert) => {
    if (!alert?.id) return;
    if (alert.kind === GROW_KIND) {
      if (!out.grow) out.grow = alert;
      return;
    }
    if (alert.measure && measure && alert.measure !== measure) return;
    if (alert.kind === kinds.drop && !out.drop) out.drop = alert;
    else if (alert.kind === kinds.up && !out.up) out.up = alert;
  });
  return out;
}

/**
 * The form a drawer opens with. A new alert: a topic already worse than
 * its goal is watched for a further drop and for getting back to the goal
 * (never "below the goal", which would fire at once); a healthy one for a
 * drop below the goal, or, as the server's goal is always better than today,
 * for one a little under today when it says the topic is not `behind`.
 * Growth of more than 50% a day is on. An alert already on the topic opens
 * with its own conditions and lines.
 */
export function trackForm({
  now,
  goal,
  behind,
  higherIsBetter = true,
  existing = {},
  email = "",
}) {
  const nowV = pct(now);
  const goalV = pct(goal);
  const fallback = higherIsBetter ? 90 : 10;
  const worse =
    nowV != null &&
    goalV != null &&
    (higherIsBetter ? nowV < goalV : nowV > goalV);
  const further =
    nowV == null
      ? fallback
      : clampPct(higherIsBetter ? nowV - FURTHER : nowV + FURTHER);
  // Without a goal, a further move from now: never a line already crossed.
  const startDrop = worse || goalV == null ? further : goalV;
  const startUp = goalV ?? nowV ?? fallback;
  const editing = Boolean(existing.drop || existing.up || existing.grow);
  const saved = existing.drop || existing.up || existing.grow;
  return {
    useDrop: editing ? Boolean(existing.drop) : true,
    drop: existing.drop ? pct(existing.drop.threshold) : startDrop,
    useUp: editing ? Boolean(existing.up) : worse && behind !== false,
    up: existing.up ? pct(existing.up.threshold) : startUp,
    useGrow: editing ? Boolean(existing.grow) : true,
    grow: Number.isFinite(existing.grow?.threshold)
      ? Math.round(existing.grow.threshold)
      : DEFAULT_GROW,
    email: editing ? (saved?.send_to?.emails ?? []).join(", ") : email,
    slack: "",
  };
}

/**
 * What the drawer warns before it is saved: no condition picked, or a line
 * the measure is already past, so the alert tells of nothing new.
 */
export function trackWarning(form, now, higherIsBetter = true) {
  if (!form.useDrop && !form.useUp && !form.useGrow)
    return "Pick at least one condition.";
  const nowV = pct(now);
  if (
    form.useDrop &&
    nowV != null &&
    (higherIsBetter ? form.drop >= nowV : form.drop <= nowV)
  )
    return `It is past this line already: ${nowV}% now`;
  return null;
}

function validLine(value) {
  return Number.isFinite(value) && value > 0 && value <= 100;
}

/** Whether the form can be saved (a recipient aside). */
export function trackValid(form) {
  if (!form.useDrop && !form.useUp && !form.useGrow) return false;
  if (form.useDrop && !validLine(form.drop)) return false;
  if (form.useUp && !validLine(form.up)) return false;
  if (form.useGrow && !(Number.isFinite(form.grow) && form.grow > 0))
    return false;
  return true;
}

/**
 * The calls a save makes: each checked condition created, or changed in
 * place when the topic already has it (turned back on), and each condition
 * unchecked removed. `send` is the recipients a new alert takes and a
 * changed one gets when they were edited (`{emails, slack_webhook_url}`,
 * either may be absent).
 */
export function trackPlan(
  form,
  existing,
  { projectId, topicId, lens, measure, higherIsBetter = true, send = {} },
) {
  const kinds = trackKinds(higherIsBetter);
  const threshold = {
    drop: form.drop / 100,
    up: form.up / 100,
    grow: form.grow,
  };
  const used = { drop: form.useDrop, up: form.useUp, grow: form.useGrow };
  const saves = [];
  const removes = [];
  TRACK_CONDITIONS.forEach((key) => {
    const alert = existing[key];
    if (!used[key]) {
      if (alert) removes.push(alert.id);
      return;
    }
    if (alert) {
      saves.push({
        alertId: alert.id,
        body: {
          project_id: projectId,
          threshold: threshold[key],
          is_mute: false,
          ...send,
        },
      });
      return;
    }
    saves.push({
      body: {
        project_id: projectId,
        topic_id: topicId,
        lens,
        kind: kinds[key],
        ...(key === "grow" ? {} : { measure }),
        threshold: threshold[key],
        emails: [],
        ...send,
      },
    });
  });
  return { saves, removes };
}
