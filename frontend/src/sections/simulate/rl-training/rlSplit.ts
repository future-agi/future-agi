/*
  Step 3's split: which scenarios are practice tasks (train split) and which are
  exam tasks (test split), and the balance warnings computed from the rows.

  Before a lock the backend's own proposal (versions/lock-split/, PR 5556) is
  not on dev, so this proposes the same way the plan describes; after a lock the
  sets come from the run plan and this only computes the warnings. Everything
  here is pure, so it works the same on sample and real rows.
*/
import type { RlRoute } from "./rlTraining.constants";
import type { RlScenario, RlSet } from "./rlTypes";

export const MIN_TEST = 4;
export const MIN_TRAIN = 1;

// FNV-1a: the same scenario key always lands in the same place.
export function keyHash(key: string) {
  let h = 0x811c9dc5;
  for (let i = 0; i < key.length; i += 1) {
    h ^= key.charCodeAt(i);
    h = Math.imul(h, 0x01000193);
  }
  return h >>> 0;
}

// About 30% go to the exam; about 20% when that is 60 tasks or more; at least
// 4 exam tasks. The exam is never made bigger than practice to reach 4: a set
// that small proposes its 30% and the lock refuses it (lock_too_few_test).
export function examTarget(total: number) {
  if (total <= 1) return 0;
  const t30 = Math.round(total * 0.3);
  const t20 = Math.round(total * 0.2);
  const target = Math.max(MIN_TEST, t20 >= 60 ? t20 : t30);
  const half = Math.floor(total / 2);
  return target <= half ? target : Math.max(1, Math.min(t30, half));
}

const byHash = (a: RlScenario, b: RlScenario) => keyHash(a.key) - keyHash(b.key) || a.key.localeCompare(b.key);

/*
  The proposal: spread by use case so each use case with two or more scenarios
  has both practice and exam tasks, the exam members picked by the scenario
  key's hash (fixed per scenario, not random). `fixed` holds scenarios an
  earlier lock placed; they never move.
*/
export function proposeSplit(rows: RlScenario[], fixed: Record<string, RlSet> = {}): Record<string, RlSet> {
  const target = examTarget(rows.length);
  const share = rows.length ? target / rows.length : 0;
  const groups = new Map<string, RlScenario[]>();
  rows.forEach((r) => {
    const list = groups.get(r.useCase) ?? [];
    list.push(r);
    groups.set(r.useCase, list);
  });
  const plan = [...groups.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([useCase, list]) => {
      const size = list.length;
      const min = size >= 2 ? 1 : 0;
      const max = size >= 2 ? size - 1 : size;
      const ideal = size * share;
      return { useCase, list, ideal, min, max, want: Math.min(max, Math.max(min, Math.round(ideal))) };
    });
  // Bring the total to the target, one group at a time, where it strays least.
  // The spread gives way when it can't be met: too many small use cases.
  let sum = plan.reduce((s, g) => s + g.want, 0);
  const settle = (strict: boolean) => {
    for (let guard = 0; sum !== target && guard < rows.length * 2; guard += 1) {
      const up = sum < target;
      const lo = (g: (typeof plan)[number]) => (strict ? g.min : 0);
      const hi = (g: (typeof plan)[number]) => (strict ? g.max : g.list.length);
      const candidates = plan.filter((g) => (up ? g.want < hi(g) : g.want > lo(g)));
      if (!candidates.length) return;
      candidates.sort((a, b) => (up ? b.ideal - b.want - (a.ideal - a.want) : a.ideal - a.want - (b.ideal - b.want)));
      candidates[0].want += up ? 1 : -1;
      sum += up ? 1 : -1;
    }
  };
  settle(true);
  settle(false);
  const out: Record<string, RlSet> = {};
  plan.forEach((g) => {
    const placed = g.list.filter((r) => fixed[r.key]);
    placed.forEach((r) => {
      out[r.key] = fixed[r.key];
    });
    let exam = placed.filter((r) => fixed[r.key] === "test").length;
    [...g.list]
      .filter((r) => !fixed[r.key])
      .sort(byHash)
      .forEach((r) => {
        if (exam < g.want) {
          out[r.key] = "test";
          exam += 1;
        } else {
          out[r.key] = "train";
        }
      });
  });
  return out;
}

export function splitCounts(rows: RlScenario[], sets: Record<string, RlSet>) {
  const test = rows.filter((r) => sets[r.key] === "test").length;
  return { train: rows.length - test, test };
}

export type WarningSeverity = "warning" | "block" | "info" | "success";

export interface SplitWarning {
  id: string;
  severity: WarningSeverity;
  text: string;
  // What "Show" filters the table to.
  show?: { set?: RlSet; rule?: string; useCase?: string; mustPass?: boolean; actors?: boolean };
  // The backend code, for warnings that block the lock.
  code?: string;
}

export const SPLIT_COPY = Object.freeze({
  onlyExam: (rule: string) =>
    `'${rule}' appears only in exam tasks. Your AI can't practise it, so expect it to fail the exam. Move one scenario with this rule to practice.`,
  onlyPractice: (rule: string) =>
    `'${rule}' appears only in practice tasks. The exam can't tell you if your AI learned it. Move one scenario with this rule to the exam.`,
  noExamUseCase: (useCase: string) => `No exam task covers '${useCase}'.`,
  noPracticeUseCase: (useCase: string) => `No practice task covers '${useCase}'.`,
  tooFewExam: (n: number) =>
    `A lock needs at least ${MIN_TEST} exam tasks. You have ${n}. Add scenarios or move some to the exam.`,
  noPractice: "A lock needs at least 1 practice task.",
  examShare: (p: number) =>
    `The exam is ${p}% of all tasks. About 30% is usual. A very small exam gives a noisy score.`,
  mustPassOneSide: (set: string) => `All must-pass scenarios are in ${set}.`,
  skipped: (n: number) =>
    `${n} practice tasks use extra people or start from an event. They are skipped when your agent runs on your side.`,
  balanced: "Every pass rule and every use case appears in both sets.",
});

const SET_WORD: Record<RlSet, string> = { train: "practice", test: "the exam" };

export function splitWarnings(rows: RlScenario[], sets: Record<string, RlSet>, route: RlRoute | null): SplitWarning[] {
  const out: SplitWarning[] = [];
  if (!rows.length) return out;
  const { train, test } = splitCounts(rows, sets);

  // Pass rules: in which sets each appears.
  const rules = new Map<string, { label: string; sets: Set<RlSet> }>();
  rows.forEach((r) =>
    r.ruleIds.forEach((id, i) => {
      const entry = rules.get(id) ?? { label: r.ruleLabels[i] || id, sets: new Set<RlSet>() };
      entry.sets.add(sets[r.key] ?? "train");
      rules.set(id, entry);
    }),
  );
  let unbalanced = false;
  rules.forEach((entry, id) => {
    if (entry.sets.size === 2) return;
    unbalanced = true;
    const only = [...entry.sets][0];
    out.push(
      only === "test"
        ? { id: `rule-exam-${id}`, severity: "warning", text: SPLIT_COPY.onlyExam(entry.label), show: { rule: id } }
        : { id: `rule-practice-${id}`, severity: "warning", text: SPLIT_COPY.onlyPractice(entry.label), show: { rule: id } },
    );
  });

  // Use cases with enough scenarios to have both.
  const cases = new Map<string, { size: number; sets: Set<RlSet> }>();
  rows.forEach((r) => {
    const entry = cases.get(r.useCase) ?? { size: 0, sets: new Set<RlSet>() };
    entry.size += 1;
    entry.sets.add(sets[r.key] ?? "train");
    cases.set(r.useCase, entry);
  });
  cases.forEach((entry, useCase) => {
    if (entry.size < 2 || entry.sets.size === 2) return;
    unbalanced = true;
    out.push(
      entry.sets.has("test")
        ? { id: `case-practice-${useCase}`, severity: "warning", text: SPLIT_COPY.noPracticeUseCase(useCase), show: { useCase } }
        : { id: `case-exam-${useCase}`, severity: "warning", text: SPLIT_COPY.noExamUseCase(useCase), show: { useCase } },
    );
  });

  if (test < MIN_TEST)
    out.push({ id: "too-few-test", severity: "block", text: SPLIT_COPY.tooFewExam(test), code: "lock_too_few_test", show: { set: "test" } });
  if (train < MIN_TRAIN) out.push({ id: "too-few-train", severity: "block", text: SPLIT_COPY.noPractice, code: "lock_too_few_train" });

  const share = Math.round((test / rows.length) * 100);
  if (share < 15 || share > 45) out.push({ id: "share", severity: "info", text: SPLIT_COPY.examShare(share), show: { set: "test" } });

  const mustPass = rows.filter((r) => r.mustPass);
  if (mustPass.length >= 2) {
    const sides = new Set(mustPass.map((r) => sets[r.key] ?? "train"));
    if (sides.size === 1) {
      const side = [...sides][0];
      out.push({ id: "must-pass", severity: "info", text: SPLIT_COPY.mustPassOneSide(SET_WORD[side]), show: { mustPass: true } });
    }
  }

  if (route === "whole_agent") {
    const skipped = rows.filter((r) => r.usesActors && (sets[r.key] ?? "train") === "train").length;
    if (skipped) out.push({ id: "skipped", severity: "info", text: SPLIT_COPY.skipped(skipped), show: { actors: true, set: "train" } });
  }

  if (!unbalanced) out.push({ id: "balanced", severity: "success", text: SPLIT_COPY.balanced });
  return out;
}

export const blocksLock = (warnings: SplitWarning[]) => warnings.some((w) => w.severity === "block");

// The split table's filters.
export interface SplitFilters {
  set: "all" | RlSet;
  useCase: string;
  rule: string;
  movedOnly: boolean;
  mustPass?: boolean;
  actors?: boolean;
}

export const NO_FILTERS: SplitFilters = Object.freeze({ set: "all", useCase: "", rule: "", movedOnly: false });

export const filterRows = (rows: RlScenario[], sets: Record<string, RlSet>, moved: Record<string, RlSet>, f: SplitFilters) =>
  rows.filter(
    (r) =>
      (f.set === "all" || (sets[r.key] ?? "train") === f.set) &&
      (!f.useCase || r.useCase === f.useCase) &&
      (!f.rule || r.ruleIds.includes(f.rule)) &&
      (!f.movedOnly || Boolean(moved[r.key])) &&
      (!f.mustPass || r.mustPass) &&
      (!f.actors || r.usesActors),
  );
