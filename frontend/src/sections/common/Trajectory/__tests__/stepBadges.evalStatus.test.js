// Trajectory step badges read an eval through the same status reader as
// the Evals tab and the Trace Tree: what the tab shows as Error is a score
// error badge here, never Skipped and never a pass.
import { describe, expect, it } from "vitest";
import { badgeLabel, verdictKind } from "../stepBadges";

describe("step badge kind follows the one eval status reader", () => {
  it.each([
    ["error", { eval_name: "Tone", status: "errored", result: null }],
    ["error", { eval_name: "Tone", result: "ERROR", score: 80 }],
    ["error", { eval_name: "Tone", status: "errored", result: true }],
    ["error", { eval_name: "Tone", error: true, score: 100 }],
    ["pass", { eval_name: "Tone", result: true, score: 100 }],
    ["fail", { eval_name: "Tone", result: false, score: 0 }],
    ["na", { eval_name: "Tone", status: "na" }],
    ["not_reached", { eval_name: "Tone", status: "not_reached" }],
    ["skipped", { eval_name: "Tone", status: "skipped" }],
  ])("reads %s from %j", (kind, ev) => {
    expect(verdictKind(ev)).toBe(kind);
  });

  it("labels an errored eval as a score error", () => {
    expect(badgeLabel({ eval_name: "Tone", status: "errored" })).toBe(
      "Score error · Tone",
    );
  });
});
