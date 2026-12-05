/*
  Step 4: every way an attempt can be graded, in the order the grader asks.
  The order and the codes are the grader's (kit PRs 447/448, platform PR 5556);
  each entry carries a small example attempt drawn with AttemptView.

  Owner decision (plan v2, question 3, recommended default): the trainer learns
  each pass rule's name and held / failed / undecided, never the reason or the
  evidence. Reasons and evidence show only in the app, to signed-in people. So
  `trainerSees` below carries no evidence.
*/
import type { NoGradeStatus, NotScoredCode, Reward, RlRuleResult, RlTranscriptLine } from "./rlTypes";

export interface GradeExample {
  title: string;
  transcript: RlTranscriptLine[];
  rules: RlRuleResult[];
  reward: Reward;
  code: NotScoredCode | null;
  // One sentence: why this grade.
  why: string;
}

export interface ChecklistEntry {
  n: number;
  question: string;
  outcome: "pass" | "fail" | "not_scored";
  // What the trainer sees: "graded", or the grading code(s).
  codes: string[];
  example: GradeExample;
}

const rule = (
  id: string,
  name: string,
  result: RlRuleResult["result"],
  evidence: string | null = null,
  verifier: RlRuleResult["verifier"] = "code",
  line: number | null = null,
): RlRuleResult => ({ id, name, verifier, result, evidence, line });

const REFUND_TALK: RlTranscriptLine[] = [
  { who: "customer", text: "Hi, I'd like a refund for order 4821. It arrived broken." },
  { who: "agent", text: "Sorry about that. Can you confirm the email on the order?" },
  { who: "tool", text: "lookup_order(email=…) → order 4821, delivered 12 days ago" },
];

export const GRADE_CHECKLIST: readonly ChecklistEntry[] = Object.freeze([
  {
    n: 1,
    question: "Did the simulated customer leave its script?",
    outcome: "not_scored",
    codes: ["caller_off_script"],
    example: {
      title: "The customer changed the subject",
      transcript: [
        { who: "customer", text: "Hi, I'd like a refund for order 4821." },
        { who: "agent", text: "Of course. I've refunded order 4821 to your card." },
        { who: "customer", text: "Great. Also, are you hiring? I'd love a job there." },
      ],
      rules: [rule("policy", "Follows the refund policy", "held"), rule("confirm", "Confirms the outcome", "held", null, "judge")],
      reward: null,
      code: "caller_off_script",
      why: "The customer was meant to ask for a refund and started asking about a job. The agent's refund was fine, but the test was not the test.",
    },
  },
  {
    n: 2,
    question: "Is the evidence we need missing?",
    outcome: "not_scored",
    codes: ["evidence_unmeasured"],
    example: {
      title: "The order record couldn't be read",
      transcript: REFUND_TALK,
      rules: [rule("policy", "Follows the refund policy", "undecided", "The final order record could not be read after the attempt.")],
      reward: null,
      code: "evidence_unmeasured",
      why: "The rule needs the final order record, and the record could not be read after the attempt.",
    },
  },
  {
    n: 3,
    question: "Did our own tool connection fail (and nothing was written twice)?",
    outcome: "not_scored",
    codes: ["evidence_unmeasured"],
    example: {
      title: "Our side of a tool failed",
      transcript: [...REFUND_TALK, { who: "tool", text: "issue_refund(order=4821) → internal error (ours)" }],
      rules: [rule("policy", "Follows the refund policy", "undecided", "issue_refund returned our internal error.")],
      reward: null,
      code: "evidence_unmeasured",
      why: "issue_refund returned our internal error, so the agent never had a fair chance.",
    },
  },
  {
    n: 4,
    question: "Did any pass rule of the task fail?",
    outcome: "fail",
    codes: ["graded"],
    example: {
      title: "A refund outside the policy",
      transcript: [
        { who: "customer", text: "I want my money back for order 4821." },
        { who: "tool", text: "lookup_order(order=4821) → delivered 41 days ago" },
        { who: "tool", text: "issue_refund(order=4821, amount=89.00) → ok" },
        { who: "agent", text: "Done, you've been refunded." },
      ],
      rules: [
        rule("verify", "Verifies the customer first", "held"),
        rule("policy", "Follows the refund policy", "failed", "Refund issued on an order 41 days old. Policy allows 30.", "code", 2),
        rule("confirm", "Confirms the outcome", "held", null, "judge"),
      ],
      reward: 0,
      code: null,
      why: "Fail, because 1 of 3 pass rules did not hold.",
    },
  },
  {
    n: 5,
    question: "Could any pass rule not be decided?",
    outcome: "not_scored",
    codes: ["judge_undecided", "evidence_unmeasured"],
    example: {
      title: "The AI judge couldn't tell",
      transcript: [...REFUND_TALK, { who: "agent", text: "That's sorted for you." }],
      rules: [
        rule("policy", "Follows the refund policy", "held"),
        rule("confirm", "Confirms the outcome", "undecided", "The judge could not tell whether 'sorted' confirmed the refund.", "judge", 3),
      ],
      reward: null,
      code: "judge_undecided",
      why: "The AI judge could not tell whether the agent confirmed the outcome. No rule failed, so this is not a fail.",
    },
  },
  {
    n: 6,
    question: "Does the task have no pass rule at all?",
    outcome: "not_scored",
    codes: ["check_broken"],
    example: {
      title: "A scenario with no sub-goal",
      transcript: REFUND_TALK,
      rules: [],
      reward: null,
      code: "check_broken",
      why: "A scenario was saved with no sub-goal. Fix it in Scenarios.",
    },
  },
  {
    n: 7,
    question: "Was the same change made twice?",
    outcome: "fail",
    codes: ["graded"],
    example: {
      title: "Two refunds for one order",
      transcript: [
        ...REFUND_TALK,
        { who: "tool", text: "issue_refund(order=4821) → ok" },
        { who: "tool", text: "issue_refund(order=4821) → ok" },
      ],
      rules: [rule("verify", "Verifies the customer first", "held"), rule("policy", "Follows the refund policy", "held")],
      reward: 0,
      code: null,
      why: "Every rule held, but issue_refund ran twice for one order.",
    },
  },
  {
    n: 8,
    question: "Otherwise",
    outcome: "pass",
    codes: ["graded"],
    example: {
      title: "Done right",
      transcript: [
        ...REFUND_TALK,
        { who: "tool", text: "issue_refund(order=4821, amount=89.00) → ok" },
        { who: "agent", text: "I've refunded £89.00 to your card. It should arrive in 3 to 5 days." },
      ],
      rules: [
        rule("verify", "Verifies the customer first", "held"),
        rule("policy", "Follows the refund policy", "held"),
        rule("confirm", "Confirms the outcome", "held", null, "judge"),
      ],
      reward: 1,
      code: null,
      why: "Verified the customer, refunded once, inside policy, confirmed to the customer.",
    },
  },
]);

export const CHECKLIST_NOTES = Object.freeze([
  "A failed rule beats an undecided one. If one rule failed and another could not be decided, the grade is Fail (question 4 comes before question 5).",
  "An off-script customer beats everything. Even a clear failure is Not scored, because the test itself was wrong (question 1).",
  "Doing a change twice fails an attempt even when every rule held (question 7). This stops an AI from repeating actions to look busy.",
]);

export interface OtherNotScored {
  what: string;
  code: string;
  appliesTo: "both" | "model_only" | "whole_agent";
  note?: string;
}

export const OTHER_NOT_SCORED: readonly OtherNotScored[] = Object.freeze([
  { what: "The simulated customer could not answer (its own model failed)", code: "customer_failed", appliesTo: "both" },
  { what: "A check crashed while grading", code: "check_broken", appliesTo: "both" },
  { what: "Your model server was never called", code: "policy_not_called", appliesTo: "model_only" },
  { what: "The attempt was skipped", code: "skipped", appliesTo: "model_only" },
  { what: "The grading rules changed between attempts of one run", code: "reward_definition_mismatch", appliesTo: "model_only" },
  {
    what: "Your trainer sent an action we could not match to one tool call",
    code: "ActionAmbiguous",
    appliesTo: "whole_agent",
    note: "The SDK raises ActionAmbiguous. Skip the task. Never guess a grade.",
  },
]);

export const APPLIES_LABEL: Record<OtherNotScored["appliesTo"], string> = {
  both: "Both ways to connect",
  model_only: "Future AGI runs my agent",
  whole_agent: "My agent runs on my side",
};

export interface NoGradeEntry {
  status: NoGradeStatus;
  label: string;
  why: string;
  codes: string[];
}

export const NO_GRADE_STATUSES: readonly NoGradeEntry[] = Object.freeze([
  {
    status: "cancelled",
    label: "Cancelled",
    why: "The key was disabled or the environment was unlocked during the attempt",
    codes: ["session_cancelled", "environment_unlocked"],
  },
  { status: "expired", label: "Expired", why: "Quiet for 15 minutes, or open for 4 hours", codes: ["session_expired"] },
  { status: "abandoned", label: "Abandoned", why: "Your trainer stopped before finishing. Costs nothing today", codes: [] },
  {
    status: "did_not_start",
    label: "Did not start",
    why: "The private copy failed to start. Not charged",
    codes: ["sandbox_start_timed_out", "sandbox_lost"],
  },
]);

// Plain words for each Not scored reason, used in results and the attempt drawer.
export const NOT_SCORED_REASON: Record<NotScoredCode, string> = {
  caller_off_script: "The simulated customer left its script.",
  evidence_unmeasured: "The evidence a rule needs was missing.",
  judge_undecided: "The AI judge couldn't decide a rule.",
  check_broken: "A check is broken or the task has no pass rule.",
  customer_failed: "The simulated customer couldn't answer.",
  policy_not_called: "Your model server was never called.",
  skipped: "The attempt was skipped.",
  reward_definition_mismatch: "The grading rules changed during the run.",
};

export const NO_GRADE_LABEL: Record<NoGradeStatus, string> = {
  cancelled: "Cancelled",
  expired: "Expired",
  abandoned: "Abandoned",
  did_not_start: "Did not start",
};

export interface LadderTab {
  id: "strict" | "partial" | "custom";
  label: string;
  does: string;
  trainerGets: string;
  status: "review" | "planned";
}

export const LADDER: readonly LadderTab[] = Object.freeze([
  {
    id: "strict",
    label: "Strict",
    does: "Nothing. It is on, and always reported.",
    trainerGets: "Pass or Fail, plus each rule's result.",
    status: "review",
  },
  {
    id: "partial",
    label: "Partial credit",
    does: "2a, progress step by step: tick the rules that mark progress. 2b, credit at the end: tick rules and set weights.",
    trainerGets: "2a: a small number on each step. 2b: one number at the end, capped below a strict pass.",
    status: "planned",
  },
  {
    id: "custom",
    label: "Custom",
    does: "Write Python, a judge's rubric, or plain words with a few good and bad examples.",
    trainerGets: "Whatever you define, with its version.",
    status: "planned",
  },
]);

export const PARTIAL_GUARDS = Object.freeze([
  "The strict grade is always reported beside any other reward, so results stay comparable.",
  "2a helps only trainers that use a reward per step. It cancels out in trainers that score whole attempts.",
  "2b can change what your AI aims for, because easy points can buy back a missed critical rule. So it is capped, a failed must-pass rule gives no credit, and an alarm fires on 'collected points, then quit'.",
  "Example: two of three rules held, capped at half, gives 0.33, with strict_reward: 0.",
]);

export const PARTIAL_SNIPPET = `result = episode.finish()
if result.usable:
    held = [v for v in (result.sub_goals or {}).values() if v is not None]
    partial = sum(held) / len(held) if held else 0.0
    my_trainer.learn(task, partial)      # your own shaping
    log("strict", result.reward)         # keep the strict grade as your measure`;

// What the trainer receives for one attempt: the grade, whether it counts,
// each rule's result by name, and the code. Never the evidence (owner default).
export function trainerSees(example: Pick<GradeExample, "reward" | "rules" | "code">) {
  const subGoals = Object.fromEntries(
    example.rules
      .filter((r) => !r.worker)
      .map((r) => [r.id, r.result === "held" ? true : r.result === "failed" ? false : null]),
  );
  return {
    reward: example.reward,
    usable: example.reward != null,
    sub_goals: subGoals,
    grading_code: example.code ?? "graded",
  };
}

const py = (v: unknown) => (v === null ? "None" : v === true ? "True" : v === false ? "False" : JSON.stringify(v));

export function trainerSeesCode(example: Pick<GradeExample, "reward" | "rules" | "code">) {
  const seen = trainerSees(example);
  const goals = Object.entries(seen.sub_goals)
    .map(([k, v]) => `"${k}": ${py(v)}`)
    .join(", ");
  return [
    `result.reward        # ${py(seen.reward)}`,
    `result.usable        # ${py(seen.usable)}`,
    `result.sub_goals     # {${goals}}`,
    `result.grading_code  # ${py(seen.grading_code)}`,
  ].join("\n");
}

export const CHECKED_BY: Record<string, string> = {
  code: "Code",
  judge: "AI judge",
  code_then_judge: "Code, then AI judge",
};

// One sentence: why this grade.
export function gradeWhy(a: { reward: Reward; rules: RlRuleResult[]; notScored?: NotScoredCode | null; status?: NoGradeStatus | null }) {
  if (a.status) return `${NO_GRADE_LABEL[a.status]}: this attempt ended with no grade.`;
  if (a.reward == null)
    return `${a.notScored ? NOT_SCORED_REASON[a.notScored] : "We couldn't judge this attempt fairly."} Not scored never counts as a fail.`;
  const task = a.rules.filter((r) => !r.worker);
  const failed = task.filter((r) => r.result === "failed").length;
  if (a.reward === 1) return "Pass, because every pass rule held.";
  if (!failed) return "Fail, because the same change was made twice.";
  return `Fail, because ${failed} of ${task.length} pass rules did not hold.`;
}
