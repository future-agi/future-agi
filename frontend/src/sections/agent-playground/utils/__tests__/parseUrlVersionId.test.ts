import { describe, expect, it } from "vitest";
import { parseUrlVersionId } from "../parseUrlVersionId";

describe("parseUrlVersionId", () => {
  it("returns null for absent, empty, or literal undefined/null values", () => {
    expect(parseUrlVersionId(null)).toBeNull();
    expect(parseUrlVersionId(undefined)).toBeNull();
    expect(parseUrlVersionId("")).toBeNull();
    expect(parseUrlVersionId("   ")).toBeNull();
    expect(parseUrlVersionId("undefined")).toBeNull();
    expect(parseUrlVersionId("UNDEFINED")).toBeNull();
    expect(parseUrlVersionId(" undefined ")).toBeNull();
    expect(parseUrlVersionId("null")).toBeNull();
    expect(parseUrlVersionId("NULL")).toBeNull();
  });

  it("returns trimmed valid version identifiers", () => {
    expect(parseUrlVersionId("v-1")).toBe("v-1");
    expect(parseUrlVersionId("  v-2  ")).toBe("v-2");
    expect(
      parseUrlVersionId("550e8400-e29b-41d4-a716-446655440000"),
    ).toBe("550e8400-e29b-41d4-a716-446655440000");
  });
});
