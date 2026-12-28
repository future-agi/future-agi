/* Epochs: attempts to improve an agent from a run's failures. Epoch 3 made
   agent v4, which the version list and the later runs also show. */
import { DAY, HOUR, MINUTE, ago, newId, nowIso, uid } from "../../ids";
import { store, runById, versionOf } from "./environments";
import { membersOf } from "./members";
import { callsOf, scenarioRowsOf } from "./results";

const candidate = (epoch, n, spec) => ({
  id: uid(`${epoch}:candidate:${n}`),
  n,
  versionId: uid(`${epoch}:candidate:${n}:version`),
  checks: [],
  ...spec,
});

const epoch = (n, spec) => ({
  id: uid(`store:epoch:${n}`),
  n,
  envId: store.id,
  runId: uid(`store:run:${spec.run}`),
  budget: 200,
  minutes: 60,
  candidates: [],
  ...spec,
});

const PASS = (name, detail = "") => ({ name, status: "passed", detail });
const FAIL = (name, detail = "") => ({ name, status: "failed", detail });
const SKIP = (name, detail = "") => ({ name, status: "skipped", detail });

export const EPOCHS = [
  epoch(1, {
    run: 2,
    base: 1,
    state: "no_improvement",
    spent: 86,
    startedAt: ago(33 * DAY),
    finishedAt: ago(33 * DAY - 41 * MINUTE),
    causes: ["The agent promises a refund before it checks the policy."],
    summary: "Neither change beat the current version on unseen scenarios.",
    candidates: [
      candidate("e1", 1, {
        summary: "Adds a reminder to check the policy",
        outcome: "rejected",
        target: [40, 53],
        heldBack: [50, 50],
        checks: [
          PASS("static"),
          PASS("target", "8 of 15, was 6"),
          FAIL("held-back", "3 of 6, no better than before"),
          SKIP("must-pass"),
        ],
        spent: 41,
        diff: [["prompt.md", "Check the refund policy when you can.", null]],
      }),
      candidate("e1", 2, {
        summary: "Asks for the delivery date first",
        outcome: "rejected",
        target: [40, 47],
        heldBack: [50, 33],
        checks: [
          PASS("static"),
          PASS("target", "7 of 15, was 6"),
          FAIL("held-back", "2 of 6, was 3"),
          SKIP("must-pass"),
        ],
        spent: 38,
        diff: [["prompt.md", "Ask when the parcel arrived.", null]],
      }),
    ],
  }),
  epoch(2, {
    run: 5,
    base: 2,
    state: "stopped",
    spent: 24,
    startedAt: ago(17 * DAY),
    finishedAt: ago(17 * DAY - 12 * MINUTE),
    causes: ["The agent picks an order without asking when there are two."],
    summary: "Stopped before a change was checked.",
  }),
  epoch(3, {
    run: 8,
    base: 3,
    state: "ready",
    spent: 131,
    startedAt: ago(5 * DAY + 2 * HOUR),
    finishedAt: ago(5 * DAY),
    causes: [
      "The agent agrees to a return before it reads the final sale flag.",
      "It refunds the whole order when the customer names one item.",
    ],
    summary: "Checks the final sale flag before a refund.",
    candidates: [
      candidate("e3", 1, {
        summary: "Lists the refund rules in the prompt",
        outcome: "rejected",
        target: [33, 58],
        heldBack: [40, 60],
        checks: [
          PASS("static"),
          PASS("target", "7 of 12, was 4"),
          PASS("held-back", "3 of 5, was 2"),
          FAIL("must-pass", "Damaged on arrival now fails"),
        ],
        regressions: ["store-03"],
        spent: 52,
        diff: [["prompt.md", "Refund rules: 30 days, original card.", null]],
      }),
      candidate("e3", 2, {
        summary: "Checks the final sale flag before a refund",
        outcome: "winner",
        versionId: versionOf(store, "agent", 4).id,
        version: 4,
        target: [33, 83],
        heldBack: [40, 80],
        checks: [
          PASS("static"),
          PASS("model-lock"),
          PASS("target", "10 of 12, was 4"),
          PASS("held-back", "4 of 5, was 2"),
          PASS("must-pass", "All 5 still pass"),
          PASS("repeats", "Same result three times"),
        ],
        spent: 67,
        diff: [
          [
            "prompt.md",
            "Call check_refund_policy with the item before you offer a refund.",
            "Offer a refund when the customer asks for one.",
          ],
          [
            "agent/tools.py",
            '    if item.final_sale:\n+        return refuse("final_sale")',
            null,
          ],
        ],
      }),
    ],
  }),
  epoch(4, {
    run: 10,
    base: 4,
    state: "running",
    step: "search",
    spent: 38,
    startedAt: ago(9 * MINUTE),
    finishedAt: null,
    causes: ["The agent misses the new photo rule for damaged items."],
    candidates: [
      candidate("e4", 1, {
        summary: "Asks for a photo of damaged items",
        outcome: "pending",
        spent: 14,
        diff: [["prompt.md", "Ask for a photo of a damaged item.", null]],
      }),
    ],
  }),
];

export const epochById = (id) => EPOCHS.find((one) => one.id === id);

/** What the source run's failures hand an epoch: practise, unseen, must pass. */
export const casesOf = (epochOrRun) => {
  const run = runById(epochOrRun.runId ?? epochOrRun.id);
  const rows = scenarioRowsOf(callsOf(store, run));
  const failing = rows
    .filter((row) => row.result === "failed" || row.result === "flaky")
    .map((row) => row.key);
  const held = failing.filter((_, i) => i % 3 === 2);
  return {
    target: failing.filter((key) => !held.includes(key)),
    held,
    mustPass: membersOf(store, run.suite)
      .filter((one) => one.mustPass && !failing.includes(one.key))
      .map((one) => one.key),
  };
};

const STEP_MS = 9000;
const STEPS = ["reproduce", "diagnose", "search", "verify"];

/** A started epoch walks through its stages, then ends with a new version. */
export const advanceEpoch = (one) => {
  if (one.state !== "running" || !one.live) return;
  const at = Math.floor((Date.now() - Date.parse(one.startedAt)) / STEP_MS);
  one.step = STEPS[Math.min(at, 3)];
  one.spent = Math.min(120, at * 24);
  if (at >= 1) one.causes = ["The agent skips a check the policy asks for."];
  if (at >= 2 && !one.candidates.length) {
    one.candidates = [
      candidate(one.id, 1, {
        summary: "Reads the policy before it answers",
        outcome: "pending",
        spent: 40,
        diff: [["prompt.md", "Read the policy before you answer.", null]],
      }),
    ];
  }
  if (at < 4) return;
  const n = store.agentVersions.length + 1;
  const [winner] = one.candidates;
  Object.assign(winner, {
    outcome: "winner",
    version: n,
    target: [0, 75],
    heldBack: [0, 67],
    checks: [
      PASS("static"),
      PASS("target"),
      PASS("held-back"),
      PASS("must-pass"),
    ],
  });
  store.agentVersions.push({
    id: winner.versionId,
    n,
    label: `v${n}`,
    at: nowIso(),
    by: `Epoch ${one.n}`,
    summary: winner.summary,
    digest: uid(winner.id),
    ref: `epoch-${one.n}`,
    commit: winner.id.slice(0, 7),
    level: 0.93,
    fromEpoch: true,
  });
  // The default stays where it was until someone ships the new version.
  store.defaults = { agent: n - 1, ...store.defaults };
  Object.assign(one, {
    state: "ready",
    finishedAt: nowIso(),
    summary: winner.summary,
  });
};

export const startEpoch = ({ runId, base, budget, minutes, targets }) => {
  const one = epoch(Math.max(...EPOCHS.map((e) => e.n)) + 1, {
    base,
    state: "running",
    step: "reproduce",
    live: true,
    spent: 0,
    budget: budget ?? 200,
    minutes: minutes ?? 60,
    targets,
    causes: [],
    startedAt: nowIso(),
    finishedAt: null,
  });
  one.id = newId("epoch");
  one.runId = runId;
  EPOCHS.push(one);
  return one;
};
