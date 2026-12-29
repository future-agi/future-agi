import { describe, expect, it } from "vitest";
import {
  applyCompositeWeightChange,
  commitCompositeWeightBlur,
  displayCompositeWeightValue,
} from "../compositeWeightInput";

describe("compositeWeightInput", () => {
  it("keeps an empty draft during editing without snapping the stored weight to 0", () => {
    const initialWeights = { c1: 2 };
    const afterClear = applyCompositeWeightChange({}, initialWeights, "c1", "");

    expect(afterClear.changed).toBe(false);
    expect(afterClear.weights.c1).toBe(2);
    expect(
      displayCompositeWeightValue(afterClear.drafts, afterClear.weights, "c1"),
    ).toBe("");

    const afterType = applyCompositeWeightChange(
      afterClear.drafts,
      afterClear.weights,
      "c1",
      "3.5",
    );
    expect(afterType.changed).toBe(true);
    expect(afterType.weights.c1).toBe(3.5);
    expect(
      displayCompositeWeightValue(afterType.drafts, afterType.weights, "c1"),
    ).toBe("3.5");
  });

  it("allows entering 0 explicitly and restores previous weight on empty blur", () => {
    const explicitZero = applyCompositeWeightChange({}, { c1: 1.5 }, "c1", "0");
    expect(explicitZero.changed).toBe(true);
    expect(explicitZero.weights.c1).toBe(0);

    const cleared = applyCompositeWeightChange({}, { c1: 2.5 }, "c1", "");
    const blurred = commitCompositeWeightBlur(
      cleared.drafts,
      cleared.weights,
      "c1",
      1,
    );
    expect(blurred.drafts).toEqual({});
    expect(blurred.weights.c1).toBe(2.5);
    expect(
      displayCompositeWeightValue(blurred.drafts, blurred.weights, "c1", 1),
    ).toBe(2.5);
  });

  it("ignores negative values while keeping the draft editable", () => {
    const negative = applyCompositeWeightChange({}, { c1: 1 }, "c1", "-2");
    expect(negative.changed).toBe(false);
    expect(negative.weights.c1).toBe(1);
  });
});
