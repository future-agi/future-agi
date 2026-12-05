/*
  Reward health: the checks that tell a customer, in plain words, whether their
  training signal can teach anything, before they burn GPU hours on it. They
  read only attempts and runs, so they work the same on sample and real data.
*/
import type { RlAttempt, RlRun } from "./rlTypes";

export type HealthRole = "success" | "warning" | "danger";

export interface HealthCheck {
  id: "varies" | "notScored" | "notScoredTask" | "taskStuck" | "shortcut" | "rising";
  role: HealthRole;
  title: string;
  body: string;
  // The task the check names, for "Open task".
  taskKey?: string | null;
}

const NOT_SCORED_LIMIT = 0.1;
const RISE = 0.15;
// A task needs this many graded attempts before "never passes / always passes" means anything.
const TASK_MIN = 4;

const pct = (n: number) => `${Math.round(n * 100)}%`;

export function rewardHealth(attempts: RlAttempt[], run: RlRun | null): HealthCheck[] {
  const checks: HealthCheck[] = [];
  // Attempts with no grade at all (cancelled, expired…) are not attempts the trainer learned from.
  const ended = attempts.filter((a) => !a.status);
  const graded = ended.filter((a) => a.reward != null);

  if (graded.length) {
    const passes = graded.filter((a) => a.reward === 1).length;
    if (passes === 0 || passes === graded.length) {
      checks.push({
        id: "varies",
        role: "warning",
        title: "Grades don't vary",
        body: `${passes === 0 ? "Every attempt fails" : "Every attempt passes"}, so there is nothing to learn from. Add harder (or easier) practice tasks.`,
      });
    } else {
      checks.push({
        id: "varies",
        role: "success",
        title: "Grades vary",
        body: `${pct(passes / graded.length)} of recent attempts pass, so your trainer has signal to learn from.`,
      });
    }
  }

  if (ended.length) {
    const notScored = ended.filter((a) => a.reward == null);
    const share = notScored.length / ended.length;
    if (share > NOT_SCORED_LIMIT) {
      checks.push({
        id: "notScored",
        role: "warning",
        title: `${pct(share)} of attempts were not scored`,
        body: "Those are left out of learning. Not scored attempts caused by us are free.",
      });
    }
    // One task causes most Not scored.
    const byTask = new Map<string, { name: string; n: number }>();
    notScored.forEach((a) => {
      const k = a.taskKey ?? a.task;
      byTask.set(k, { name: a.task, n: (byTask.get(k)?.n ?? 0) + 1 });
    });
    const worst = [...byTask.entries()].sort((a, b) => b[1].n - a[1].n)[0];
    if (worst && notScored.length >= 3 && worst[1].n / notScored.length > 0.5) {
      checks.push({
        id: "notScoredTask",
        role: "warning",
        title: "One task causes most Not scored attempts",
        body: `'${worst[1].name}' was not scored ${worst[1].n} times. Its check may be broken. Open the task, or tell us.`,
        taskKey: worst[0],
      });
    }
  }

  // One task never passes, or always passes.
  const perTask = new Map<string, { name: string; pass: number; n: number }>();
  graded.forEach((a) => {
    const k = a.taskKey ?? a.task;
    const cur = perTask.get(k) ?? { name: a.task, pass: 0, n: 0 };
    perTask.set(k, { name: a.task, pass: cur.pass + (a.reward === 1 ? 1 : 0), n: cur.n + 1 });
  });
  const varied = graded.some((a) => a.reward === 1) && graded.some((a) => a.reward === 0);
  if (varied) {
    const stuck = [...perTask.entries()].find(([, t]) => t.n >= TASK_MIN && (t.pass === 0 || t.pass === t.n));
    if (stuck) {
      const [key, t] = stuck;
      checks.push({
        id: "taskStuck",
        role: "warning",
        title: t.pass === 0 ? "One task never passes" : "One task always passes",
        body: `'${t.name}' ${t.pass === 0 ? "failed" : "passed"} all ${t.n} of its attempts, so it teaches nothing. ${t.pass === 0 ? "It may be too hard, or its check may be wrong." : "It may be too easy."}`,
        taskKey: key,
      });
    }
  }

  const curve = (run?.passByRound ?? []).filter((v): v is number => v != null);
  if (curve.length >= 2) {
    const rise = curve[curve.length - 1] - curve[0];
    if (run?.exam && rise > RISE && run.exam.trained <= run.exam.baseline) {
      checks.push({
        id: "shortcut",
        role: "danger",
        title: "Practice grades rose but the exam didn't",
        body: "The AI may have found a shortcut. Read a few passing attempts before training more.",
      });
    } else if (rise > RISE) {
      checks.push({
        id: "rising",
        role: "success",
        title: "Share passing is rising",
        body: `It went from ${pct(curve[0])} to ${pct(curve[curve.length - 1])} over ${curve.length} rounds. Run the exam to confirm it holds on tasks the AI never saw.`,
      });
    }
  }

  return checks;
}

// Share of each pass rule that held, over graded attempts.
export function passRates(attempts: RlAttempt[]) {
  const rules = new Map<string, { id: string; name: string; held: number; judged: number }>();
  attempts
    .filter((a) => a.reward != null)
    .forEach((a) =>
      a.rules
        .filter((r) => !r.worker && r.result !== "undecided")
        .forEach((r) => {
          const cur = rules.get(r.id) ?? { id: r.id, name: r.name, held: 0, judged: 0 };
          rules.set(r.id, { ...cur, held: cur.held + (r.result === "held" ? 1 : 0), judged: cur.judged + 1 });
        }),
    );
  return [...rules.values()]
    .map((r) => ({ id: r.id, name: r.name, rate: r.judged ? r.held / r.judged : null }))
    .sort((a, b) => (a.rate ?? 1) - (b.rate ?? 1));
}
