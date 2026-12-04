/*
  One run's metered cost — the single source the run header's cost line, the
  Cost drawer and Insights' cost answers all read, so the three never
  disagree. Priced per call with the same rules as Settings → Usage
  (usageLedger.priceRun); never estimated from trials.
*/
import { resolveEval } from "./evals";
import {
  judgeCreditsOf,
  judgesOf,
  platformUsdOf,
  usageOfTask,
} from "./pricing";
import { priceRun } from "./usageLedger";

const DAY = 24 * 60 * 60 * 1000;

export const runCostOf = ({ run, env, envState, tasks, free = null }) => {
  const voice = ["voice", "multi"].includes(env?.surface);
  const repeats = run?.repeats || 1;
  const evals = (run?.evals || envState?.evals || [])
    .map(resolveEval)
    .filter(Boolean);
  const judges = judgesOf(evals);
  const judgeCredits = judgeCreditsOf(evals);
  const rows = (tasks || [])
    .map((t) => ({
      task: t,
      ...usageOfTask(t, { voice, judgeCredits, judges, repeats }),
    }))
    .sort((a, b) => b.credits - a.credits);
  const charged = rows.filter((r) => r.charged);
  const waived = rows.filter((r) => !r.charged);
  const callsCharged = charged.reduce((a, r) => a + r.samples, 0);
  const qty = charged.reduce((a, r) => a + r.qty, 0);
  const sim = charged.reduce((a, r) => a + r.simCredits, 0);
  const evalCredits = charged.reduce((a, r) => a + r.evalCredits, 0);
  const actual = sim + evalCredits;
  const record = (envState?.runs || []).find((r) => r.id === run?.id) || null;
  /* Debug failures, charged once when it was first opened. */
  const analysis = record?.analysis || null;
  const used = actual + (analysis?.credits || 0);
  /* What the run is billed: its usage less its share of the free tier. */
  const billed = Math.max(0, used - (free?.credits || 0));
  /* Billed outside Future AGI (the voice platform's minutes): provisional
     until the provider reports, final a day after the run ended. */
  const external = voice ? platformUsdOf(envState, qty) : null;
  const endedMs = Date.parse(record?.finishedAt || "");
  const finalized = !external || (endedMs && Date.now() - endedMs > DAY);
  return {
    voice,
    evals,
    rows,
    charged,
    waived,
    callsCharged,
    qty,
    sim,
    evalCredits,
    actual,
    record,
    analysis,
    free,
    used,
    billed,
    external,
    finalized,
  };
};

/* The finished run just before this one, priced from the same ledger. */
export const previousRunCostOf = ({ run, env, envState }) => {
  const runs = (envState?.runs || []).filter(
    (r) => r.finishedAt && !r.pending && r.id !== run?.id,
  );
  const mine = run?.ordinal ?? Infinity;
  const prev = runs
    .filter((r) => (r.ordinal ?? 0) < mine)
    .sort((a, b) => (b.ordinal ?? 0) - (a.ordinal ?? 0))[0];
  if (!prev) return null;
  const p = priceRun(env, envState, prev);
  return p ? { run: prev, ...p } : null;
};
