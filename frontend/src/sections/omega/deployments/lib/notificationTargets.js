// Who can be told about a deployment, and what a rule is called. The server
// lists what it can send to: `targetKinds`, one row for Slack and one for email,
// and the webhook subscriptions of the person who asks.

/** The server takes no more members than this in one rule. */
export const MAX_MEMBERS = 10;
/** The server lists no more channels or members than this. */
const LIST_LIMIT = 200;

/**
 * `none`: it can be used, but there is nothing to choose. `off`: it cannot be
 * used. `unsaid`: not known.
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
    off: "Slack is not available: no Slack workspace is connected.",
    unsaid: "The server did not say whether Slack is available.",
  },
  {
    kind: "email",
    label: "Member email",
    word: "Email",
    none: "The server knows no email address of a member.",
    off: "Email is not available: the server sends no mail, or knows no email address of a member.",
    unsaid: "The server did not say whether email is available.",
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
  const listed = (kind, key, choice) => {
    const rows = rowOf(targetKinds, kind)?.[key];
    return Array.isArray(rows) ? distinct(rows.map(choice)) : null;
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
    email:
      listed("email", "recipients", ({ accountId, email }) => ({
        id: accountId,
        label: email ?? "",
      }))
        // A placeholder of the server: no mail reaches an address like that.
        ?.filter(({ label }) => label && !/\.invalid/i.test(label)) ?? null,
  };
}

/** Whether the server may have left some out. */
export const isCutOff = (targetKinds, kind) => {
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
