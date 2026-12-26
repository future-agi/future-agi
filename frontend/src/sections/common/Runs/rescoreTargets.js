// What a re-score sends, from the runs and evaluations the server lists. Pure.
//   prompt, agent and endpoint runs: rerun-cells {user_eval_metric_ids,
//     source_ids | cells}, one request per experiment. The server scores the
//     outputs those runs stored and never sends a row again.
//   uploaded runs: experiment-runs/{id}/evaluate/, one request per run and
//     evaluation, with the version the run was scored with.
// A run that can't be re-scored now comes back with the reason.
import { isContractedApiPath } from "src/api/contracts/api-surface";
import { canRerunHere } from "./runKind";
import { getRunStatus } from "./runStatus";
import { joinAnd } from "./rescoreWords";

const EVALUATE = "/model-hub/experiment-runs/{run_id}/evaluate/";

/**
 * The evaluation's own id on a run (each experiment has its own copy).
 * `uem_ids` holds only the runs whose scores can be corrected: never an
 * endpoint's or an uploaded one's.
 */
export const evalIdOn = (def, runId) =>
  def?.local_metric_ids?.[runId] ?? def?.uem_ids?.[runId] ?? null;

/** The newest run of each prompt, agent or endpoint among `runs`. */
export function newestRuns(runs = []) {
  const newest = new Map();
  runs.forEach((run) => {
    const key = run?.native_config_id
      ? `${run.experiment_id}|${run.native_config_id}`
      : run?.run_id;
    const seen = newest.get(key);
    if (!seen || (run?.ordinal ?? 0) > (seen.ordinal ?? 0))
      newest.set(key, run);
  });
  const kept = new Set(newest.values());
  return runs.filter((run) => kept.has(run));
}

/** A run the experiment itself made, a voice call of an endpoint included. */
const ofExperiment = (run) =>
  ["native", "http"].includes(run?.source) || canRerunHere(run);

/** One evaluate request of an uploaded run, or the reason there is none. */
function uploadedPost(run, def, id) {
  const action = def?.version_actions?.[run.run_id];
  const version = def?.versions?.[run.run_id];
  if (action?.kind !== "external" || !version || !isContractedApiPath(EVALUATE))
    return {
      reason: action?.reason ?? "Uploaded results can't be re-scored here.",
    };
  return {
    url: EVALUATE.replace("{run_id}", encodeURIComponent(String(run.run_id))),
    body: {
      run_id: crypto.randomUUID(),
      evaluator_metric_id: id,
      evaluator_version_id: version,
    },
    // This route has no dry run.
    estimate: false,
  };
}

/** Why a run Future AGI started can't be re-scored now, or null. */
function refusalOf(run) {
  const name = run.label ?? run.name ?? "this run";
  if (!run.experiment_id) return `${name} belongs to no experiment.`;
  const status = getRunStatus(run);
  if (status.active || status.waiting)
    return `Wait until ${name} has finished, then re-score it.`;
  if (Number(run.trials) > 1)
    return `${name} ran every row ${run.trials} times. Only runs with one try per row can be re-scored.`;
  return null;
}

/**
 * The request of a re-score, for useRescore.
 * @param {{runs: object[], defs: object[], rowIds?: string[]}} o  `runs` of R1
 *   or R3, `defs` their evaluations (R1 `metric_defs`, R3 `metrics`)
 * @returns {{runs: object[], evalNames: string[], evalIdsOf: Function,
 *   uploads: object[], reason: string|null}}  `reason` says what is left out
 */
export function rescoreAsk({ runs = [], defs = [], rowIds }) {
  const scored = [];
  const uploads = [];
  const names = new Set();
  const reasons = new Set();
  runs.forEach((run) => {
    const own = defs
      .map((def) => ({ def, id: evalIdOn(def, run?.run_id) }))
      .filter(({ id }) => id);
    if (!own.length) return;
    let sent = false;
    if (ofExperiment(run)) {
      const refusal = refusalOf(run);
      if (refusal) {
        reasons.add(refusal);
        return;
      }
      sent = true;
      own.forEach(({ def }) => names.add(def.name ?? def.key));
    } else {
      own.forEach(({ def, id }) => {
        const post = rowIds
          ? { reason: "Uploaded results are re-scored as a whole run." }
          : uploadedPost(run, def, id);
        if (post.reason) {
          reasons.add(post.reason);
          return;
        }
        uploads.push(post);
        names.add(def.name ?? def.key);
        sent = true;
      });
    }
    if (sent) scored.push(run);
  });
  const none = `${joinAnd(defs.map((d) => d?.name ?? d?.key).filter(Boolean)) || "This evaluation"} has no scores on these runs, so there is nothing to re-score.`;
  return {
    runs: scored,
    evalNames: [...names],
    evalIdsOf: (run) =>
      ofExperiment(run)
        ? defs.map((def) => evalIdOn(def, run?.run_id)).filter(Boolean)
        : [],
    uploads,
    rowIds,
    reason: reasons.size ? [...reasons].join(" ") : scored.length ? null : none,
  };
}
