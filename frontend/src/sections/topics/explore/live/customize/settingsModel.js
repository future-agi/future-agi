import { creditsAsUsd } from "../creditUnit";

// Topics settings: the reading models and languages offered, what a week
// costs under a choice, and the lens list a save sends back.

export const READING_MODELS = [
  { id: "fast", label: "Fast", note: "Good for most projects" },
  { id: "balanced", label: "Balanced", note: "Better with long conversations" },
  { id: "thorough", label: "Thorough", note: "Best names for subtle topics" },
];
/** What the agent does, as a save sends it: only for a model that reads it,
    and only when it was changed. */
export const describedBody = (config, value, basic) => {
  const said = value.trim();
  return basic || said === (config.agent_description ?? "")
    ? {}
    : { agent_description: said };
};

// "" lets the names follow the language most conversations are in.
export const LANGUAGES = [
  { id: "", label: "Same as most conversations" },
  { id: "English", label: "English" },
  { id: "Spanish", label: "Spanish" },
  { id: "German", label: "German" },
  { id: "French", label: "French" },
  { id: "Portuguese", label: "Portuguese" },
  { id: "Hindi", label: "Hindi" },
];
// The project-wide alert kinds the settings switch on and off.
export const PROJECT_ALERTS = [
  "new_topic",
  "measure_drop_points",
  "volume_jump",
];
const BUILT_IN = new Set(["want", "short", "feel"]);

/**
 * Units a week before coverage: what the model read in the last 7 days at
 * the saved coverage, scaled up to all of them. Null when nothing was read.
 */
export function weekUnits(pricing, savedRate) {
  const read = pricing?.week_estimate?.sessions;
  if (!Number.isFinite(read) || read <= 0) return null;
  return read / Math.max(0.01, savedRate || 1);
}

/** Credits a week for a coverage (0–1) and a model; 0 on Basic. */
export function weekCredits({ units, rate, per1k, basic }) {
  if (basic) return 0;
  if (!Number.isFinite(units) || !Number.isFinite(per1k)) return null;
  return Math.max(0, Math.round((units * rate * per1k) / 1000));
}

// What Observe calls a span with no environment; Topics reads the
// environment a span names, so this one matches nothing there.
const UNSET_ENVIRONMENT = "default";
// The longest environment the settings save takes.
const MAX_ENVIRONMENT = 32;

/**
 * The environments the What to read menu offers: the project's own, from
 * pages of `{values}` (plain values or `{value}` rows), sorted, with the
 * one saved kept even before (or without) a read.
 */
export function environmentChoices(pages, saved = "") {
  const seen = new Set();
  (pages ?? []).forEach((page) =>
    (page?.values ?? []).forEach((option) => {
      const value =
        option && typeof option === "object" && "value" in option
          ? option.value
          : option;
      const text = value === null || value === undefined ? "" : String(value);
      const fits = text.trim() && text.trim().length <= MAX_ENVIRONMENT;
      if (fits && text !== UNSET_ENVIRONMENT) seen.add(text.trim());
    }),
  );
  const kept = String(saved ?? "").trim();
  if (kept) seen.add(kept);
  return [...seen].sort((a, b) => a.localeCompare(b));
}

/** Whether the project's Topics config is locked to voice calls (simulator). */
export function isVoiceUnitConfig(config) {
  return (
    config?.unit === "calls" ||
    (config?.unit === "traces" && config?.unit_label?.many === "calls")
  );
}

/** Unit choices a project may read: voice projects only read calls. */
export function unitChoicesFor(config) {
  if (isVoiceUnitConfig(config)) return [config.unit];
  return ["sessions", "traces"];
}

/** "Sessions", or the project's own word for the unit it reads ("Runs"). */
export function readLabel(unit, config) {
  const many = config?.unit_label?.many;
  if (unit === config?.unit && typeof many === "string" && many.trim())
    return many.charAt(0).toUpperCase() + many.slice(1);
  return unit.charAt(0).toUpperCase() + unit.slice(1);
}

/** "all sessions" or "20% of sessions", for the saved message. */
export const coverageText = (rate, many) =>
  rate >= 1 ? `all ${many}` : `${Math.round(rate * 100)}% of ${many}`;

/** What Save says once the settings are saved. */
export function savedText({ minutes, rate, many, credits }) {
  const cost = Number.isFinite(credits)
    ? `, about ${creditsAsUsd(credits)} a week`
    : "";
  return `Settings saved. New ${many} use them within about ${minutes} minutes: ${coverageText(rate, many)}${cost}.`;
}

/** The groupings a settings form switches, map-only ones left out. */
export const switchable = (config) =>
  (config?.lenses ?? []).filter((l) => l?.id && !l.map_only);

/**
 * The lens list a PUT sends: every grouping as GET listed it, each on or
 * off as switched. Built-in ones go by id; custom ones keep their question,
 * mode and labels (a PUT replaces the stored list).
 */
export function lensesBody(config, enabled) {
  return switchable(config).map((lens) => {
    const on = enabled[lens.id] !== false;
    if (BUILT_IN.has(lens.id)) return { id: lens.id, enabled: on };
    return {
      id: lens.id,
      name: lens.name,
      question: lens.question ?? "",
      mode: lens.mode ?? "auto",
      labels: lens.labels ?? [],
      enabled: on,
    };
  });
}

/** Whether any grouping was switched from how GET listed it. */
export const lensesChanged = (config, enabled) =>
  switchable(config).some(
    (lens) => (lens.enabled !== false) !== (enabled[lens.id] !== false),
  );

/** The project-wide alert of each kind (no topic), if there is one. */
export function projectAlerts(alerts) {
  const byKind = {};
  (alerts ?? []).forEach((alert) => {
    if (alert.topic_id || !PROJECT_ALERTS.includes(alert.kind)) return;
    if (!byKind[alert.kind]) byKind[alert.kind] = alert;
  });
  return byKind;
}

/**
 * The alert writes a settings save makes, only for what changed: `saved`
 * is projectAlerts' kinds, `form` the switches, thresholds and webhook.
 * A switch turned on creates its alert (or unmutes it), one turned off
 * mutes it, a new threshold or webhook updates it. Each is `{create}` or
 * `{id, update}`.
 */
export function alertChanges(saved, form) {
  const webhook = form.webhook.trim();
  const hook = webhook ? { slack_webhook_url: webhook } : {};
  const wanted = [
    ["new_topic", form.newTopic, 0],
    ["measure_drop_points", form.drop, Number(form.dropPts) / 100],
    ["volume_jump", form.grow, Number(form.growPct)],
  ];
  const changes = [];
  wanted.forEach(([kind, on, threshold]) => {
    const alert = saved[kind];
    const wasOn = Boolean(alert) && alert.status === "on";
    if (!alert) {
      if (on) changes.push({ create: { kind, threshold, ...hook } });
      return;
    }
    if (!on) {
      if (wasOn) changes.push({ id: alert.id, update: { is_mute: true } });
      return;
    }
    const moved = kind !== "new_topic" && alert.threshold !== threshold;
    if (!wasOn || moved || webhook)
      changes.push({
        id: alert.id,
        update: { threshold, is_mute: false, ...hook },
      });
  });
  return changes;
}

export const NO_WEBHOOK = "Add a Slack webhook to send the alerts to.";

/**
 * Whether saving `form` would make a new alert with nowhere to send it:
 * no webhook typed and none saved on any Topics alert of the project
 * (`form.hasSlack`), which the server would refuse.
 */
export const needsWebhook = (saved, form) =>
  !form.webhook.trim() &&
  !form.hasSlack &&
  alertChanges(saved, form).some((change) => change.create);

/** Where Topics alerts go, for the ⋯ menu's Alerts. */
export function alertsText(alerts, many) {
  const kinds = projectAlerts(alerts);
  const on = (kind) => kinds[kind] && kinds[kind].status === "on";
  const parts = [];
  if (on("new_topic")) parts.push("a new topic appears");
  if (on("measure_drop_points"))
    parts.push(
      `a measure drops by more than ${Math.round((kinds.measure_drop_points.threshold ?? 0) * 100)} points`,
    );
  if (on("volume_jump"))
    parts.push(
      `${many} grow more than ${Math.round(kinds.volume_jump.threshold ?? 0)}% in a day`,
    );
  if (!parts.length)
    return `No Topics alerts are on. Turn them on in Settings to hear when your ${many} change.`;
  return `Topics alerts are sent when ${parts.join(", or ")}. They are listed under Observe › Alerts.`;
}
