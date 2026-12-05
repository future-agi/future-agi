/*
  "Is this a fair exam?": warnings on the train / test split, before the lock.
  The test split grades the trained model, so it should check what training
  practised. Locking stays allowed; these never block.
*/
import { subGoalsOfScenario, useCaseId as caseKeyOf } from "./envModel";

/** Below this share of all scenarios, the test split is too thin to trust. */
export const MIN_TEST_SHARE = 0.15;

const rulesOfIds = (rows, ids, env, envState) => {
  const out = new Map();
  ids.forEach((id) => {
    const row = rows.find((r) => r.id === id);
    if (!row) return;
    subGoalsOfScenario(row, env, envState).forEach((g) => {
      if (g.id && !out.has(g.id)) out.set(g.id, g.text);
    });
  });
  return out;
};

/**
 * The checks on a split ({ train: ids, test: ids }, as splitOf returns):
 * [{ id, label, names, hint }], empty when the exam is fair.
 *  - untested rules: pass rules (sub-goals) only train scenarios have
 *  - untested use cases: scenario groups with no test scenario
 *  - thin test: test is under 15% of all scenarios
 */
export const fairExamOf = (env, envState, split) => {
  const train = split?.train || [];
  const test = split?.test || [];
  const total = train.length + test.length;
  if (!total) return [];
  const rows = envState?.scenarios || [];
  const issues = [];

  const testRules = rulesOfIds(rows, test, env, envState);
  const untestedRules = [...rulesOfIds(rows, train, env, envState)]
    .filter(([id]) => !testRules.has(id))
    .map(([, text]) => text);
  if (untestedRules.length)
    issues.push({
      id: "rules",
      label: `${untestedRules.length} pass ${untestedRules.length === 1 ? "rule is" : "rules are"} never tested`,
      names: untestedRules,
      hint: "Move one to test",
    });

  const useCaseOf = (id) => {
    const text = rows.find((r) => r.id === id)?.useCase;
    return text ? { key: caseKeyOf(text), text } : null;
  };
  const inTest = new Set(
    test
      .map(useCaseOf)
      .filter(Boolean)
      .map((u) => u.key),
  );
  const cases = new Map();
  [...train, ...test].forEach((id) => {
    const u = useCaseOf(id);
    if (u && !inTest.has(u.key)) cases.set(u.key, u.text);
  });
  if (cases.size)
    issues.push({
      id: "cases",
      label: `${cases.size} use ${cases.size === 1 ? "case has" : "cases have"} no test scenario`,
      names: [...cases.values()],
      hint: "Move one to test",
    });

  if (test.length / total < MIN_TEST_SHARE)
    issues.push({
      id: "share",
      label: `Test is only ${Math.round((test.length / total) * 100)}%`,
      names: [],
      hint: "Move one to test",
    });
  return issues;
};
