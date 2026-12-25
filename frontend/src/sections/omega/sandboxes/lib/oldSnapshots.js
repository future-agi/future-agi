import { tookTooLong } from "../api/makeOnce";
import { wasNotSent } from "./notSent";

const DAY_MS = 24 * 60 * 60 * 1000;
const madeAt = (snapshot) => Date.parse(snapshot?.createdAt || "");

/**
 * The snapshots "Delete old snapshots" would delete, newest first: those older
 * than `olderThanDays`, but never one of the newest `keepNewest`. With only one
 * of the two filled in, that one alone decides; with none, nothing is old.
 * A snapshot of one folder gives back only that folder, so it never counts in
 * the place of one of everything: the newest are kept for each folder.
 */
export function selectOldSnapshots(
  snapshots,
  { olderThanDays, keepNewest },
  nowMs = Date.now(),
) {
  if (!Array.isArray(snapshots)) return [];
  const days = Number(olderThanDays);
  const byAge = Number.isFinite(days) && days > 0;
  const keep = Number(keepNewest);
  const byCount = Number.isInteger(keep) && keep > 0;
  if (!byAge && !byCount) return [];
  const newer = new Map();
  return [...snapshots]
    .sort((a, b) => (madeAt(b) || 0) - (madeAt(a) || 0))
    .filter((snapshot) => {
      const folder = snapshot.subpath || "";
      const index = newer.get(folder) ?? 0;
      newer.set(folder, index + 1);
      return (
        (!byCount || index >= keep) &&
        // A snapshot without a date is never old enough.
        (!byAge || madeAt(snapshot) < nowMs - days * DAY_MS)
      );
    });
}

/**
 * Why the two numbers can't be used, or "". A wrong number would otherwise
 * count as no number at all, and the newest snapshots would not be kept.
 */
export function wrongNumber({ olderThanDays, keepNewest }) {
  const days = Number(olderThanDays);
  if (olderThanDays !== "" && !(days > 0 && Number.isFinite(days)))
    return '"Older than" takes a number of days above 0.';
  const keep = Number(keepNewest);
  if (keepNewest !== "" && !(Number.isInteger(keep) && keep >= 0))
    return '"Always keep the newest" takes a whole number, such as 3.';
  return "";
}

const has = (snapshots, one) =>
  snapshots.some((snapshot) => snapshot.id === one.id);

/**
 * Of the snapshots that were chosen, those that can still go by the list as it
 * is now: the newest ones are kept even when a newer one has disappeared since.
 * -> { targets, gone, kept } where `gone` and `kept` are numbers
 */
export function stillOld(chosen, snapshots, numbers) {
  const old = selectOldSnapshots(snapshots, numbers);
  const targets = chosen.filter((snapshot) => has(old, snapshot));
  const there = chosen.filter((snapshot) => has(snapshots, snapshot));
  return {
    targets,
    gone: chosen.length - there.length,
    kept: there.length - targets.length,
  };
}

const count = (n) => `${n} snapshot${n === 1 ? "" : "s"}`;

/** "Deleted 9 snapshots. 1 was already gone." */
export function deletedLine({ deleted, gone, vanished = 0, kept = 0 }) {
  const lines = [];
  if (deleted > 0) lines.push(`Deleted ${count(deleted)}.`);
  if (gone > 0)
    lines.push(
      `${deleted > 0 ? gone : count(gone)} ${gone === 1 ? "was" : "were"} already gone.`,
    );
  if (vanished > 0)
    lines.push(`${count(vanished)} ${vanished === 1 ? "is" : "are"} gone.`);
  if (kept > 0)
    lines.push(
      `${count(kept)} ${kept === 1 ? "is" : "are"} among the newest now and stayed.`,
    );
  return lines.join(" ");
}

/** For snapshots that are `late`: "3 snapshots may still be deleted: …" */
export const lateLine = (what) =>
  `${what} may still be deleted: the server is taking longer than usual. Look at the list again in a few minutes.`;

// Signed out or not allowed: the next one would get the same answer.
const REFUSED = new Set([401, 403]);

/**
 * Deletes each snapshot, going on after one that fails, unless the next one
 * would fail in the same way (`stopped` says why, `left` how many were not
 * tried and are still there). Afterwards the list says what became of the
 * others: an answer can be lost, and "not found" can be about the sandbox.
 * `gone`: somebody else was quicker. `vanished`: gone after an error in the
 * server, so nobody knows by whom. `unknown`: the list could not be read, and
 * they may be deleted. `late`: the server took too long to answer and goes on,
 * so one that is still in the list may be deleted in a while.
 * -> { deleted, gone, vanished, failed: [{ snapshot, error }], unknown: [same],
 *      late: [same], left, stopped }
 */
export async function deleteEach(snapshots, { remove, list, onProgress }) {
  const failures = [];
  let deleted = 0;
  let tried = 0;
  let stopped;
  for (const snapshot of snapshots) {
    onProgress?.(tried);
    tried += 1;
    try {
      await remove(snapshot);
      deleted += 1;
    } catch (error) {
      const before = failures[failures.length - 1];
      failures.push({ snapshot, error, at: tried });
      // Two in a row without any answer: the server can't be reached.
      const lost =
        !error?.status && before?.at === tried - 1 && !before.error?.status;
      if (REFUSED.has(error?.status) || lost) {
        stopped = error;
        break;
      }
    }
  }
  const now = failures.length > 0 ? await list().catch(() => null) : null;
  const failed = [];
  const unknown = [];
  const late = [];
  let gone = 0;
  let vanished = 0;
  for (const { snapshot, error } of failures) {
    // A refusal says that this request deleted nothing. Any other failure
    // doesn't, and without an answer it was most likely this one.
    const refused =
      wasNotSent(error) || (error?.status >= 400 && error.status < 500);
    if (tookTooLong(error) && (!now || has(now, snapshot)))
      late.push({ snapshot, error });
    else if (now ? has(now, snapshot) : refused)
      failed.push({ snapshot, error });
    else if (!now) unknown.push({ snapshot, error });
    else if (refused) gone += 1;
    else if (error?.status) vanished += 1;
    else deleted += 1;
  }
  const untried = snapshots.slice(tried);
  const { length: left } = now
    ? untried.filter((snapshot) => has(now, snapshot))
    : untried;
  gone += untried.length - left;
  return { deleted, gone, vanished, failed, unknown, late, left, stopped };
}

export { count as countSnapshots };
