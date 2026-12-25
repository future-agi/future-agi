import { describe, expect, it, vi } from "vitest";

import {
  deleteEach,
  deletedLine,
  selectOldSnapshots,
  stillOld,
  wrongNumber,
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

  it("keeps the newest of the list as it is now, not as it was", () => {
    const [a, b, c] = [
      made("a", "2026-12-18T11:00:00Z"),
      made("b", "2026-12-17T11:00:00Z"),
      made("c", "2026-12-16T11:00:00Z"),
    ];
    const numbers = { olderThanDays: "", keepNewest: "1" };
    const chosen = selectOldSnapshots([a, b, c], numbers);
    expect(stillOld(chosen, [a, b, c], numbers)).toEqual({
      targets: [b, c],
      gone: 0,
      kept: 0,
    });
    // `a` was deleted since, so `b` is the newest now.
    expect(stillOld(chosen, [b, c], numbers)).toEqual({
      targets: [c],
      gone: 0,
      kept: 1,
    });
    // A new one was taken since: it is never added to what was chosen.
    const fresh = made("fresh", "2026-12-19T11:00:00Z");
    expect(stillOld(chosen, [fresh, a, c], numbers)).toEqual({
      targets: [c],
      gone: 1,
      kept: 0,
    });
  });

  it.each([
    ["", "", ""],
    ["7", "3", ""],
    ["0.5", "0", ""],
    ["0", "", '"Older than" takes'],
    ["-1", "3", '"Older than" takes'],
    ["7", "1.5", '"Always keep the newest" takes'],
    ["7", "-1", '"Always keep the newest" takes'],
    ["7", "three", '"Always keep the newest" takes'],
  ])("older than %j and keep %j: %j", (olderThanDays, keepNewest, says) => {
    const line = wrongNumber({ olderThanDays, keepNewest });
    expect(line.startsWith(says)).toBe(true);
    expect(line === "").toBe(says === "");
  });

  const refusal = (status, message = `Error ${status}`) =>
    Object.assign(new Error(message), { status });
  /** Deletes a to d; `answers` says what each one gets, `now` what is left. */
  async function run(answers, now = async () => []) {
    const remove = vi.fn(async ({ id }) => {
      if (answers[id]) throw answers[id];
    });
    const list = vi.fn(now);
    const snapshots = [made("a"), made("b"), made("c"), made("d")];
    const result = await deleteEach(snapshots, { remove, list });
    return { result, remove, list, snapshots };
  }

  it("deletes every one it can and says what became of each", async () => {
    const broken = refusal(500);
    const { result, remove, snapshots } = await run(
      { a: broken, b: refusal(404) },
      async () => [made("a")],
    );
    expect(remove).toHaveBeenCalledTimes(4);
    expect(result).toEqual({
      deleted: 2,
      gone: 1,
      vanished: 0,
      failed: [{ snapshot: snapshots[0], error: broken }],
      unknown: [],
      late: [],
      left: 0,
    });
    expect(deletedLine(result)).toBe(
      "Deleted 2 snapshots. 1 was already gone.",
    );
    expect(deletedLine({ deleted: 0, gone: 1 })).toBe(
      "1 snapshot was already gone.",
    );
    expect(deletedLine({ deleted: 1, gone: 0, kept: 1 })).toBe(
      "Deleted 1 snapshot. 1 snapshot is among the newest now and stayed.",
    );
  });

  it("reads the list only when one has failed", async () => {
    const { result, list } = await run({});
    expect(result).toMatchObject({ deleted: 4, gone: 0, failed: [], left: 0 });
    expect(list).not.toHaveBeenCalled();
  });

  it("counts one as gone only when the list no longer has it", async () => {
    const missing = refusal(404, "Sandbox not found.");
    const all = { a: missing, b: missing, c: missing, d: missing };
    const still = await run(all, async () => [made("a"), made("b")]);
    expect(still.result).toMatchObject({ deleted: 0, gone: 2 });
    expect(still.result.failed).toHaveLength(2);
    // Without a list nothing can be told, so nothing is called gone.
    const unread = await run(all, async () => {
      throw missing;
    });
    expect(unread.result).toMatchObject({ deleted: 0, gone: 0 });
    expect(unread.result.failed).toHaveLength(4);
  });

  it("doesn't call one failed that the server may still delete", async () => {
    const slow = { a: refusal(504), b: refusal(504), c: refusal(500) };
    const { result, snapshots } = await run(slow, async () => [
      made("b"),
      made("c"),
    ]);
    expect(result).toMatchObject({ deleted: 1, vanished: 1, unknown: [] });
    expect(result.late.map((one) => one.snapshot)).toEqual([snapshots[1]]);
    expect(result.failed.map((one) => one.snapshot)).toEqual([snapshots[2]]);
    const unread = await run({ a: refusal(504) }, async () => {
      throw new Error("No connection");
    });
    expect(unread.result).toMatchObject({ deleted: 3, unknown: [] });
    expect(unread.result.late).toHaveLength(1);
  });

  it("counts one as deleted when only its answer was lost", async () => {
    const { result } = await run({ b: new Error("No connection") });
    expect(result).toMatchObject({ deleted: 4, gone: 0, failed: [], left: 0 });
  });

  it("doesn't say who deleted one that is gone after a server error", async () => {
    const { result } = await run({ a: refusal(502), b: refusal(500) });
    expect(result).toMatchObject({ deleted: 2, gone: 0, vanished: 2 });
    expect(deletedLine(result)).toBe(
      "Deleted 2 snapshots. 2 snapshots are gone.",
    );
  });

  it("doesn't know about lost answers when the list can't be read", async () => {
    const lost = new Error("No connection");
    const answers = { a: refusal(404), b: refusal(502), c: lost };
    const { result, snapshots } = await run(answers, async () => {
      throw lost;
    });
    expect(result).toMatchObject({ deleted: 1, gone: 0, vanished: 0, left: 0 });
    expect(result.failed).toEqual([
      { snapshot: snapshots[0], error: answers.a },
    ]);
    expect(result.unknown.map(({ snapshot }) => snapshot.id)).toEqual([
      "b",
      "c",
    ]);
  });

  it.each([401, 403])("stops at %i, which all would get", async (status) => {
    const { result, remove } = await run({ b: refusal(status) }, async () => [
      made("b"),
      made("c"),
      made("d"),
    ]);
    expect(remove).toHaveBeenCalledTimes(2);
    expect(result).toMatchObject({ deleted: 1, gone: 0, left: 2 });
    expect(result.stopped.status).toBe(status);
  });

  it("doesn't count one as its own that was refused and is gone", async () => {
    const { result } = await run({ a: refusal(403) }, async () => [
      made("b"),
      made("c"),
      made("d"),
    ]);
    expect(result).toMatchObject({ deleted: 0, gone: 1, failed: [], left: 3 });
  });

  it("counts those it did not try as gone when they are", async () => {
    const { result } = await run({ a: refusal(403) }, async () => [made("c")]);
    expect(result).toMatchObject({ deleted: 0, gone: 3, failed: [], left: 1 });
  });

  it("stops after two in a row without any answer", async () => {
    const lost = new Error("No connection");
    const { remove } = await run({ a: lost, c: lost, d: lost });
    expect(remove).toHaveBeenCalledTimes(4);
    const twice = await run({ a: lost, b: lost }, async () => [
      made("c"),
      made("d"),
    ]);
    expect(twice.remove).toHaveBeenCalledTimes(2);
    expect(twice.result).toMatchObject({ deleted: 2, left: 2, stopped: lost });
  });
});
