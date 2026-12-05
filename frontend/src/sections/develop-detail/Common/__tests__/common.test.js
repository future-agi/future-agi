import { describe, expect, it } from "vitest";
import { generateNMarks } from "../common";

const values = (marks) => marks.map((mark) => mark.value);

describe("generateNMarks", () => {
  it.each([4, 10, 20])(
    "returns n + 1 marks from min to max for n = %i",
    (n) => {
      const marks = values(generateNMarks(0, 10, n));
      expect(marks).toHaveLength(n + 1);
      expect(marks[0]).toBe(0);
      expect(marks[marks.length - 1]).toBe(10);
      marks.forEach((value) => {
        expect(value).toBeGreaterThanOrEqual(0);
        expect(value).toBeLessThanOrEqual(10);
      });
    },
  );

  it("spaces marks evenly for n = 4", () => {
    expect(values(generateNMarks(0, 1, 4))).toEqual([0, 0.25, 0.5, 0.75, 1]);
  });

  it("follows a 0.5 step on a 0-10 slider with n = 20", () => {
    const expected = Array.from({ length: 21 }, (_, i) => i * 0.5);
    expect(values(generateNMarks(0, 10, 20))).toEqual(expected);
  });

  it("places one mark on every stop of a 1-10, step 1 slider with n = 9", () => {
    expect(values(generateNMarks(1, 10, 9))).toEqual([
      1, 2, 3, 4, 5, 6, 7, 8, 9, 10,
    ]);
  });

  it("keeps the 11 evenly spaced marks when n is not passed", () => {
    expect(values(generateNMarks(0, 1))).toEqual([
      0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1,
    ]);
    expect(values(generateNMarks(0, 2))).toEqual([
      0, 0.2, 0.4, 0.6, 0.8, 1, 1.2, 1.4, 1.6, 1.8, 2,
    ]);

    const maxTokens = values(generateNMarks(1, 20000));
    expect(maxTokens).toHaveLength(11);
    expect(maxTokens[0]).toBe(1);
    expect(maxTokens[10]).toBe(20000);
  });

  it("returns marks with an empty label", () => {
    generateNMarks(1, 10, 9).forEach((mark) => {
      expect(mark.label).toBe("");
    });
  });
});
