// Who can be told about a deployment, and what a rule is called. The server
// lists what it can send to: `targetKinds`, one row for Slack and one for email,
// and the webhook subscriptions of the person who asks.

/** The server takes no more members than this in one rule. */
export const MAX_MEMBERS = 10;
/** The server lists no more channels or members than this. */
const LIST_LIMIT = 200;

const NO_ADDRESS = "The server knows no email address of a member.";

/**
 * Why there is nothing to choose. `none`: it can be used, but its list is
 * empty. `off`: it cannot be used; `reasons` where the server says why.
 * `unsaid`: not known.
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
    reasons: {
      channels_not_listed:
        "Slack did not send its list of channels. Reload the page to try again.",
    },
    unsaid: "The server did not say whether Slack is available.",
  },
  {
    kind: "email",
    label: "Member email",
    word: "Email",
    none: NO_ADDRESS,
    off: "Email is not available: the server sends no mail, or knows no email address of a member.",
    reasons: { nobody_reachable: NO_ADDRESS },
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

/**
 * Slack is connected, only its channels are not known at the moment: rules that
 * are there can work, and the next look can show the channels.
 */
const isSlackWaiting = (targetKinds) => {
  const row = rowOf(targetKinds, "slack");
  return row?.state !== "ready" && row?.reason === "channels_not_listed";
};

/** What is said instead of the form when no kind has anything to choose. */
export function nothingToChooseWords(targetKinds, rules) {
  const slackWaits = isSlackWaiting(targetKinds);
  const states = NOTIFICATION_KINDS.map(({ kind }) =>
    kindState(targetKinds, kind),
  );
  const nobodyIsTold =
    rules?.length === 0 && !slackWaits && !states.includes("unknown");
  const why = NOTIFICATION_KINDS.map(
    ({ kind, none, off, reasons, unsaid }, i) =>
      ({
        ready: none,
        unknown: unsaid,
        // A reason that is not known here reads like none.
        unavailable: reasons?.[rowOf(targetKinds, kind)?.reason] ?? off,
      })[states[i]],
  );
  return [
    nobodyIsTold
      ? "Nobody can be told yet."
      : "There is nobody to choose for a new rule.",
    ...why,
    slackWaits
      ? "The app has no page yet to add a webhook subscription."
      : "The app has no page yet to connect Slack for these messages or to add a webhook subscription.",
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
