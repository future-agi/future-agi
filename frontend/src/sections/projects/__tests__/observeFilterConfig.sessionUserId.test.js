import { describe, expect, it } from "vitest";
import { SESSION_FILTER_FIELDS } from "../observeFilterConfig";

describe("Sessions User ID filter field", () => {
  const field = SESSION_FILTER_FIELDS.find((f) => f.id === "user_id");

  it("offers only the operators the sessions list accepts", () => {
    expect(field.operators).toEqual(["in", "not_in", "is_null", "is_not_null"]);
  });

  it("does not offer substring operators", () => {
    for (const op of ["contains", "not_contains", "starts_with", "ends_with"]) {
      expect(field.operators).not.toContain(op);
    }
  });
});
