// support/ and compare/ in the real shapes (simulate/serializers/rl_ui.py in PR #9709).

const daysAgo = (days) =>
  new Date(Date.now() - days * 86_400_000).toISOString();

const LONG_SCENARIO =
  "Passenger on a cancelled overnight connection asks to rebook onto a partner airline";

const NO_HELD_OUT = { available: true, reason_code: null, reason: null };

export const supportFixture = {
  full: {
    locked: true,
    lock: { label: "2026.12.1", train_tasks: 10, test_tasks: 4 },
    outside_agent: {
      supported: true,
      reason_code: null,
      reason: null,
      unserved_scenarios: {
        known: true,
        count: 1,
        items: [
          {
            scenario: "rebook-5",
            reason: "Your own agent cannot answer simulated actors.",
          },
        ],
      },
    },
    hosted_agent: { supported: true, reason_code: null, reason: null },
    held_out: NO_HELD_OUT,
  },
  long: {
    locked: true,
    lock: { label: "2026.12.1", train_tasks: 10_400, test_tasks: 2_600 },
    outside_agent: {
      supported: false,
      reason_code: "not_served",
      reason: `No sealed release or built bundle is available for this lock: ${LONG_SCENARIO}.`,
      unserved_scenarios: {
        known: true,
        count: 12,
        items: Array.from({ length: 12 }, (_, index) => ({
          scenario: `${LONG_SCENARIO} ${index + 1}`,
          reason: "Your own agent cannot answer simulated actors.",
        })),
      },
    },
    hosted_agent: {
      supported: false,
      reason_code: "policy_agent_not_source",
      reason: "Ready catalogue environments run outside agents only.",
    },
    held_out: {
      available: false,
      reason_code: "setting_off",
      reason: "Held-out evaluation is turned off for this environment.",
    },
  },
  // Locked and served, but no training session has run yet, so the unserved list isn't known.
  unknown: {
    locked: true,
    lock: { label: "2026.12.1", train_tasks: 10, test_tasks: 4 },
    outside_agent: {
      supported: true,
      reason_code: null,
      reason: null,
      unserved_scenarios: { known: false, count: 0, items: [] },
    },
    hosted_agent: { supported: true, reason_code: null, reason: null },
    held_out: NO_HELD_OUT,
  },
  // Not locked: the outside agent isn't served, and no unserved list is learned yet.
  empty: {
    locked: false,
    lock: null,
    outside_agent: {
      supported: false,
      reason_code: "not_served",
      reason: "Lock this environment to train an outside agent.",
      unserved_scenarios: { known: false, count: 0, items: [] },
    },
    hosted_agent: { supported: true, reason_code: null, reason: null },
    held_out: NO_HELD_OUT,
  },
};

// As dev sends it today: both ways served, held-out switched off for this environment.
supportFixture.heldOutOff = {
  ...supportFixture.full,
  held_out: supportFixture.long.held_out,
};

// Unlocked locks the stand-in's lock history starts with: versions/ (locked_versions),
// locks/ and runs/ all read it, so the earlier-locks line and drawer show locally. The
// environment got new versions after the last of them (stale, changedAt: when the current
// pair became the default, the same for every lock it postdates).
export const earlierLocksFixture = {
  full: [
    {
      label: "2026.11.2",
      lockedAt: daysAgo(20),
      unlockedAt: daysAgo(9),
      train: 10,
      test: 4,
      stale: true,
      changedAt: daysAgo(8),
    },
    {
      label: "2026.11.1",
      lockedAt: daysAgo(30),
      unlockedAt: daysAgo(21),
      train: 8,
      test: 4,
      stale: true,
      changedAt: daysAgo(8),
    },
  ],
  long: Array.from({ length: 30 }, (_, index) => ({
    label: `2026.${(index % 12) + 1}.${index + 1}`,
    // newest first, as locks/ lists them
    lockedAt: daysAgo(110 + index * 10),
    unlockedAt: daysAgo(105 + index * 10),
    train: 10_400,
    test: 2_600,
    stale: true,
    changedAt: daysAgo(100),
  })),
  empty: [],
};

// compare/ as rl_ui_runs.compare_runs builds it: the first run is the baseline, the last the
// target. The headline is on held-out when both ends have a finished score, else on training.
const round4 = (value) => Math.round(value * 10_000) / 10_000;
const heldOutOf = (run) =>
  run.held_out?.state === "finished" && run.held_out.pass_rate != null
    ? {
        checkpoint: run.held_out.checkpoint,
        pass_rate: run.held_out.pass_rate,
        ci95: run.held_out.ci95,
      }
    : null;
// Even scenarios rise with the run's place and odd ones fall, so both better and worse show.
const scenarioRate = (run, at, index) =>
  run.training_pass_rate == null
    ? null
    : round4(
        Math.min(
          1,
          Math.max(0, 0.4 + index * 0.05 + (index % 2 ? -1 : 1) * at * 0.15),
        ),
      );

// "worse": both ends scored on held-out, the newer 15 pts under the baseline, so the API's
// worse verdict (D58's red) shows.
const scoredAt = (run, passRate) => ({
  ...run,
  held_out: {
    ...run.held_out,
    state: "finished",
    checkpoint: run.held_out?.checkpoint ?? run.last_checkpoint ?? "ckpt-1",
    pass_rate: passRate,
    ci95: null,
  },
});

// rl_ui_runs._verdict: 10 pts or more with 3 or more scored on each side is a call.
const verdictOf = (delta, baseScored, targetScored) =>
  delta != null &&
  baseScored >= 3 &&
  targetScored >= 3 &&
  Math.abs(delta) >= 0.1
    ? delta > 0
      ? "improved"
      : "worse"
    : "not enough to tell";

// "empty": the runs compare, but nothing in them is scored yet.
const unscored = (run) => ({
  ...run,
  scored: 0,
  passed: 0,
  training_pass_rate: null,
  held_out: null,
});

export const compareBody = (compared, mode) => {
  let runs = mode === "empty" ? compared.map(unscored) : compared;
  if (mode === "worse") {
    const rate = heldOutOf(runs[0])?.pass_rate ?? 0.75;
    runs = runs.map((run, at) => {
      if (at === 0) return scoredAt(run, rate);
      return at === runs.length - 1
        ? scoredAt(run, round4(Math.max(0, rate - 0.15)))
        : run;
    });
  }
  const [base, target] = [runs[0], runs.at(-1)];
  const [baseHeldOut, targetHeldOut] = [heldOutOf(base), heldOutOf(target)];
  const trainingDelta =
    base.training_pass_rate != null && target.training_pass_rate != null
      ? round4(target.training_pass_rate - base.training_pass_rate)
      : null;
  const training = {
    delta: trainingDelta,
    verdict: verdictOf(trainingDelta, base.scored, target.scored),
  };
  let headline;
  if (baseHeldOut && targetHeldOut) {
    const delta = round4(targetHeldOut.pass_rate - baseHeldOut.pass_rate);
    headline = {
      basis: "held_out",
      baseline: base.run_ref,
      delta,
      // The stub counts every held-out score as 4 graded.
      verdict: verdictOf(delta, 4, 4),
      training,
    };
  } else {
    headline = {
      basis: "training",
      baseline: base.run_ref,
      delta: trainingDelta,
      verdict: "no_held_out",
      training,
    };
  }
  const counts = { better: 0, worse: 0, same: 0, too_few: 0 };
  const scenarios = Array.from(
    { length: mode === "empty" ? 0 : 6 },
    (_, index) => {
      const byRun = runs.map((run, at) => {
        const rate = scenarioRate(run, at, index);
        return {
          run_ref: run.run_ref,
          pass_rate: rate,
          scored: rate == null ? 0 : 12,
        };
      });
      const [first, last] = [byRun[0], byRun.at(-1)];
      if (first.scored < 3 || last.scored < 3) counts.too_few += 1;
      else if (last.pass_rate - first.pass_rate >= 0.1) counts.better += 1;
      else if (first.pass_rate - last.pass_rate >= 0.1) counts.worse += 1;
      else counts.same += 1;
      return {
        scenario: `rebook-${index + 1}`,
        title:
          mode === "long"
            ? `${LONG_SCENARIO} ${index + 1}`
            : `Rebook a delayed flight ${index + 1}`,
        by_run: byRun,
      };
    },
  );
  return {
    runs: runs.map((run) => ({
      run_ref: run.run_ref,
      name: run.name,
      held_out: heldOutOf(run),
      training_pass_rate: run.training_pass_rate,
    })),
    headline,
    counts,
    scenarios,
  };
};
