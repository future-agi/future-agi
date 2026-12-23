const DAY_MS = 24 * 60 * 60 * 1000;
const madeAt = (snapshot) => Date.parse(snapshot?.createdAt || "");

/**
 * The snapshots "Delete old snapshots" would delete, newest first: those older
 * than `olderThanDays`, but never one of the newest `keepNewest`. With only one
 * of the two filled in, that one alone decides; with none, nothing is old.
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
  return [...snapshots]
    .sort((a, b) => (madeAt(b) || 0) - (madeAt(a) || 0))
    .filter(
      (snapshot, index) =>
        (!byCount || index >= keep) &&
        // A snapshot without a date is never old enough.
        (!byAge || madeAt(snapshot) < nowMs - days * DAY_MS),
    );
}

const count = (n) => `${n} snapshot${n === 1 ? "" : "s"}`;

/** "Deleted 9 snapshots. 1 was already gone." */
export function deletedLine({ deleted, gone }) {
  const already =
    gone === 1 ? "1 was already gone." : `${gone} were already gone.`;
  if (deleted === 0 && gone > 0)
    return gone === 1
      ? "The snapshot was already gone."
      : `All ${gone} snapshots were already gone.`;
  return `Deleted ${count(deleted)}.${gone > 0 ? ` ${already}` : ""}`;
}

/**
 * Delete each snapshot, going on after one that fails. One that is already
 * gone is what was wanted. -> { deleted, gone, failed: [{ snapshot, error }] }
 */
export async function deleteEach(snapshots, remove, onProgress) {
  const result = { deleted: 0, gone: 0, failed: [] };
  for (const [index, snapshot] of snapshots.entries()) {
    onProgress?.(index);
    try {
      await remove(snapshot);
      result.deleted += 1;
    } catch (error) {
      if (error?.status === 404) result.gone += 1;
      else result.failed.push({ snapshot, error });
    }
  }
  return result;
}

export { count as countSnapshots };
