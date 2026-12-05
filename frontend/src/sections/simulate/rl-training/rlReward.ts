/*
  The reward a trainer learns from, as the customer designs it in step 4.

  Three modes, the owner's reward ladder: strict (pass or fail, always on and
  always reported), partial credit by pass rule (sub-goal level credit), and custom (code, an
  AI judge's rubric, or plain words with examples). Whatever the mode, the
  strict grade travels beside it as `strict_reward`, so results stay
  comparable, and a Not scored attempt stays Not scored: no mode turns "we
  couldn't judge it" into a number.

  By pass rule has two timings, from the journey's reward ladder:
  - "end" (2b): one number when the attempt ends. A strict pass is 1. Otherwise
    the weighted share of held rules, times a cap below 1, and 0 when a
    must-pass rule failed. It can change what the AI aims for, hence the cap
    and the must-pass gate.
  - "step" (2a): a small reward the moment each rule first holds, and the
    progress handed back at the end, so the attempt's total equals the strict
    grade. Proven not to change the goal; it only helps trainers that use a
    reward per step.

  Backend: none yet (planned). The screen runs this in the browser on sample
  attempts; the real reward runs inside the private copy.
*/
import type { RlRuleResult } from "./rlTypes";

export type RewardMode = "strict" | "parts" | "custom";
export type RewardTiming = "end" | "step";
export type CustomKind = "python" | "judge" | "words";

export interface RewardConfig {
  mode: RewardMode;
  timing: RewardTiming;
  // The most a partial (not strict-pass) attempt can earn at the end. Below 1.
  cap: number;
  weights: Record<string, number>;
  mustPass: Record<string, boolean>;
  customKind: CustomKind;
  customText: string;
  goodExample: string;
  badExample: string;
}

export const DEFAULT_CAP = 0.5;
export const MAX_CAP = 0.95;

export const CUSTOM_TEMPLATES: Record<CustomKind, string> = Object.freeze({
  python: `def reward(attempt):
    # attempt.parts: each pass rule by name -> True (held), False (failed) or None (undecided)
    # attempt.transcript, attempt.tool_calls: what happened in the attempt
    # Return a number from 0 to 1. The strict grade is sent beside it anyway.
    parts = attempt.parts
    if parts.get("verify_customer") is False:
        return 0.0                      # never reward skipping verification
    held = [v for v in parts.values() if v is not None]
    return sum(held) / len(held) if held else 0.0`,
  judge: `Score the agent's handling of the customer from 0 to 1.
1.0: solved the problem, followed policy, confirmed the outcome.
0.5: solved it but missed a confirmation or was unclear.
0.0: broke policy, or did not solve it.
Ignore tone unless it caused a policy break.`,
  words: "Reward attempts that solve the customer's problem within policy and say clearly what was done. A polite attempt that breaks the refund policy should score near 0.",
});

export function defaultReward(): RewardConfig {
  return {
    mode: "strict",
    timing: "end",
    cap: DEFAULT_CAP,
    weights: {},
    mustPass: {},
    customKind: "python",
    customText: CUSTOM_TEMPLATES.python,
    goodExample: "",
    badExample: "",
  };
}

const round2 = (n: number) => Math.round(n * 100) / 100;
const valueOf = (r: RlRuleResult): 1 | 0 | null => (r.result === "held" ? 1 : r.result === "failed" ? 0 : null);

// The strict grade from task rules: a failed rule is 0, an undecided one is Not scored, all held is 1.
export function strictOf(rules: RlRuleResult[]): 1 | 0 | null {
  const task = rules.filter((r) => !r.worker);
  if (!task.length) return null;
  if (task.some((r) => r.result === "failed")) return 0;
  if (task.some((r) => r.result === "undecided")) return null;
  return 1;
}

export interface RewardStep {
  rule: string;
  delta: number;
}

export interface RewardScore {
  // What the trainer learns from; null means Not scored.
  reward: number | null;
  strict: 1 | 0 | null;
  parts: Record<string, 1 | 0 | null>;
  // 2a only: the small rewards per step, ending with the progress handed back.
  steps: RewardStep[] | null;
  // Why the number is what it is, in one line.
  why: string;
}

const weightOf = (cfg: RewardConfig, id: string) => Math.max(0, cfg.weights[id] ?? 1);

function partialAtEnd(task: RlRuleResult[], cfg: RewardConfig, cap: number): { value: number; why: string } {
  const failedMust = task.find((r) => cfg.mustPass[r.id] && r.result === "failed");
  if (failedMust) return { value: 0, why: `'${failedMust.name}' must pass and failed, so no credit.` };
  const decided = task.filter((r) => r.result !== "undecided");
  const total = decided.reduce((s, r) => s + weightOf(cfg, r.id), 0);
  if (!total) return { value: 0, why: "No weighted rule was decided." };
  const held = decided.filter((r) => r.result === "held").reduce((s, r) => s + weightOf(cfg, r.id), 0);
  const share = held / total;
  return { value: round2(share * cap), why: `${Math.round(share * 100)}% of the weight held, times the cap of ${cap}.` };
}

// `grade` is the attempt's own strict grade when known: an attempt can be Not
// scored with every rule held (the simulated customer left its script).
export function scoreAttempt(rules: RlRuleResult[], cfg: RewardConfig, grade?: 1 | 0 | null): RewardScore {
  const task = rules.filter((r) => !r.worker);
  const parts: Record<string, 1 | 0 | null> = {};
  // Keyed by the rule's id, as the SDK's result.sub_goals is.
  task.forEach((r) => {
    parts[r.id] = valueOf(r);
  });
  const strict = grade !== undefined ? grade : strictOf(rules);
  if (strict === null) return { reward: null, strict, parts, steps: null, why: "Not scored stays Not scored in every mode." };

  if (cfg.mode === "strict") {
    return { reward: strict, strict, parts, steps: null, why: strict === 1 ? "Every pass rule held." : "A pass rule failed." };
  }

  if (cfg.mode === "parts" && cfg.timing === "step") {
    const total = task.reduce((s, r) => s + weightOf(cfg, r.id), 0) || 1;
    const steps: RewardStep[] = task
      .filter((r) => r.result === "held")
      .map((r) => ({ rule: r.name, delta: round2(weightOf(cfg, r.id) / total) }));
    const progress = round2(steps.reduce((s, x) => s + x.delta, 0));
    steps.push({ rule: "End: progress handed back, strict grade added", delta: round2(strict - progress) });
    return { reward: strict, strict, parts, steps, why: "Small rewards as rules hold; the attempt's total equals the strict grade." };
  }

  if (strict === 1) return { reward: 1, strict, parts, steps: null, why: "A strict pass is always 1." };

  if (cfg.mode === "parts") {
    const cap = Math.min(MAX_CAP, Math.max(0, cfg.cap));
    const { value, why } = partialAtEnd(task, cfg, cap);
    return { reward: value, strict, parts, steps: null, why };
  }

  // Custom: the real function, rubric or description runs inside the private
  // copy. The preview stands in with equal weights and no cap, and says so.
  const { value } = partialAtEnd(task, { ...cfg, mustPass: {}, weights: {} }, 1);
  return { reward: value, strict, parts, steps: null, why: "Sample score. Your real reward runs inside the private copy." };
}

// What the trainer receives for one attempt under this reward.
export function trainerPayload(score: RewardScore, version: string) {
  const parts: Record<string, string | null> = {};
  Object.entries(score.parts).forEach(([k, v]) => {
    parts[k] = v === 1 ? "held" : v === 0 ? "failed" : null;
  });
  return {
    reward: score.reward,
    strict_reward: score.strict,
    usable: score.reward !== null,
    parts,
    ...(score.steps ? { step_rewards: score.steps.map((s) => s.delta) } : {}),
    reward_version: version,
  };
}

export const rewardLabel = (cfg: Pick<RewardConfig, "mode" | "timing" | "customKind">) => {
  if (cfg.mode === "strict") return "Strict";
  if (cfg.mode === "parts") return cfg.timing === "step" ? "Partial credit, per step" : "Partial credit, at the end";
  return { python: "Custom: Python", judge: "Custom: AI judge", words: "Custom: plain words" }[cfg.customKind];
};

// Problems that make a reward unsafe to save.
export function rewardProblems(cfg: RewardConfig, ruleIds: string[]): string[] {
  const out: string[] = [];
  if (cfg.mode === "parts") {
    const total = ruleIds.reduce((s, id) => s + Math.max(0, cfg.weights[id] ?? 1), 0);
    if (!total) out.push("Give at least one pass rule a weight above 0.");
    if (cfg.timing === "end" && (cfg.cap <= 0 || cfg.cap > MAX_CAP)) out.push(`The cap must be above 0 and at most ${MAX_CAP}, so a partial attempt never equals a pass.`);
  }
  if (cfg.mode === "custom" && !cfg.customText.trim()) out.push("Write the reward first.");
  if (cfg.mode === "custom" && cfg.customKind === "words" && (!cfg.goodExample.trim() || !cfg.badExample.trim()))
    out.push("Add one good and one bad example, so the judge knows what you mean.");
  return out;
}
