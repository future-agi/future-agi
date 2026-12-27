import { describe, expect, it } from "vitest";
import { isEdited } from "../annotation-history";

describe("isEdited", () => {
  it("returns false when timestamps match and value_history is empty", () => {
    const ts = "2026-12-23T10:00:00.000Z";
    expect(
      isEdited({ created_at: ts, updated_at: ts, value_history: [] }),
    ).toBe(false);
  });

  it("returns true when value_history is non-empty even within 2 seconds", () => {
    expect(
      isEdited({
        created_at: "2026-12-23T10:00:00.000Z",
        updated_at: "2026-12-23T10:00:00.500Z",
        value_history: [{ value: { rating: 3 }, at: "2026-12-23T10:00:00.000Z" }],
      }),
    ).toBe(true);
  });

  it("returns true when updated_at is more than 2 seconds after created_at", () => {
    expect(
      isEdited({
        created_at: "2026-12-23T10:00:00.000Z",
        updated_at: "2026-12-23T10:00:05.000Z",
        value_history: [],
      }),
    ).toBe(true);
  });

  it("returns false for null or missing timestamps with no value_history", () => {
    expect(isEdited(null)).toBe(false);
    expect(isEdited({ value_history: [] })).toBe(false);
  });
});
