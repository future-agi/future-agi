import { describe, expect, it, vi } from "vitest";
import { QueryClient } from "@tanstack/react-query";
import { invalidateTopics, isTopicsKeyOf, topicsKeys } from "../topicsKeys";

describe("topicsKeys", () => {
  it("keys every read under topics and the project", () => {
    expect(topicsKeys.all).toEqual(["topics"]);
    expect(topicsKeys.config("p1")).toEqual(["topics", "p1", "config"]);
    expect(topicsKeys.overview("p1", "want", { start: "s" })).toEqual([
      "topics",
      "p1",
      "overview",
      "want",
      { start: "s" },
    ]);
    expect(topicsKeys.measures("p1", "short")).toEqual([
      "topics",
      "p1",
      "measures",
      "short",
    ]);
    expect(topicsKeys.changes("p1", "want", { m: 1 })).toEqual([
      "topics",
      "p1",
      "changes",
      "want",
      { m: 1 },
    ]);
    expect(topicsKeys.topic("p1", "t1", {})).toEqual([
      "topics",
      "p1",
      "topic",
      "t1",
      {},
    ]);
    expect(topicsKeys.edits("p1", "want")).toEqual([
      "topics",
      "p1",
      "edits",
      "want",
    ]);
    expect(topicsKeys.mapExplain("p1", { a: 1 })).toEqual([
      "topics",
      "p1",
      "mapExplain",
      { a: 1 },
    ]);
    expect(topicsKeys.pricing("p1")).toEqual(["topics", "p1", "pricing"]);
  });

  it("keys alerts by topic, or all of them", () => {
    expect(topicsKeys.alerts("p1", "t1")).toEqual([
      "topics",
      "p1",
      "alerts",
      "t1",
    ]);
    expect(topicsKeys.alerts("p1", null)).toEqual([
      "topics",
      "p1",
      "alerts",
      "all",
    ]);
    expect(topicsKeys.alerts("p1")).toEqual(["topics", "p1", "alerts", "all"]);
  });

  it("sorts lookup ids so the same set shares a key", () => {
    expect(topicsKeys.lookup("p1", ["b", "a"])).toEqual(
      topicsKeys.lookup("p1", ["a", "b"]),
    );
    expect(topicsKeys.lookup("p1", ["b", "a"])[3]).toEqual(["a", "b"]);
  });

  it("keys the All projects reads under org", () => {
    expect(topicsKeys.org({ range: "7d" })).toEqual([
      "topics",
      "org",
      { range: "7d" },
    ]);
  });

  it("matches a project's keys and the org keys only", () => {
    expect(isTopicsKeyOf(["topics", "p1", "config"], "p1")).toBe(true);
    expect(isTopicsKeyOf(["topics", "org", {}], "p1")).toBe(true);
    expect(isTopicsKeyOf(["topics", "p2", "config"], "p1")).toBe(false);
    expect(isTopicsKeyOf(["insights", "p1"], "p1")).toBe(false);
  });
});

describe("invalidateTopics", () => {
  it("invalidates only the project's Topics keys and the org keys", async () => {
    const client = new QueryClient();
    const keys = [
      topicsKeys.config("p1"),
      topicsKeys.edits("p1", "want"),
      topicsKeys.org({}),
      topicsKeys.config("p2"),
      ["insights", "p1"],
    ];
    keys.forEach((key) => client.setQueryData(key, { ok: true }));
    const spy = vi.spyOn(client, "invalidateQueries");
    await invalidateTopics(client, "p1");
    expect(spy).toHaveBeenCalledTimes(1);
    const stale = keys.map((key) => client.getQueryState(key)?.isInvalidated);
    expect(stale).toEqual([true, true, true, false, false]);
  });
});
