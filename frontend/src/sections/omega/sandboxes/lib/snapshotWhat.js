import { joinNames } from "./offerCopy";
import { WORKSPACE_ROOT } from "./runOptions";

/**
 * What a snapshot gives back when it is restored: everything, or only one
 * folder or file (`subpath`; the server does not say which of the two). The
 * whole path is named, so that nobody reads "data" as a word.
 */
export const onlyPath = (snapshot) =>
  snapshot?.subpath ? `${WORKSPACE_ROOT}/${snapshot.subpath}` : "";

/**
 * "Only /workspace/data", or "Files snapshot" for one of everything; after its
 * name, where the person who took it gave it one (from the command line).
 */
export const snapshotTitle = (snapshot) =>
  [
    snapshot?.name,
    onlyPath(snapshot) ? `Only ${onlyPath(snapshot)}` : "Files snapshot",
  ]
    .filter(Boolean)
    .join(" · ");

const MOST_NAMED = 4;

/**
 * "2 of everything and 1 of only /workspace/data", or "" where all of them are
 * of everything and nothing has to be told apart.
 */
export function whatTheyHold(snapshots) {
  const counts = new Map();
  for (const snapshot of snapshots) {
    const path = onlyPath(snapshot);
    counts.set(path, (counts.get(path) ?? 0) + 1);
  }
  if (counts.size === 0 || (counts.size === 1 && counts.has(""))) return "";
  const named = [...counts]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([path, n]) => `${n} of ${path ? `only ${path}` : "everything"}`);
  const more = named.length - MOST_NAMED;
  return joinNames(
    more > 0
      ? [
          ...named.slice(0, MOST_NAMED),
          `others of ${more} more folder${more === 1 ? "" : "s"}`,
        ]
      : named,
  );
}
