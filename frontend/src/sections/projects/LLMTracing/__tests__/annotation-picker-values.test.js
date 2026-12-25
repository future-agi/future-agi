import { describe, it, expect } from "vitest";
import {
  getPickerOptionLabel,
  getPickerOptionValue,
  getPickerValueIdentity,
  normalizePickerValues,
} from "../filterValuePickerUtils";

describe("exact stored picker values", () => {
  it.each(["True ", " True", " True ", "gold ", "   "])(
    "preserves stored %j when preserveWhitespace is enabled without changing its label",
    (value) => {
      const option = { value, label: value.trim() || value, type: "string" };
      expect(getPickerOptionValue(value, { preserveWhitespace: true })).toBe(
        value,
      );
      expect(getPickerOptionValue(option, { preserveWhitespace: true })).toBe(
        value,
      );
      expect(getPickerOptionLabel(option)).toBe(option.label);
      expect(getPickerOptionValue(option)).toBe(value.trim());
    },
  );

  it("keeps whitespace-distinct stored choices and scalar types separate", () => {
    const values = [
      "True",
      "True ",
      " True",
      " ",
      "True ",
      "gold",
      "gold ",
      "false",
      false,
      0,
      "0",
      null,
      Number.NaN,
    ];
    expect(normalizePickerValues(values, { preserveWhitespace: true })).toEqual(
      [
        "True",
        "True ",
        " True",
        " ",
        "gold",
        "gold ",
        "false",
        false,
        0,
        "0",
      ],
    );
    expect(normalizePickerValues(values)).toEqual([
      "True",
      "gold",
      "false",
      false,
      0,
      "0",
    ]);
    expect(getPickerValueIdentity("gold", "string")).not.toBe(
      getPickerValueIdentity("gold ", "string"),
    );
    expect(normalizePickerValues(["  typed value  "])).toEqual(["typed value"]);
  });
});
