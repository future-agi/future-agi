// What the activity of a deployment says about its changes: who made each one,
// and which settings a revision changed. The server compares the settings when a
// change ends and names them, never their values.

import { bundleDigests } from "./revisionDiff";

/** The event of a history entry: the same change, ended at the same moment. */
export const eventOf = (entry, events) =>
  events?.find(
    ({ operation, revision, at }) =>
      operation === entry.action &&
      revision === entry.revision &&
      at === entry.at,
  );

/** The last deploy of a revision that says what it changed. */
const settingsEventOf = (revision, events) =>
  events?.findLast(
    (event) =>
      event.operation === "deploy" &&
      event.revision === revision &&
      event.previousRevision !== null &&
      event.changes,
  );

const each = (names, words) => (names ?? []).map((name) => `${name} ${words}`);

function changedSettings({ env, secretRefs, size, studio }) {
  return [
    ...each(env?.added, "added"),
    ...each(env?.replaced, "has a new value"),
    ...each(env?.removed, "removed"),
    ...each(secretRefs?.added, "added (secret)"),
    ...each(secretRefs?.removed, "removed (secret)"),
    ...(size
      ? [`size ${size.from ?? "default"} to ${size.to ?? "default"}`]
      : []),
    ...(studio ? [`Studio page ${studio.to ? "on" : "off"}`] : []),
  ];
}

/** Without that event the names still tell what came and what went. */
function changedNames(before, after) {
  const names = (record) => ({
    env: Object.keys(record.env ?? {}),
    secretRefs: record.secretRefs ?? [],
  });
  const old = names(before);
  const now = names(after);
  const only = (list, others) => list.filter((name) => !others.includes(name));
  return changedSettings({
    env: { added: only(now.env, old.env), removed: only(old.env, now.env) },
    secretRefs: {
      added: only(now.secretRefs, old.secretRefs),
      removed: only(old.secretRefs, now.secretRefs),
    },
  }).sort();
}

/**
 * What a revision changed against the one that was live when it was deployed:
 * `{ from, changes }`, or null when that is not known or nothing is known to
 * have changed.
 */
export function revisionChanges(deployment, revision, events) {
  const event = settingsEventOf(revision.revision, events);
  const entry = (deployment.history ?? []).findLast(
    ({ action, revision: number }) =>
      action === "deploy" && number === revision.revision,
  );
  const from = event?.previousRevision ?? entry?.previousRevision;
  const before = (deployment.revisions ?? []).find(
    (other) => other.revision === from,
  );
  if (!from || from === revision.revision) return null;
  const [old, now] = before ? bundleDigests(before, revision) : [];
  const files = old && now && old !== now;
  let settings = [];
  if (event) settings = changedSettings(event.changes);
  else if (before) settings = changedNames(before, revision);
  const changes = [...(files ? ["new project files"] : []), ...settings];
  return changes.length > 0 ? { from, changes } : null;
}

/** The server's own work: its automatic roll back, its guard, its scaling. */
const SERVER = /^(?:system(?::|$)|control-plane$|autoscaler$|deployment-)/;

/** The end of a deploy that a hook asked for, which names its revision. */
const isHookEnd = (entry) => (event) =>
  event.operation === "deploy_hook" &&
  event.outcome !== "accepted" &&
  entry.action === "deploy" &&
  event.revision === entry.revision;

/**
 * What started a change by itself, or "". The server books a push under the
 * person who connected the repository, and a deploy hook under the one who made
 * it: neither of them did anything. The key of the request tells them apart.
 */
function startedBy(entry, event, events, revisions) {
  const key = event?.requestId ?? "";
  if (key.startsWith("deploy-hook-") || events?.some(isHookEnd(entry)))
    return "a deploy hook";
  if (!key.startsWith("github-push-")) return "";
  const commit = revisions?.find(
    ({ revision }) => revision === entry.revision,
  )?.source?.commit;
  return `a push to GitHub${commit ? ` (commit ${commit.slice(0, 7)})` : ""}`;
}

/**
 * Who made a change, in the middle of a sentence. `people` names the members of
 * the organization by their user ID, `userId` is the reader's own. An account ID
 * says nothing to a person, so it is never shown. Null while nothing is known:
 * before the activity or, for a member, the list of members is read, and for a
 * server that sends no user IDs.
 */
export function whoMade(
  entry,
  event,
  { userId, people, events, revisions } = {},
) {
  const actor = event?.actor ?? entry.by ?? "";
  if (SERVER.test(actor)) return "the server";
  const started = startedBy(entry, event, events, revisions);
  if (started) return started;
  const member = event?.actorHostUserId;
  if (member && String(member) === String(userId)) return "you";
  const name = people?.get(String(member)) ?? event?.actorDisplayName;
  if (name) return name;
  if (/^key[_-]/.test(actor)) return "an access key";
  if (member === undefined || (member && !people)) return null;
  return "somebody with access";
}

/** The members the reader does not know by themselves. */
export const unnamedMembers = (events, userId) => [
  ...new Set(
    (events ?? [])
      .map(({ actorHostUserId }) => actorHostUserId)
      .filter((id) => id && String(id) !== String(userId)),
  ),
];
