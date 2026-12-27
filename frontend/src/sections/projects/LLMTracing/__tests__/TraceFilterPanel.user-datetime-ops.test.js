import { describe, expect, it } from "vitest";
import {
  USER_DATETIME_OPERATORS,
  USER_FILTER_FIELDS,
  getOperatorsForFilter,
} from "../TraceFilterPanel";

describe("Users First Active / Last Active filter operators", () => {
  it.each(["activated_at", "last_active"])(
    "omits exact-microsecond on/not on operators for %s while keeping range and null operators",
    (fieldId) => {
      const field = USER_FILTER_FIELDS.find((f) => f.value === fieldId);
      expect(field).toBeDefined();
      expect(field.operators).toEqual(USER_DATETIME_OPERATORS);

      const ops = getOperatorsForFilter(
        { field: fieldId, fieldType: "date", fieldCategory: "system" },
        field,
      );
      const values = ops.map((op) => op.value);
      expect(values).not.toContain("equals");
      expect(values).not.toContain("not_equals");
      expect(values).toEqual(
        expect.arrayContaining([
          "less_than",
          "greater_than",
          "greater_than_or_equal",
          "less_than_or_equal",
          "between",
          "not_between",
          "is_null",
          "is_not_null",
        ]),
      );
    },
  );
});
