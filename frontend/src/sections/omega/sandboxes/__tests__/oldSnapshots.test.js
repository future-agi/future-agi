import { describe, expect, it, vi } from "vitest";

import {
  deleteEach,
  deletedLine,
  selectOldSnapshots,
} from "../lib/oldSnapshots";

const made = (id, createdAt) => ({ id, createdAt });

describe("old snapshots", () => {
  it("picks what is older than some days, and never one of the newest that are kept", () => {
    const now = Date.parse("2026-12-18T12:00:00Z");
    const snaps = [
      made("snap-old", "2026-11-01T11:00:00Z"),
      made("snap-new", "2026-12-18T11:00:00Z"),
      made("snap-mid", "2026-12-15T11:00:00Z"),
      made("snap-undated", "not a date"),
    ];
    const pick = (olderThanDays, keepNewest) =>
      selectOldSnapshots(snaps, { olderThanDays, keepNewest }, now).map(
        (snapshot) => snapshot.id,
      );
    expect(pick("7", "")).toEqual(["snap-old"]);
    expect(pick("", "1")).toEqual(["snap-mid", "snap-old", "snap-undated"]);
    expect(pick("1", "2")).toEqual(["snap-old"]);
    expect(pick("1", "3")).toEqual([]);
    expect(pick("", "")).toEqual([]);
    expect(pick("0", "-1")).toEqual([]);
  });

  it("deletes every one it can and says what became of each", async () => {
    const gone = Object.assign(new Error("Not found"), { status: 404 });
    const broken = new Error("The server had a problem.");
    const remove = vi
      .fn()
      .mockRejectedValueOnce(broken)
      .mockRejectedValueOnce(gone)
      .mockResolvedValue({ deleted: true });
    const snapshots = [made("a"), made("b"), made("c"), made("d")];
    const result = await deleteEach(snapshots, remove);
    expect(remove).toHaveBeenCalledTimes(4);
    expect(result).toEqual({
      deleted: 2,
      gone: 1,
      failed: [{ snapshot: snapshots[0], error: broken }],
    });
    expect(deletedLine(result)).toBe(
      "Deleted 2 snapshots. 1 was already gone.",
    );
    expect(deletedLine({ deleted: 0, gone: 1 })).toBe(
      "The snapshot was already gone.",
    );
  });
});
