export const EVAL_SKIP_NO_REASON = "Skipped (no reason given)";

const firstNonEmptyText = (...values) => {
  for (const value of values) {
    if (typeof value === "string" && value.trim()) return value.trim();
  }
  return null;
};

/**
 * Skip reason carried by an eval result across trace (`skipped_reason`) and
 * run/experiment (`skip_reason`) payloads.
 */
export const evalSkipReason = (ev) =>
  firstNonEmptyText(ev?.skipped_reason, ev?.skip_reason);

/**
 * Visible line for a skipped eval row: matches DatapointDrawerV2's
 * `Skipped · <reason>` wording, or `Skipped (no reason given)` when absent.
 */
export const evalSkipText = (ev) => {
  const reason = evalSkipReason(ev);
  if (!reason) return EVAL_SKIP_NO_REASON;
  return /^skipped\b/i.test(reason) ? reason : `Skipped · ${reason}`;
};

// Detail responses retain raw eval_scores for legacy consumers. When only the
// additive rollup is available, recover the row's own spans rather than every
// descendant rollup entry; callers that recurse can then aggregate exactly
// once.
export const getOwnEvalScores = (entry) => {
  if (Array.isArray(entry?.eval_scores)) return entry.eval_scores;

  const spanId = entry?.observation_span?.id;
  const rollupEvals = entry?.eval_rollup?.evals;
  if (!spanId || !Array.isArray(rollupEvals)) return [];

  return rollupEvals.flatMap((evalEntry) =>
    (evalEntry?.spans || [])
      .filter((span) => String(span?.span_id) === String(spanId))
      .map((span) => {
        const value = span?.value;
        const isPassFail = value === "pass" || value === "fail";
        const isChoiceList = Array.isArray(value);
        return {
          ...span,
          // Timeline and graph consumers predate eval_rollup and read the
          // legacy score/result fields. Keep the additive fallback compatible
          // with those consumers without changing the rollup itself.
          score: isPassFail
            ? value === "pass"
              ? 100
              : 0
            : typeof value === "number"
              ? value
              : null,
          result: isPassFail
            ? value === "pass"
            : isChoiceList
              ? value
              : value ?? null,
          score_items: isChoiceList ? value : null,
          eval_config_id: evalEntry.eval_config_id,
          eval_name: evalEntry.eval_name,
        };
      }),
  );
};

/**
 * The one status reader for an eval entry. The Evals tab row, its summary
 * and the Trace Tree chips all read an eval through this, so a row reading
 * "Error" is never counted as a pass, and a pass never reads "Error".
 *
 * Order matters: a skipped eval is skipped; an errored eval (`error: true`,
 * the legacy `result: "ERROR"`, or `status: "errored"`) is an error even
 * when it carries a stale score or result; a non-terminal or never-assessed
 * eval has no verdict; otherwise the boolean `result` is the scorer's own
 * pass rule (a 0.65 under a 0.7 threshold fails), else `score >= 50`.
 * @returns {"pass"|"fail"|"error"|"skipped"|"running"|"pending"|"timed_out"|"na"|"not_reached"|"none"}
 */
export const evalStatusOf = (e) => {
  const status = String(e?.status || "").toLowerCase();
  if (e?.skipped === true || status === "skipped") return "skipped";
  if (
    e?.error === true ||
    e?.result === "ERROR" ||
    status === "errored" ||
    status === "error"
  )
    return "error";
  if (status === "running" || status === "pending" || status === "timed_out")
    return status;
  if (status === "na" || status === "not_reached") return status;
  if (e?.skipped_reason) return "skipped";
  if (e?.result === true) return "pass";
  if (e?.result === false) return "fail";
  if (typeof e?.score === "number") return e.score >= 50 ? "pass" : "fail";
  return "none";
};

/**
 * An eval entry's verdict from the one status reader: true for a pass,
 * false for a fail, null when it has none (errored, skipped, N/A …).
 */
export const evalPassOf = (e) => {
  const status = evalStatusOf(e);
  if (status === "pass") return true;
  if (status === "fail") return false;
  return null;
};

/**
 * Pass / fail / error / skipped / pending / non-verdict counts of a flat list
 * of eval entries, read through the one status reader. An errored eval ran and
 * did not pass, so it counts toward `total`; skipped, pending/running and other
 * non-verdict rows stay out of `total` and are tallied separately so headers
 * account for every row.
 * @returns {{pass: number, fail: number, error: number, skipped: number, pending: number, withoutVerdict: number, total: number}}
 */
export function countEvalStatuses(entries) {
  let pass = 0;
  let fail = 0;
  let error = 0;
  let skipped = 0;
  let pending = 0;
  let withoutVerdict = 0;
  (entries ?? []).forEach((e) => {
    const status = evalStatusOf(e);
    if (status === "pass") pass += 1;
    else if (status === "fail") fail += 1;
    else if (status === "error") error += 1;
    else if (status === "skipped") skipped += 1;
    else if (status === "pending" || status === "running") pending += 1;
    else withoutVerdict += 1;
  });
  return {
    pass,
    fail,
    error,
    skipped,
    pending,
    withoutVerdict,
    total: pass + fail + error,
  };
}

/**
 * A span's own count in words: "2 passed", "1 failed", "1 errored", or
 * "1 of 3 passed" when they are mixed; null when nothing has a status.
 */
export const evalCountLabel = ({ pass, fail, error, total }) => {
  if (!total) return null;
  if (pass === total) return `${pass} passed`;
  if (fail === total) return `${fail} failed`;
  if (error === total) return `${error} errored`;
  return `${pass} of ${total} passed`;
};

/** The word for an entry with no verdict (`N/A`, `Score error` …). */
const STATUS_WORDS = {
  error: "Score error",
  na: "N/A",
  not_reached: "Not reached",
  skipped: "Skipped",
};
export const evalStatusWord = (e) => STATUS_WORDS[evalStatusOf(e)] ?? "—";

/**
 * Pass / fail / error counts of a span subtree (recursive), for the root's
 * "1 of 2 passed" roll-up, read like the Evals tab's summary. A verdict that
 * never ran (skipped, N/A, not reached) is neither and stays out of the
 * count, so 2 failures beside 4 checks never reached read `0/2`, not `0/6`;
 * an errored eval counts and is never a pass.
 * @returns {{pass: number, fail: number, error: number, total: number}}
 */
export function collectSubtreeEvals(entry) {
  const own = countEvalStatuses(getOwnEvalScores(entry));
  let { pass, fail, error } = own;
  (entry?.children ?? []).forEach((child) => {
    const sub = collectSubtreeEvals(child);
    pass += sub.pass;
    fail += sub.fail;
    error += sub.error;
  });
  return { pass, fail, error, total: pass + fail + error };
}
