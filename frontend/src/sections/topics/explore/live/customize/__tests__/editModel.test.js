import { describe, expect, it } from "vitest";
import {
  POSITION_SORT,
  changeLine,
  doneText,
  firstListLine,
  hiddenText,
  historyVersions,
  isOther,
  largest,
  mergeable,
  mergedText,
  mergedTopic,
  moveBy,
  moveTo,
  movedText,
  previewBody,
  renamedText,
  reordered,
  sortChoices,
} from "../editModel";

const SORTS = [{ id: "sessions", label: "Most sessions" }];
const WITH_ORDER = [...SORTS, POSITION_SORT];
const topic = (id, sessions, extra = {}) => ({
  id,
  name: id.toUpperCase(),
  sessions,
  outcomes: { resolved: sessions - 1, partial: 0, escalated: 0, unresolved: 1 },
  ...extra,
});

describe("Your order", () => {
  it("is offered once a topic has a position, or while it is chosen", () => {
    const placed = [topic("a", 3, { position: 0 })];
    expect(sortChoices(SORTS, [topic("a", 3)], "sessions")).toEqual(SORTS);
    expect(sortChoices(SORTS, placed, "sessions")).toEqual(WITH_ORDER);
    expect(sortChoices(SORTS, [], "position")).toEqual(WITH_ORDER);
  });
  it("moves a topic up or down one place, and nowhere past an end", () => {
    expect(moveBy(["a", "b", "c"], "c", -1)).toEqual(["a", "c", "b"]);
    expect(moveBy(["a", "b", "c"], "a", 1)).toEqual(["b", "a", "c"]);
    expect(moveBy(["a", "b"], "a", -1)).toBeNull();
    expect(moveBy(["a", "b"], "b", 1)).toBeNull();
    expect(moveTo(["a", "b", "c"], "a", 2)).toEqual(["b", "c", "a"]);
    expect(reordered(["a", "b"], ["a", "b"])).toBe(false);
    expect(reordered(["a", "b"], ["b", "a"])).toBe(true);
  });
  it("says where the topic went and how long the order stays", () => {
    expect(movedText("Refunds", 3)).toBe(
      "Moved “Refunds” to position 3. Your order stays until you pick a Sort option.",
    );
  });
});

describe("merging", () => {
  it("keeps the biggest topic's name and leaves out topics still sorting", () => {
    const picked = [
      topic("a", 10),
      topic("b", 30),
      topic("c", 50, { sorting: { done: 1 } }),
    ];
    const { ready, skipped } = mergeable(picked);
    expect(ready.map((t) => t.id)).toEqual(["a", "b"]);
    expect(skipped).toBe(1);
    expect(largest(ready).id).toBe("b");
  });
  it("adds up the units and outcomes of every topic in it", () => {
    const merged = mergedTopic([topic("a", 10), topic("b", 30)], "B");
    expect(merged).toMatchObject({ name: "B", sessions: 40 });
    expect(merged.outcomes).toMatchObject({ resolved: 38, unresolved: 2 });
    expect(mergedTopic([{ id: "x", sessions: 4 }], "X").outcomes).toBeNull();
  });
  it("says what moved where", () => {
    const sources = [topic("a", 1200), topic("c", 3)];
    const text = mergedText(sources, topic("b", 9), "runs");
    expect(text).toBe("Merged “A”, “C” into “B”. 1,203 runs now count there.");
  });
});

describe("messages", () => {
  it("says a renamed topic shows its new name on past and new units", () => {
    expect(renamedText("Billing", "sessions")).toBe(
      "Renamed to “Billing”. Past and new sessions show the new name.",
    );
  });
  it("hides a sorted topic under Other, and removes one still sorting", () => {
    const sorting = topic("a", 0, { sorting: { done: 0 } });
    expect(hiddenText(topic("a", 1500), "sessions")).toBe(
      "Hid “A”. Its 1,500 sessions now show under Other.",
    );
    expect(hiddenText(sorting, "sessions")).toBe("Removed “A”.");
    // One a person added: the server removes it and sorts again.
    const added = hiddenText(topic("a", 0), "runs", { resort: "queued" });
    expect(added).toBe("Removed “A”.");
    // One that couldn't sort: removed, with nothing to sort again.
    const unsorted = topic("a", 0, { chips: ["unsorted"] });
    expect(hiddenText(unsorted, "runs", { resort: "none" })).toBe(
      "Removed “A”.",
    );
  });
  it("names the saved version on Done, or that nothing changed", () => {
    expect(doneText({ changed: true, version: 14 })).toBe(
      "Changes saved · version 14 of this topic list",
    );
    expect(doneText({ changed: false, version: 13 })).toBe(
      "No changes. The topic list is still version 13.",
    );
    expect(doneText({ changed: true })).toBe("Changes saved");
  });
  it("knows the catch-all Other", () => {
    expect(isOther({ name: " other " })).toBe(true);
    expect(isOther({ name: "Others" })).toBe(false);
  });
});

describe("the preview of a topic of your own", () => {
  const form = (name, examples = ["", "", ""]) => ({
    name,
    description: " ",
    examples,
  });
  it("reads nothing until a name or a phrase has 2 letters", () => {
    expect(previewBody("p1", "want", form("a"))).toBeNull();
    expect(previewBody("p1", "want", form("", ["", "ok", ""]))).toEqual({
      project_id: "p1",
      lens: "want",
      name: "",
      description: "",
      examples: ["ok"],
    });
    expect(previewBody("p1", "want", form(" Price match "))).toMatchObject({
      name: "Price match",
      examples: [],
    });
  });
});

describe("topic list history", () => {
  const PRIYA = { id: "u1", name: "Priya" };
  const edit = (op, version, payload, actor = PRIYA) => ({
    id: `${op}-${version}`,
    op,
    payload,
    actor,
    at: "2026-12-10T10:00:00Z",
    taxonomy_version: version,
  });
  it("words each kind of change", () => {
    const rename = edit("rename", 2, { from: "Refund", name: "Refunds" });
    const merge = edit("merge", 3, {
      topic_ids: ["a", "b"],
      names: { a: "Parcel", b: "Order" },
      into_name: "Track an order",
    });
    const hide = edit("hide", 4, {
      topic_ids: ["a"],
      names: { a: "Test" },
      removed: [],
    });
    const remove = edit("hide", 4, {
      topic_ids: ["a"],
      names: { a: "Test" },
      removed: ["a"],
    });
    const split = edit("split", 5, {
      topic_ids: ["s"],
      names: { s: "Billing", x: "Invoices", y: "Refunds" },
      parts: [{ name: "Invoices" }, { name: "Refunds" }],
    });
    const accept = edit("accept", 6, { name: "Price match" });
    const moved = edit("reorder", 6, {
      moved: { name: "Refunds", position: 2 },
    });
    expect(changeLine(rename)).toBe("Renamed “Refund” to “Refunds”");
    expect(changeLine(merge)).toBe(
      "Merged “Parcel”, “Order” into “Track an order”",
    );
    expect(changeLine(hide)).toBe("Hid “Test”");
    expect(changeLine(remove)).toBe("Removed “Test”");
    expect(changeLine(split)).toBe("Split “Billing” into 2 topics");
    expect(changeLine(accept)).toBe(
      "Added “Price match” from Review new topics",
    );
    expect(changeLine(moved)).toBe("Moved “Refunds” to position 2");
  });
  // A merge from Review names the suggestion and its target (never
  // "undefined"), and its undo says what was undone.
  it("words Review merges and their undos", () => {
    const merged = edit("accept", 7, {
      action: "merge",
      topic_id: "t",
      name: "Flu shot booking",
      into_name: "Book an appointment",
    });
    expect(changeLine(merged)).toBe(
      "Merged “Flu shot booking” into “Book an appointment” from Review new topics",
    );
    const older = edit("accept", 7, { action: "merge", topic_id: "t" });
    expect(changeLine(older)).toBe(
      "Merged a new topic into a topic from Review new topics",
    );
    expect(changeLine(older)).not.toMatch(/undefined/);
    const undoMerge = edit("undo", 8, { review_id: "r", undo_of: "merge" });
    expect(changeLine(undoMerge)).toBe(
      "Undid a merge from Review new topics; the topic waits there again",
    );
    const undoIgnore = edit("undo", 9, { review_id: "r", undo_of: "ignore" });
    expect(changeLine(undoIgnore)).toBe(
      "Undid an ignore in Review new topics; the topic waits there again",
    );
  });
  it("names the change an undo undid", () => {
    const versions = historyVersions(
      {
        version: 3,
        edits: [
          edit("undo", 3, { edit_id: "hide-2", op: "hide" }),
          edit("hide", 2, { topic_ids: ["t"], names: { t: "Fix CI" } }),
        ],
      },
      "u1",
    );
    expect(versions[0].changes).toEqual(["Undid: hid “Fix CI”"]);
    // One whose change is past the history's page: its kind at least.
    expect(changeLine(edit("undo", 4, { edit_id: "old", op: "split" }))).toBe(
      "Undid a split",
    );
  });
  it("groups changes by version, newest first, with who made them", () => {
    const someone = { id: "u2", name: "" };
    const versions = historyVersions(
      {
        version: 3,
        edits: [
          edit("reorder", 3, { moved: { name: "B", position: 1 } }),
          edit("rename", 3, { from: "A", name: "B" }, someone),
          edit("hide", 2, { topic_ids: ["t"], names: { t: "T" } }),
        ],
      },
      "u1",
    );
    expect(versions.map((v) => v.version)).toEqual([3, 2]);
    expect(versions[0]).toMatchObject({
      current: true,
      who: ["You", "Someone"],
      changes: ["Moved “B” to position 1", "Renamed “A” to “B”"],
    });
    expect(versions[1]).toMatchObject({ current: false, who: ["You"] });
  });
  it("leads with a version the nightly run made", () => {
    const versions = historyVersions({
      version: 5,
      edits: [edit("rename", 4, { from: "A", name: "B" })],
    });
    expect(versions[0]).toMatchObject({
      version: 5,
      current: true,
      who: ["Topics"],
    });
    expect(versions[1]).toMatchObject({ version: 4, who: ["Priya"] });
  });
  it("ends with the first list Topics made, with its date", () => {
    const versions = historyVersions({
      version: 2,
      current_at: "2026-12-10T10:00:00Z",
      first: {
        version: 1,
        at: "2026-11-02T09:00:00Z",
        topics: 9,
        units: "runs",
      },
      edits: [edit("rename", 2, { from: "A", name: "B" })],
    });
    expect(versions.map((v) => v.version)).toEqual([2, 1]);
    expect(versions[1]).toMatchObject({
      current: false,
      at: "2026-11-02T09:00:00Z",
      who: ["Topics"],
      changes: [
        "First topic list: 9 topics found in runs from the last 30 days",
      ],
    });
    expect(firstListLine({ topics: 1, units: "calls" })).toBe(
      "First topic list: 1 topic found in calls from the last 30 days",
    );
  });
  it("leads with a list Topics made again, leaving out the old list's changes", () => {
    // Set up again after these edits: version 1 is the newest, and the
    // edits numbered 7 and 6 were made on the list it replaced.
    const versions = historyVersions({
      version: 1,
      current_at: "2026-12-18T22:00:00Z",
      first: {
        version: 1,
        at: "2026-12-18T22:00:00Z",
        topics: 4,
        units: "runs",
      },
      edits: [edit("rename", 7, { from: "A", name: "B" }), edit("hide", 6, {})],
    });
    expect(versions).toHaveLength(1);
    expect(versions[0]).toMatchObject({
      version: 1,
      current: true,
      at: "2026-12-18T22:00:00Z",
      changes: [
        "First topic list: 4 topics found in runs from the last 30 days",
      ],
    });
  });
  it("leaves out changes numbered past the current version", () => {
    const versions = historyVersions({
      version: 1,
      edits: [edit("rename", 7, { from: "A", name: "B" })],
    });
    expect(versions).toEqual([
      expect.objectContaining({
        version: 1,
        current: true,
        changes: ["Updated by the nightly run"],
      }),
    ]);
  });
  // Was: a number that came back was listed again ([3, 2, 3]), so QA saw
  // "Version 2" twice with different days' changes. A number that rises
  // again (newest first) was used on a list Topics made again; it and what
  // is older are left out.
  it("lists no version twice where the count started over", () => {
    const at = (name, version, time) => ({
      ...edit("rename", version, { from: "A", name }),
      id: `${name}-${time}`,
      at: `2026-12-1${time}T10:00:00Z`,
    });
    const versions = historyVersions({
      version: 3,
      edits: [at("c", 3, 6), at("b", 2, 5), at("a", 13, 4), at("z", 2, 3)],
    });
    expect(versions.map((v) => v.version)).toEqual([3, 2]);
    expect(versions.map((v) => v.current)).toEqual([true, false]);
    expect(versions[0].changes).toEqual(["Renamed “A” to “c”"]);
    expect(versions[1].changes).toEqual(["Renamed “A” to “b”"]);
  });
});
