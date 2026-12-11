import { describe, expect, it } from "vitest";
import {
  callError,
  keyArgument,
  namesSummary,
  resultSummary,
} from "../toolCallSummary";

describe("toolCallSummary", () => {
  it("names the result in a few words", () => {
    expect(resultSummary({ result: [] })).toEqual({
      label: "No results",
      tone: "muted",
    });
    expect(
      resultSummary({ result: [{ id: "p-1", name: "Jaya Surya" }] }).label,
    ).toBe("Jaya Surya");
    expect(resultSummary({ result: [{ id: 1 }, { id: 2 }] }).label).toBe(
      "2 items",
    );
    expect(
      resultSummary({ result: { identifier: "TH-119", url: "x" } }).label,
    ).toBe("TH-119");
    expect(resultSummary({ result: {} }).label).toBe("Empty");
    expect(resultSummary({}).label).toBe("No result");
    expect(resultSummary({ output: '{"status":"shipped"}' }).label).toBe(
      "shipped",
    );
  });

  it("treats an error field or an error in the result as a failure", () => {
    expect(resultSummary({ error: "boom" })).toEqual({
      label: "Failed",
      tone: "error",
    });
    expect(callError({ result: { error: "not found" } })).toBe("not found");
    expect(callError({ result: { ok: true } })).toBeNull();
  });

  it("picks the first short string argument", () => {
    expect(keyArgument({ team_id: "team-th", priority: 2 })).toBe('"team-th"');
    expect(keyArgument({ description: "a\nb", title: "Backlog" })).toBe(
      '"Backlog"',
    );
    expect(keyArgument({})).toBe("");
    expect(keyArgument("x".repeat(80))).toHaveLength(48);
  });

  it("counts repeated tools in first-seen order", () => {
    expect(
      namesSummary([{ name: "a" }, { function: { name: "b" } }, { name: "a" }]),
    ).toBe("a ×2 · b");
  });
});
