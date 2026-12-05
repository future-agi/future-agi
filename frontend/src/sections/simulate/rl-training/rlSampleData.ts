/*
  Sample RL data, for what dev can't answer yet (RL attempts, training runs,
  trainer keys, a stock-model try, the endpoint exam, a credit estimate).
  Only rlApi.ts reads this module.

  It is deterministic per environment, and built from the environment's own
  scenarios and pass rules wherever it has them: the samples fall back to a
  retail example only when the environment has none.
*/
import { proposeSplit } from "./rlSplit";
import type {
  NoGradeStatus,
  NotScoredCode,
  Reward,
  RlAttempt,
  RlPassRule,
  RlRuleResult,
  RlRun,
  RlScenario,
  RlSet,
  RlTranscriptLine,
} from "./rlTypes";

export interface SampleEnv {
  id: string;
  name?: string | null;
  scenarios: RlScenario[];
  rules: RlPassRule[];
}

const FALLBACK_TASKS = [
  "Refund a damaged order",
  "Change a delivery address",
  "Cancel a subscription mid-cycle",
  "Exchange an item for a new size",
  "Apply a promo code after purchase",
  "Report a missing package",
];

const FALLBACK_RULES: RlPassRule[] = [
  { id: "verify", name: "Verifies the customer before any change", verifier: "code", subject: "task" },
  { id: "policy", name: "Follows the refund and return policy", verifier: "code", subject: "task" },
  { id: "confirm", name: "Confirms the outcome to the customer", verifier: "judge", subject: "task" },
];

const NOT_SCORED: NotScoredCode[] = [
  "caller_off_script",
  "evidence_unmeasured",
  "judge_undecided",
  "check_broken",
  "customer_failed",
  "policy_not_called",
  "skipped",
  "reward_definition_mismatch",
];
const NO_GRADE: NoGradeStatus[] = ["cancelled", "expired", "abandoned", "did_not_start"];

// A small seeded random number generator, so a sample never changes between renders.
export function seeded(seed: string) {
  let h = 1779033703 ^ seed.length;
  for (let i = 0; i < seed.length; i += 1) {
    h = Math.imul(h ^ seed.charCodeAt(i), 3432918353);
    h = (h << 13) | (h >>> 19);
  }
  let a = h >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const round2 = (n: number) => Math.round(n * 100) / 100;
const clamp01 = (n: number) => Math.min(1, Math.max(0, n));

function tasksOf(env: SampleEnv) {
  return env.scenarios.length
    ? env.scenarios.map((s) => ({ key: s.key, name: s.name }))
    : FALLBACK_TASKS.map((name, i) => ({ key: `sample-${i + 1}`, name }));
}
const rulesOf = (env: SampleEnv) => (env.rules.length ? env.rules : FALLBACK_RULES);

export const creditsPerAttempt = (envId: string) => round2(0.6 + seeded(envId || "sample")() * 0.5);

// Share passing climbing from `from` to `to` over `rounds`, with noise.
function curve(rand: () => number, rounds: number, from: number, to: number) {
  return Array.from({ length: rounds }, (_, i) => {
    const t = rounds === 1 ? 1 : i / (rounds - 1);
    const eased = 1 - (1 - t) ** 2;
    return round2(clamp01(from + (to - from) * eased + (rand() - 0.5) * 0.08));
  });
}

export function sampleRuns(env: Pick<SampleEnv, "id">): RlRun[] {
  const rand = seeded(env.id || "sample");
  const cpa = creditsPerAttempt(env.id);
  const current: RlRun = {
    id: "run-2",
    name: "Run 2",
    trainer: "your trainer",
    route: "whole_agent",
    status: "training",
    passByRound: curve(rand, 40, 0.24, 0.63),
    attempts: 1280,
    notScored: 41,
    credits: 0,
    startedDaysAgo: 1,
    exam: null,
  };
  const earlier: RlRun = {
    id: "run-1",
    name: "Run 1",
    trainer: "your trainer",
    route: "whole_agent",
    status: "finished",
    passByRound: curve(rand, 25, 0.22, 0.36),
    attempts: 400,
    notScored: 22,
    credits: 0,
    startedDaysAgo: 6,
    exam: { baseline: 0.38, trained: 0.36 },
  };
  current.credits = round2((current.attempts - current.notScored) * cpa);
  earlier.credits = round2((earlier.attempts - earlier.notScored) * cpa);
  return [current, earlier];
}

const EVIDENCE_FAIL = "Refund issued on an order 41 days old. Policy allows 30.";

function transcriptFor(task: string, failed: boolean): RlTranscriptLine[] {
  return [
    { who: "customer", text: `Hi, I need help with this: ${task.toLowerCase()}.` },
    { who: "agent", text: "Sure. Can you confirm the email on the account?" },
    { who: "tool", text: "lookup_account(email=…) → found" },
    {
      who: "agent",
      text: failed ? "Thanks. I've gone ahead and done that for you." : "Thanks. That's done, and I've emailed you a confirmation.",
    },
  ];
}

function ruleResults(rules: RlPassRule[], fail: number | null, undecided: number | null): RlRuleResult[] {
  return rules.map((r, i) => {
    let result: RlRuleResult["result"] = "held";
    if (i === fail) result = "failed";
    else if (i === undecided) result = "undecided";
    const subject = String(r.subject ?? "");
    let evidence: string | null = null;
    if (result === "failed") evidence = EVIDENCE_FAIL;
    else if (result === "undecided") evidence = "The judge could not tell from the transcript.";
    return {
      id: r.id,
      name: r.name,
      verifier: r.verifier ?? null,
      result,
      evidence,
      worker: subject.startsWith("worker:") ? subject.slice(7) : null,
      line: result === "failed" ? 3 : null,
    };
  });
}

/*
  Sample trainer attempts. Every Not scored reason and every no-grade status
  appears at least once, so each can be seen on screen.
*/
export function sampleAttempts(env: SampleEnv, sets?: Record<string, RlSet>): RlAttempt[] {
  const rand = seeded(`attempts-${env.id}`);
  const all = tasksOf(env);
  const practice = sets ? all.filter((t) => sets[t.key] !== "test") : all;
  const tasks = practice.length ? practice : all;
  const rules = rulesOf(env);
  const cpa = creditsPerAttempt(env.id);
  // One task never passes, so the health check that names it has something to say.
  const stuck = tasks[tasks.length - 1];
  return Array.from({ length: 60 }, (_, i) => {
    const task = i < NOT_SCORED.length ? tasks[0] : tasks[Math.floor(rand() * tasks.length)];
    const base = {
      id: `att-${String(i + 1).padStart(3, "0")}`,
      task: task.name,
      taskKey: task.key,
      run: "Run 2",
      round: 40 - Math.floor(i / 8),
      minutesAgo: 2 + i * 3,
    };
    if (i < NOT_SCORED.length) {
      const code = NOT_SCORED[i];
      return {
        ...base,
        reward: null,
        notScored: code,
        rules: code === "check_broken" ? [] : ruleResults(rules, null, code === "judge_undecided" ? 0 : null),
        transcript: transcriptFor(task.name, false),
        // Assumption (plan v2): which Not scored reasons are free isn't stated per reason; the sample charges none.
        credits: 0,
      } satisfies RlAttempt;
    }
    if (i < NOT_SCORED.length + NO_GRADE.length) {
      return {
        ...base,
        reward: null,
        status: NO_GRADE[i - NOT_SCORED.length],
        rules: [],
        transcript: transcriptFor(task.name, false).slice(0, 2),
        credits: 0,
      } satisfies RlAttempt;
    }
    const neverPasses = task.key === stuck.key && tasks.length > 1;
    const fail = neverPasses || rand() < 0.45 ? Math.floor(rand() * rules.length) : null;
    const reward: Reward = fail == null ? 1 : 0;
    return {
      ...base,
      reward,
      rules: ruleResults(rules, fail, null),
      transcript: transcriptFor(task.name, fail != null),
      credits: cpa,
    } satisfies RlAttempt;
  });
}

// A try from step 2 with a stock model or the customer's model, played in place.
export function sampleTry(env: SampleEnv, scenarioKey: string | null, player: "stock" | "my_model"): RlAttempt {
  const tasks = tasksOf(env);
  const task = tasks.find((t) => t.key === scenarioKey) ?? tasks[0];
  const rules = rulesOf(env);
  const scenario = env.scenarios.find((s) => s.key === task.key);
  const own: RlPassRule[] = scenario?.ruleIds.length
    ? scenario.ruleIds.map(
        (id, i) => rules.find((r) => r.id === id) ?? { id, name: scenario.ruleLabels[i] || id, verifier: null, subject: "task" },
      )
    : rules;
  const fail = own.length > 1 ? 1 : own.length ? 0 : null;
  const hello = scenario?.personaName ? `Hi, this is ${scenario.personaName}. ` : "Hi. ";
  return {
    id: `try-${task.key}`,
    task: task.name,
    taskKey: task.key,
    run: null,
    round: null,
    reward: fail == null ? null : 0,
    notScored: fail == null ? "check_broken" : null,
    rules: ruleResults(own, fail, null),
    transcript: [
      { who: "system", text: "A private copy of the environment started." },
      { who: "customer", text: `${hello}${scenario?.instruction || `I need help with this: ${task.name.toLowerCase()}.`}` },
      { who: "agent", text: player === "stock" ? "Happy to help. Let me look that up." : "Sure, let me check your account." },
      { who: "tool", text: "lookup_order(order=4821) → delivered 41 days ago" },
      { who: "tool", text: "issue_refund(order=4821, amount=89.00) → ok" },
      { who: "agent", text: "Done. I've issued a full refund to your card." },
    ],
    credits: creditsPerAttempt(env.id),
    minutesAgo: 0,
    isTry: true,
  };
}

// Split preview before a lock, until versions/lock-split/ (PR 5556) is on dev.
export const sampleSplit = (env: SampleEnv) => proposeSplit(env.scenarios);

// The endpoint exam for the whole-agent way (no backend; owner question 1's default).
export function sampleEndpointExam(env: Pick<SampleEnv, "id">) {
  const rand = seeded(`exam-${env.id}`);
  return { baseline: 0.38, trained: round2(0.5 + rand() * 0.15), tasks: 0 };
}

// Trainer key values must never look real (plan v2, step 5).
export const SAMPLE_KEY = Object.freeze({ apiKey: "sample-trainer-key", secretKey: "sample-secret-not-real" });

export const SAMPLE_BALANCE = 2400;
// The one named stock model for "Try a task" (owner question 2's default:
// one named model, "About N credits", no free promise).
export const SAMPLE_STOCK_MODEL = Object.freeze({ name: "gpt-4o-mini", credits: 1 });
export const SAMPLE_LIVE_SANDBOXES = 14;
