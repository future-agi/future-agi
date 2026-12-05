import { describe, expect, it } from "vitest";

import { defaultReward, rewardProblems, scoreAttempt, strictOf, trainerPayload, type RewardConfig } from "../rlReward";
import type { RlRuleResult } from "../rlTypes";

const rule = (id: string, result: RlRuleResult["result"], worker: string | null = null): RlRuleResult => ({
  id,
  name: id,
  verifier: "code",
  result,
  evidence: null,
  worker,
});

const cfg = (over: Partial<RewardConfig>): RewardConfig => ({ ...defaultReward(), ...over });

const twoOfThree = [rule("verify", "held"), rule("policy", "failed"), rule("confirm", "held")];

describe("strict grade", () => {
  it("fails on a failed rule, is Not scored on an undecided one, passes when all held", () => {
    expect(strictOf(twoOfThree)).toBe(0);
    expect(strictOf([rule("a", "held"), rule("b", "undecided")])).toBeNull();
    expect(strictOf([rule("a", "held"), rule("b", "held")])).toBe(1);
  });

  it("ignores helper rules", () => {
    expect(strictOf([rule("a", "held"), rule("note", "failed", "courier")])).toBe(1);
  });
});

describe("reward modes", () => {
  it("strict mode sends the strict grade", () => {
    expect(scoreAttempt(twoOfThree, cfg({ mode: "strict" })).reward).toBe(0);
  });

  it("by pass rule at the end: weighted share times the cap, below a pass", () => {
    // Two of three equal rules held, capped at half: 0.33, the journey's worked example.
    expect(scoreAttempt(twoOfThree, cfg({ mode: "parts", timing: "end", cap: 0.5 })).reward).toBe(0.33);
    const weighted = scoreAttempt(twoOfThree, cfg({ mode: "parts", timing: "end", cap: 0.9, weights: { policy: 2 } }));
    expect(weighted.reward).toBe(0.45);
  });

  it("a failed must-pass rule earns nothing", () => {
    const s = scoreAttempt(twoOfThree, cfg({ mode: "parts", timing: "end", cap: 0.9, mustPass: { policy: true } }));
    expect(s.reward).toBe(0);
    expect(s.why).toContain("must pass");
  });

  it("a strict pass is always 1, whatever the cap", () => {
    expect(scoreAttempt([rule("a", "held")], cfg({ mode: "parts", timing: "end", cap: 0.3 })).reward).toBe(1);
  });

  it("per step: small rewards as rules hold, and the total equals the strict grade", () => {
    const s = scoreAttempt(twoOfThree, cfg({ mode: "parts", timing: "step" }));
    expect(s.reward).toBe(0);
    const total = (s.steps ?? []).reduce((acc, x) => acc + x.delta, 0);
    expect(Math.round(total * 100) / 100).toBe(0);
    expect(s.steps?.length).toBe(3);
  });

  it("uses the attempt's own grade: Not scored with every rule held stays Not scored", () => {
    const allHeld = [rule("a", "held"), rule("b", "held")];
    (["strict", "parts", "custom"] as const).forEach((mode) => {
      expect(scoreAttempt(allHeld, cfg({ mode }), null).reward).toBeNull();
    });
    expect(scoreAttempt(allHeld, cfg({ mode: "strict" }), null).strict).toBeNull();
  });

  it("Not scored stays Not scored in every mode", () => {
    const undecided = [rule("a", "held"), rule("b", "undecided")];
    (["strict", "parts", "custom"] as const).forEach((mode) => {
      expect(scoreAttempt(undecided, cfg({ mode })).reward).toBeNull();
    });
  });
});

describe("what the trainer receives", () => {
  it("always carries the strict grade, each part by name, and the version", () => {
    const p = trainerPayload(scoreAttempt(twoOfThree, cfg({ mode: "parts", cap: 0.5 })), "v2");
    expect(p).toMatchObject({ reward: 0.33, strict_reward: 0, usable: true, reward_version: "v2" });
    expect(p.parts).toEqual({ verify: "held", policy: "failed", confirm: "held" });
  });
});

describe("unsafe rewards", () => {
  it("refuses a cap at or above a pass, all-zero weights, and plain words without examples", () => {
    expect(rewardProblems(cfg({ mode: "parts", cap: 1 }), ["a"])[0]).toContain("cap");
    expect(rewardProblems(cfg({ mode: "parts", weights: { a: 0 } }), ["a"])[0]).toContain("weight");
    expect(rewardProblems(cfg({ mode: "custom", customKind: "words", customText: "x" }), ["a"])[0]).toContain("example");
    expect(rewardProblems(cfg({ mode: "parts" }), ["a"])).toEqual([]);
  });
});
