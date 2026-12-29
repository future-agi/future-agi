// Who can be told about a deployment, and what a rule is called. The server
// lists what it can send to: `targetKinds`, one row for Slack and one for email,
// and the webhook subscriptions of the person who asks.

/** The server takes no more members than this in one rule. */
export const MAX_MEMBERS = 10;
/** The server lists no more channels or members, and no more webhooks, than this. */
const LIST_LIMIT = 200;
const WEBHOOK_LIMIT = 100;

const NO_ADDRESS = "The server knows no email address of a member.";

/**
 * Why there is nothing to choose. `none`: it can be used, but its list is
 * empty. `off`: it cannot be used; `reasons` where the server says why.
 * `unsaid`: not known, also when it can be used and came without a list.
 */
export const NOTIFICATION_KINDS = [
  {
    kind: "webhook",
    label: "Webhook subscription",
    word: "Webhook",
    none: "You have no webhook subscription that is active and has a signing secret.",
  },
  {
    kind: "slack",
    label: "Slack channel",
    word: "Slack",
    none: "Slack lists no channel: its app has to be connected, and invited to a channel.",
    // An older server says no more when Slack took too long to answer.
    off: "Slack is not available.",
    reasons: {
      not_connected: "Slack is not available: no Slack workspace is connected.",
      channels_not_listed:
        "Slack did not send its list of channels. Look again in a moment.",
    },
    list: "channels",
    unsaid: "The server did not say whether Slack is available.",
    unlisted: "The server did not list the Slack channels.",
  },
  {
    kind: "email",
    label: "Member email",
    word: "Email",
    none: NO_ADDRESS,
    off: "Email is not available: the server sends no mail, or knows no email address of a member.",
    reasons: {
      nobody_reachable:
        "Email is not available: the server knows no email address of a member.",
    },
    list: "recipients",
    unsaid: "The server did not say whether email is available.",
    unlisted: "The server did not list the members who can get email.",
  },
];

const EVENT_WORDS = {
  rolled_back: "rolled back",
  rollback_failed: "rollback failed",
  "model_spend.threshold": "model spend near or at its limit",
  base_updated: "newer base image",
};
export const eventWords = (event) => EVENT_WORDS[event] ?? event;

const rowOf = (targetKinds, kind) =>
  Array.isArray(targetKinds)
    ? targetKinds.find((target) => target?.kind === kind)
    : undefined;

/** "ready", "unavailable", or "unknown" when the server did not say. */
export function kindState(targetKinds, kind) {
  if (kind === "webhook") return "ready";
  const row = rowOf(targetKinds, kind);
  if (!row) return "unknown";
  return row.state === "ready" ? "ready" : "unavailable";
}

/**
 * Slack is or may be connected, only its channels are not known at the moment:
 * rules that are there can work, and the next look can show the channels.
 */
const isSlackWaiting = (targetKinds) => {
  const row = rowOf(targetKinds, "slack");
  if (!row) return false;
  return row.state === "ready"
    ? !Array.isArray(row.channels)
    : row.reason !== "not_connected";
};

/** The server says that no Slack workspace is connected. */
export const isSlackMissing = (targetKinds) => {
  const row = rowOf(targetKinds, "slack");
  return row?.state === "unavailable" && row.reason === "not_connected";
};

/** Whether another look may show channels that are not there now. */
export const canSlackCome = (targetKinds) => {
  const row = rowOf(targetKinds, "slack");
  return row?.state === "ready"
    ? !row.channels?.length
    : row?.reason === "not_connected" || row?.reason === "channels_not_listed";
};

/** Why nothing of a kind can be chosen. */
export function whyNothing(targetKinds, kind) {
  const { none, off, reasons, list, unsaid, unlisted } =
    NOTIFICATION_KINDS.find((row) => row.kind === kind);
  const row = rowOf(targetKinds, kind);
  const state = kindState(targetKinds, kind);
  if (state === "unknown") return unsaid;
  // A reason that is not known here reads like none.
  if (state === "unavailable") return reasons?.[row?.reason] ?? off;
  return list && !Array.isArray(row?.[list]) ? unlisted : none;
}

/** Beside what can be chosen: why the kinds that are off cannot. */
export const whyNotOffered = (targetKinds) =>
  NOTIFICATION_KINDS.filter(
    ({ kind }) => kindState(targetKinds, kind) === "unavailable",
  )
    .map(({ kind }) => whyNothing(targetKinds, kind))
    .join(" ");

/**
 * Why the messages of a rule that is there do not arrive now. Undefined where
 * they may: also when only the list of the Slack channels did not come.
 */
export function whyNobodyIsTold(rule, targetKinds) {
  const { kind } =
    NOTIFICATION_KINDS.find((row) => row.kind === rule.kind) ??
    NOTIFICATION_KINDS[0];
  if (
    kindState(targetKinds, kind) !== "unavailable" ||
    (kind === "slack" && isSlackWaiting(targetKinds))
  )
    return undefined;
  return `Nobody gets these messages now. ${whyNothing(targetKinds, kind)}`;
}

/** What is said instead of the form when no kind has anything to choose. */
export function nothingToChooseWords(targetKinds, rules) {
  const slackWaits = isSlackWaiting(targetKinds);
  const why = NOTIFICATION_KINDS.map(({ kind }) =>
    whyNothing(targetKinds, kind),
  );
  const isUnsaid = NOTIFICATION_KINDS.some(({ unsaid, unlisted }) =>
    why.some((words) => words && [unsaid, unlisted].includes(words)),
  );
  const nobodyIsTold = rules?.length === 0 && !slackWaits && !isUnsaid;
  return [
    nobodyIsTold
      ? "Nobody can be told yet."
      : "There is nobody to choose for a new rule.",
    ...why,
    "The app has no page yet to add a webhook subscription.",
  ].join(" ");
}

/** Two of the same name are told apart by the end of their ID. */
function distinct(rows) {
  const twins = ({ label }) =>
    rows.filter((row) => row.label === label).length > 1;
  return rows.map((row) =>
    twins(row) ? { ...row, label: `${row.label} · ${row.id.slice(-6)}` } : row,
  );
}

/**
 * What a rule can go to, per kind: `[{ id, label }]`, null where the server
 * gave no list. `subscriptions` is undefined while it is being read.
 */
export function notificationChoices(targetKinds, subscriptions) {
  const listed = (kind, key, choice, isReachable = () => true) => {
    const rows = rowOf(targetKinds, kind)?.[key];
    return Array.isArray(rows)
      ? distinct(rows.filter(isReachable).map(choice))
      : null;
  };
  return {
    webhook:
      subscriptions &&
      distinct(
        subscriptions.map(({ id, name, channel }) => ({
          id,
          label: channel && channel !== name ? `${name} (${channel})` : name,
        })),
      ),
    slack: listed("slack", "channels", ({ id, name }) => ({
      id,
      label: `#${name}`,
    })),
    email: listed(
      "email",
      "recipients",
      ({ accountId, email }) => ({ id: accountId, label: email }),
      // A placeholder of the server: no mail reaches an address like that.
      ({ email }) => Boolean(email) && !/\.invalid$/i.test(email),
    ),
  };
}

/** Whether the server may have left some out. */
export const isCutOff = (targetKinds, kind, subscriptions) => {
  if (kind === "webhook") return (subscriptions ?? []).length >= WEBHOOK_LIMIT;
  const row = rowOf(targetKinds, kind);
  return (row?.channels ?? row?.recipients ?? []).length >= LIST_LIMIT;
};

const members = (n) => (n === 1 ? "a member" : `${n} members`);

/** The people of an email rule. An account ID says nothing to a person. */
function peopleOf(ids, targetKinds, choices) {
  const known = ids
    .map((id) => choices.email?.find((row) => row.id === id)?.label)
    .filter(Boolean);
  const others = ids.length - known.length;
  if (others === 0) return known;
  if (!choices.email || isCutOff(targetKinds, "email"))
    return [...known, known.length > 0 ? `${others} more` : members(others)];
  return [...known, `${members(others)} who cannot get email`];
}

/** Where it goes and for what: two rules can be for the same events. */
export function notificationName(rule, targetKinds, choices) {
  const { kind, word } =
    NOTIFICATION_KINDS.find((row) => row.kind === rule.kind) ??
    NOTIFICATION_KINDS[0];
  const id =
    kind === "slack" ? rule.slackChannelId : rule.notificationSubscriptionId;
  const where =
    kind === "email"
      ? peopleOf(rule.memberAccountIds ?? [], targetKinds, choices)
      : [
          choices[kind]?.find((row) => row.id === id)?.label ??
            // Its name is still being read: no ID for that moment.
            (choices[kind] === undefined ? undefined : id),
        ].filter(Boolean);
  const to = kind === "email" && where.length > 0 ? "to" : "";
  const events = (rule.events || []).map(eventWords);
  return `${[word, to, where.join(", ")].filter(Boolean).join(" ")}: ${events.join(", ")}`;
}
