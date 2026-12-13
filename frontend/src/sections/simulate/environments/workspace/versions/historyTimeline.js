import {
  VERSION_PIECES,
  isDiscarded,
} from "src/api/simulate-environments/versions";
import { fDate, fDateTime } from "src/utils/format-time";
import { VERSIONS_COPY } from "../workspace.constants";

// The DOM id of a version's row, so a link can scroll to it.
export const historyEntryId = (key) => `history-entry-${key}`;

// The History tab's filter values, one per piece; one is always picked.
export const HISTORY_KINDS = ["environment", "suite", "agent"];

const timeOf = (version) =>
  version.createdAt ? new Date(version.createdAt).getTime() : null;

// Badge keys, in display order. Their words live in VERSIONS_COPY.history.
const badgesOf = (piece, version, latestId) => {
  const badges = [];
  if (version.isDefault) badges.push(piece === "agent" ? "tested" : "inUse");
  if (version.id === latestId) badges.push("latest");
  if (version.status === "draft") badges.push("draft");
  return badges;
};

const originLineOf = (version) => {
  if (version.sourceKind === "bundle") {
    return version.builtAt
      ? `Uploaded bundle (built locally at ${fDateTime(version.builtAt)})`
      : "Uploaded bundle";
  }
  if (!version.origin) return null;
  const commit =
    version.origin === "push" && version.source?.commit_sha?.slice(0, 7);
  return [VERSIONS_COPY.origin[version.origin] || version.origin, commit]
    .filter(Boolean)
    .join(" · ");
};

// Every version of the three pieces as one list, newest first; versions with
// no creation time go last, in the order the server listed them.
export function timelineEntries(data) {
  if (!data) return [];
  const entries = VERSION_PIECES.flatMap((piece) => {
    const list = data[piece] || [];
    const newestActive = list
      .filter((one) => one.status === "active")
      .reduce(
        (best, one) =>
          best === null ||
          (timeOf(one) ?? -Infinity) > (timeOf(best) ?? -Infinity)
            ? one
            : best,
        null,
      );
    // Validate builds a candidate from the draft: one pending change, shown on the draft's row.
    const hasDraft = list.some((one) => one.status === "draft");
    const validating = list.some(
      (one) =>
        one.status === "candidate" && one.candidateState === "validating",
    );
    const pending = (version) =>
      version.status === "draft" ||
      (!hasDraft && version.status === "candidate");
    return list.map((version) => ({
      key: `${piece}:${version.id}`,
      piece,
      version,
      badges: [
        ...badgesOf(piece, version, newestActive?.id),
        ...(validating && pending(version) ? ["validating"] : []),
      ],
      // Kept in the list so a row shown while it was a draft can slide shut.
      hidden:
        isDiscarded(version) || (hasDraft && version.status === "candidate"),
      originLine: originLineOf(version),
    }));
  });
  return entries
    .map((entry, index) => ({ entry, index }))
    .sort((a, b) => {
      const ta = timeOf(a.entry.version);
      const tb = timeOf(b.entry.version);
      if (ta === null && tb === null) return a.index - b.index;
      if (ta === null) return 1;
      if (tb === null) return -1;
      return tb - ta || a.index - b.index;
    })
    .map(({ entry }) => entry);
}

export const filterEntries = (entries, kind) =>
  entries.filter((entry) => entry.piece === kind);

const dayKey = (date) =>
  `${date.getFullYear()}-${date.getMonth()}-${date.getDate()}`;

// Consecutive entries grouped under the local day they were made on.
export function groupByDay(entries, now = new Date()) {
  const today = dayKey(now);
  const yesterdayDate = new Date(now);
  yesterdayDate.setDate(now.getDate() - 1);
  const yesterday = dayKey(yesterdayDate);
  const { days } = VERSIONS_COPY.history;

  const groups = [];
  entries.forEach((entry) => {
    const time = timeOf(entry.version);
    const date = time === null ? null : new Date(time);
    const key = date ? dayKey(date) : "earlier";
    let label = days.earlier;
    if (key === today) label = days.today;
    else if (key === yesterday) label = days.yesterday;
    else if (date)
      label = fDate(
        date,
        date.getFullYear() === now.getFullYear() ? "MMM d" : "MMM d, yyyy",
      );
    const last = groups[groups.length - 1];
    if (last?.key === key) last.entries.push(entry);
    else groups.push({ key, label, entries: [entry] });
  });
  return groups;
}
