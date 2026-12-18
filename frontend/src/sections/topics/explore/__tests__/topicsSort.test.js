import { describe, expect, it } from "vitest";
import {
  DEFAULT_SORT,
  TOPIC_SORTS,
  findTopics,
  sessionsOf,
  sortTopics,
  topicQuery,
  topicSort,
} from "../topicsSort";

const topic = (id, name, sessions, unresolved, rate) => ({
  id,
  name,
  sessions,
  outcomes: unresolved == null ? null : { unresolved },
  measure: { value: rate },
});

// Most sessions first, as the adapter lists them.
const TOPICS = [
  topic("b", "Billing", 10, 1, 0.8),
  topic("a", "account access", 6, 3, 1 / 3),
  topic("r", "Refunds", 4, 2, 0.25),
];
const ids = (topics) => topics.map((t) => t.id);

describe("topicSort", () => {
  it("offers four orders, most sessions first", () => {
    expect(TOPIC_SORTS.map((s) => s.label)).toEqual([
      "Most sessions",
      "Most unresolved",
      "Lowest resolution",
      "Name A–Z",
    ]);
    expect(DEFAULT_SORT.id).toBe("sessions");
  });

  it("falls back to most sessions for a missing or unknown id", () => {
    expect(topicSort(null)).toBe(DEFAULT_SORT);
    expect(topicSort("biggest-drop")).toBe(DEFAULT_SORT);
    expect(topicSort("name").label).toBe("Name A–Z");
  });
});

describe("sortTopics", () => {
  it.each([
    ["sessions", ["b", "a", "r"]],
    ["unresolved", ["a", "r", "b"]],
    ["resolution", ["r", "a", "b"]],
    ["name", ["a", "b", "r"]],
  ])("orders by %s", (sortId, order) => {
    expect(ids(sortTopics(TOPICS, sortId))).toEqual(order);
  });

  it("returns a copy, leaving the overview's list in its order", () => {
    const sorted = sortTopics(TOPICS, "name");
    expect(sorted).not.toBe(TOPICS);
    expect(ids(TOPICS)).toEqual(["b", "a", "r"]);
  });

  it("puts topics with no rate last, then by sessions", () => {
    const list = [
      topic("x", "X", 9, null, null),
      topic("y", "Y", 2, 1, 0.5),
      topic("z", "Z", 12, null, null),
    ];
    expect(ids(sortTopics(list, "resolution"))).toEqual(["y", "z", "x"]);
    // No outcomes counts as none unresolved.
    expect(ids(sortTopics(list, "unresolved"))).toEqual(["y", "z", "x"]);
  });

  it.each(TOPIC_SORTS.map((s) => s.id))(
    "keeps the catch-all topic last when ordering by %s",
    (sortId) => {
      // The most sessions, the most unresolved and the lowest rate: first in
      // every order but for being the catch-all.
      const list = [topic("o", " other ", 99, 50, 0.1), ...TOPICS];
      const sorted = ids(sortTopics(list, sortId));
      expect(sorted.at(-1)).toBe("o");
      expect(sorted.slice(0, -1)).toEqual(ids(sortTopics(TOPICS, sortId)));
    },
  );

  it("pins only the catch-all, not a topic whose name starts with Other", () => {
    const list = [topic("x", "Other payment issues", 1, 0, 0.9), ...TOPICS];
    expect(ids(sortTopics(list, "name"))).toEqual(["a", "b", "x", "r"]);
  });
});

describe("findTopics", () => {
  it("keeps the topics whose name contains the query, any case", () => {
    expect(ids(findTopics(TOPICS, "ACC"))).toEqual(["a"]);
    expect(ids(findTopics(TOPICS, "  re "))).toEqual(["r"]);
    expect(findTopics(TOPICS, "zzz")).toEqual([]);
  });

  it("keeps every topic for an empty or blank query", () => {
    expect(findTopics(TOPICS, "")).toBe(TOPICS);
    expect(findTopics(TOPICS, "   ")).toBe(TOPICS);
    expect(findTopics(TOPICS, undefined)).toBe(TOPICS);
    expect(topicQuery("  Bill ")).toBe("bill");
  });

  it("totals the sessions of the matches", () => {
    expect(sessionsOf(findTopics(TOPICS, "r"))).toBe(4);
    expect(sessionsOf(TOPICS)).toBe(20);
    expect(sessionsOf([])).toBe(0);
  });
});
