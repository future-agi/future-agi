import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { isUnsorted } from "../../topic/topicChips";

// Edit topics: what the list does in edit mode and what it says. Every
// change goes to the server at once (POST /tracer/topics/edits/) and can be
// undone; these helpers only order, count and word it.

// The most topics one reorder may name (the server's MAX_ORDER).
export const MAX_ORDER = 200;
// The sort that keeps the order someone set by dragging.
export const POSITION_SORT = { id: "position", label: "Your order" };
// The outcome buckets a merged bar adds up.
const BUCKETS = ["resolved", "partial", "escalated", "unresolved", "unclear"];
const OTHER = "other";

const quoted = (names) => names.map((name) => `“${name}”`).join(", ");

/** Whether a row is the catch-all Other, which is never edited. */
export const isOther = (topic) => {
  const name = String(topic?.name ?? "");
  return name.trim().toLowerCase() === OTHER;
};

/** Whether a topic is still being sorted into (it was just added or split). */
export const stillSorting = (topic) => Boolean(topic?.sorting);

/**
 * The Sort choices to offer: Your order shows once someone has set one (a
 * topic has a position) or while it is the sort chosen.
 */
export function sortChoices(sorts, topics, sortId) {
  const placed = (topics ?? []).some((t) => Number.isFinite(t?.position));
  return placed || sortId === POSITION_SORT.id
    ? [...sorts, POSITION_SORT]
    : sorts;
}

/** The ids in `order` with `id` moved by `step` places; null at an end. */
export function moveBy(order, id, step) {
  const from = order.indexOf(id);
  const to = from + step;
  if (from < 0 || to < 0 || to >= order.length) return null;
  return moveTo(order, id, to);
}

/** The ids in `order` with `id` at index `to`. */
export function moveTo(order, id, to) {
  const rest = order.filter((other) => other !== id);
  const at = Math.max(0, Math.min(to, rest.length));
  return [...rest.slice(0, at), id, ...rest.slice(at)];
}

/** Whether two orders differ. */
export const reordered = (a, b) =>
  a.length !== b.length || a.some((id, i) => id !== b[i]);

/** The topic with the most units: the name a merge keeps by default. */
export function largest(topics) {
  return (topics ?? []).reduce(
    (best, topic) =>
      !best || (topic.sessions ?? 0) > (best.sessions ?? 0) ? topic : best,
    null,
  );
}

/**
 * The topics a merge can take (those done sorting) and how many it leaves
 * out, in the order they were picked.
 */
export function mergeable(topics) {
  const ready = (topics ?? []).filter((t) => !stillSorting(t));
  return { ready, skipped: (topics ?? []).length - ready.length };
}

/**
 * One topic standing for the merge's result: the units and outcomes of
 * every topic in it, under the name it keeps.
 */
export function mergedTopic(topics, name) {
  const outcomes = Object.fromEntries(BUCKETS.map((b) => [b, 0]));
  let sessions = 0;
  let measured = false;
  (topics ?? []).forEach((topic) => {
    sessions += topic.sessions ?? 0;
    if (!topic.outcomes) return;
    measured = true;
    BUCKETS.forEach((b) => {
      outcomes[b] += topic.outcomes[b] ?? 0;
    });
  });
  const counts = measured ? outcomes : null;
  return { id: "merged", name, sessions, outcomes: counts };
}

// The messages each change shows, with Undo beside them. `many` is the
// project's word for its units ("sessions", "calls").

export const renamedText = (name, many) =>
  `Renamed to “${name}”. Past and new ${many} show the new name.`;

/**
 * What hiding a topic says. A topic still sorting, or one a person added,
 * is removed instead: the server says so by sorting again (`result.resort`
 * "queued"), since a part of a split topic, added too, is only hidden. A
 * person's topic that couldn't sort is removed too, with nothing to sort
 * again, so its chip says so.
 */
export function hiddenText(topic, many, result = null) {
  if (stillSorting(topic) || isUnsorted(topic) || result?.resort === "queued")
    return `Removed “${topic.name}”.`;
  return `Hid “${topic.name}”. Its ${formatCount(topic.sessions ?? 0)} ${many} now show under Other.`;
}

export function mergedText(sources, target, many) {
  const moved = sources.reduce((sum, t) => sum + (t.sessions ?? 0), 0);
  return `Merged ${quoted(sources.map((t) => t.name))} into “${target.name}”. ${formatCount(moved)} ${many} now count there.`;
}

export const movedText = (name, position) =>
  `Moved “${name}” to position ${position}. Your order stays until you pick a Sort option.`;

export const splitText = (name, parts, lensName, many) =>
  `Split “${name}” into ${parts} topics in ${lensName}. They fill in as ${many} are re-sorted.`;

export const addedText = (name, lensName) =>
  `Added “${name}” to ${lensName} · sorting 30 days`;

/** What Done says: a new version, or that nothing changed. */
export function doneText({ changed, version }) {
  const known = Number.isFinite(version);
  if (changed)
    return known
      ? `Changes saved · version ${version} of this topic list`
      : "Changes saved";
  return known
    ? `No changes. The topic list is still version ${version}.`
    : "No changes.";
}

/**
 * What the preview of a topic of your own reads (POST add-preview), or null
 * when nothing worth reading is typed: a name or a phrase of 2 letters.
 */
export function previewBody(projectId, lens, form) {
  const examples = form.examples.map((e) => e.trim()).filter(Boolean);
  const name = form.name.trim();
  if (name.length < 2 && !examples.some((e) => e.length >= 2)) return null;
  return {
    project_id: projectId,
    lens,
    name,
    description: form.description.trim(),
    examples,
  };
}

// ── Topic list history ──────────────────────────────────────────────────

const nameOf = (payload, id) => payload?.names?.[id] ?? null;
const namesOf = (payload) =>
  (payload?.topic_ids ?? []).map((id) => nameOf(payload, id)).filter(Boolean);

// What an undone change was, when the change itself isn't in the history.
const UNDONE = {
  rename: "a rename",
  hide: "a hide",
  unhide: "a show",
  merge: "a merge",
  unmerge: "an unmerge",
  split: "a split",
  add: "an added topic",
  reorder: "a new order",
  move_session: "a move of sessions",
  mark_handoff: "a hand-off mark",
};
const lowerFirst = (text) =>
  text ? text.charAt(0).toLowerCase() + text.slice(1) : text;

/**
 * One line saying what a change did, in the list's words. An undo names
 * the change it undid ("Undid: hid “Fix CI”"), found by id in `byId`.
 */
export function changeLine(edit, byId = null) {
  const p = edit?.payload ?? {};
  const names = namesOf(p);
  if (edit?.op === "undo") {
    const undone = byId?.get(String(p.edit_id ?? ""));
    if (undone && undone.op !== "undo")
      return `Undid: ${lowerFirst(changeLine(undone))}`;
    // Undone from Review new topics: the suggestion waits there again.
    if (p.undo_of === "merge")
      return "Undid a merge from Review new topics; the topic waits there again";
    if (p.undo_of === "ignore")
      return "Undid an ignore in Review new topics; the topic waits there again";
    return UNDONE[p.op] ? `Undid ${UNDONE[p.op]}` : "Undid a change";
  }
  switch (edit?.op) {
    case "rename":
      return p.from
        ? `Renamed “${p.from}” to “${p.name}”`
        : `Renamed a topic to “${p.name}”`;
    case "hide": {
      const removed = new Set(p.removed ?? []);
      const all = (p.topic_ids ?? []).every((id) => removed.has(id));
      return `${all && removed.size ? "Removed" : "Hid"} ${quoted(names)}`;
    }
    case "unhide":
      return `Showed ${quoted(names)} again`;
    case "merge":
      return `Merged ${quoted(names)} into “${p.into_name ?? "a topic"}”`;
    case "unmerge":
      return `Took ${quoted(names)} back out of “${p.into_name ?? "a topic"}”`;
    case "split": {
      const source = nameOf(p, p.topic_ids?.[0]);
      const parts = (p.parts ?? []).length;
      return `Split “${source ?? "a topic"}” into ${parts} topics`;
    }
    case "add":
      return `Added ${quoted(names)}`;
    case "accept":
      // A merge names the suggestion and its target; one recorded before
      // the names were kept says only what happened.
      if (p.action === "merge")
        return p.into_name
          ? `Merged ${p.name ? `“${p.name}”` : "a new topic"} into “${p.into_name}” from Review new topics`
          : "Merged a new topic into a topic from Review new topics";
      return p.name
        ? `Added “${p.name}” from Review new topics`
        : "Added a topic from Review new topics";
    case "ignore":
      return "Ignored a new topic in Review new topics";
    case "reorder":
      return p.moved
        ? `Moved “${p.moved.name}” to position ${p.moved.position}`
        : "Changed the order";
    case "move_session":
      return "Moved sessions to another topic";
    case "mark_handoff":
      return `Marked ${quoted(names)} as an expected hand-off`;
    default:
      return "Changed the topic list";
  }
}

/** "First topic list: 9 topics found in runs from the last 30 days". */
export function firstListLine(first) {
  const n = Number(first?.topics) || 0;
  const topics = `${formatCount(n)} topic${n === 1 ? "" : "s"}`;
  return `First topic list: ${topics} found in ${first?.units || "sessions"} from the last 30 days`;
}

const timeOf = (at) => (at ? Date.parse(at) : NaN);

/**
 * The versions of a topic list, newest first: each with when it was made,
 * who made it (`You` for `userId`) and what changed. Edits come newest
 * first, and each run of one version is one entry, so the list stays in
 * time order even where a number was used twice. Changes that keep the
 * version (a new order) join the version they were made on. The current
 * version leads, even when the nightly run made it; the first list Topics
 * made (`history.first`) ends it. Changes older than that first list, or
 * numbered past the current version, were made on a list Topics has since
 * made again, so they are left out.
 */
export function historyVersions(history, userId = null) {
  const first = history?.first ?? null;
  const since = timeOf(first?.at);
  const top = Number.isFinite(history?.version) ? history.version : Infinity;
  // Newest first, the numbers only fall. One that rises again was used on
  // a list Topics has since made again (the count started over), so it and
  // everything older belong to that list and are left out: no version is
  // listed twice. So is a change numbered past the current version.
  const edits = [];
  let floor = Infinity;
  const dated = (history?.edits ?? []).filter(
    (edit) => !(timeOf(edit.at) < since),
  );
  for (const edit of dated) {
    const v = edit.taxonomy_version;
    if (Number.isFinite(v)) {
      if (v > floor) break;
      floor = v;
    }
    if (!(v > top)) edits.push(edit);
  }
  const byId = new Map(edits.map((edit) => [String(edit.id), edit]));
  const versions = [];
  edits.forEach((edit) => {
    const v = Number.isFinite(edit.taxonomy_version)
      ? edit.taxonomy_version
      : 0;
    let group = versions.at(-1);
    if (!group || group.version !== v) {
      group = { version: v, at: edit.at, who: [], changes: [] };
      versions.push(group);
    }
    const who =
      edit.actor && userId && String(edit.actor.id) === String(userId)
        ? "You"
        : edit.actor?.name || "Someone";
    if (!group.who.includes(who)) group.who.push(who);
    group.changes.push(changeLine(edit, byId));
  });
  const current = history?.version ?? 0;
  const firstLine = first ? firstListLine(first) : null;
  // Whether the current version is the first list itself.
  const made = Boolean(first) && first.version === current;
  if (current > 0 && versions[0]?.version !== current)
    versions.unshift({
      version: current,
      at: history?.current_at ?? (made ? first.at : null),
      who: ["Topics"],
      changes: [made ? firstLine : "Updated by the nightly run"],
    });
  if (first && !versions.some((v) => v.changes.includes(firstLine))) {
    const own = versions.filter((v) => v.version === first.version).at(-1);
    if (own) {
      own.changes.push(firstLine);
      if (!own.who.includes("Topics")) own.who.push("Topics");
    } else {
      versions.push({
        version: first.version,
        at: first.at ?? null,
        who: ["Topics"],
        changes: [firstLine],
      });
    }
  }
  return versions.map((v, i) => ({ ...v, current: i === 0 }));
}
