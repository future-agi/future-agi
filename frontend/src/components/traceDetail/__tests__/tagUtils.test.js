import { describe, expect, it } from "vitest";
import { normalizeTag, parseTagList, readTraceDetailTags } from "../tagUtils";

// A tag write replaces the whole list, so a detail response it cannot read
// must not count as "no tags".
describe("readTraceDetailTags", () => {
  it("reads the trace's tag list", () => {
    expect(readTraceDetailTags({ trace: { tags: ["prod"] } })).toEqual([
      "prod",
    ]);
    expect(readTraceDetailTags({ trace: { tags: [] } })).toEqual([]);
    expect(readTraceDetailTags({ trace: { tags: '["prod"]' } })).toEqual([
      "prod",
    ]);
  });

  it.each([
    ["no result", undefined],
    ["no trace", { tags: ["prod"] }],
    ["no tags field", { trace: {} }],
    ["null tags", { trace: { tags: null } }],
    ["a bare string", { trace: { tags: "prod" } }],
    ["an object", { trace: { tags: { name: "prod" } } }],
  ])("returns null for %s", (_label, result) => {
    expect(readTraceDetailTags(result)).toBeNull();
  });
});

describe("normalizeTag", () => {
  it("keeps a rich tag's blank name blank", () => {
    expect(normalizeTag({ name: "", color: "#8B5CF6" })).toEqual({
      name: "",
      color: "#8B5CF6",
    });
  });
});

// Trace-list rows can carry `tags` as the raw JSON string stored in
// ClickHouse (e.g. '["prod"]'), while drawers and span rows carry arrays.
// Callers that write tags back must know the stored list, or a tag PATCH
// (which replaces the whole list) would drop it.
describe("parseTagList", () => {
  it("returns arrays as they are", () => {
    const tags = ["prod", { name: "vip", color: "#EF4444" }];
    expect(parseTagList(tags)).toBe(tags);
  });

  it("parses a JSON-string list", () => {
    expect(parseTagList('["prod", "vip"]')).toEqual(["prod", "vip"]);
    expect(parseTagList("[]")).toEqual([]);
  });

  it("treats a null or empty value as no tags", () => {
    expect(parseTagList(null)).toEqual([]);
    expect(parseTagList("")).toEqual([]);
  });

  // Span-list rows are built without their stored tags. An absent field is
  // not a known empty list: merging into [] would replace the stored tags.
  it("returns null when the field is absent", () => {
    expect(parseTagList(undefined)).toBeNull();
  });

  it("returns null when the stored list cannot be read", () => {
    expect(parseTagList("prod")).toBeNull();
    expect(parseTagList('{"name":"prod"}')).toBeNull();
    expect(parseTagList(42)).toBeNull();
    expect(parseTagList({ name: "prod" })).toBeNull();
  });
});
