import { useQuery } from "@tanstack/react-query";

// What a run of an automation rule did not deliver. A run answers 200 and
// counts these beside `added` (evaluate_action_rule and evaluate_dataset_rule
// in futureagi/model_hub/services): a webhook or tag rule sends `failed`, plus
// `deferred` when items wait for a later run; a dataset rule adds fewer rows
// than it sampled when the dataset refuses some. A queue rule sends neither.

const counted = (count, one, many) =>
  `${count.toLocaleString("en-US")} ${count === 1 ? one : many}`;

/**
 * The run's undelivered items in words: `{ short, message, variant }`, or null
 * when nothing failed and nothing waits.
 */
export function ruleRunProblem(result, rule) {
  const added = result?.added ?? 0;
  const failed = result?.failed ?? 0;
  const waiting = result?.deferred ?? 0;
  const leftOut =
    rule?.destination === "dataset"
      ? Math.max(0, (result?.sampled ?? added) - added)
      : 0;
  const short = [];
  const message = [];
  if (failed > 0) {
    const words =
      rule?.destination === "webhook"
        ? `${counted(failed, "delivery", "deliveries")} failed`
        : `${counted(failed, "item", "items")} failed`;
    short.push(words);
    message.push(
      rule?.destination === "webhook"
        ? `${words}. Check that the webhook address answers; the next run tries again.`
        : `${words}; the next run tries again.`,
    );
  }
  if (leftOut > 0) {
    const words = `${counted(leftOut, "row", "rows")} left out`;
    short.push(words);
    message.push(`${words}: the values do not fit the dataset.`);
  }
  if (waiting > 0) {
    short.push(`${waiting.toLocaleString("en-US")} waiting`);
    // A run also stops after some minutes, so only name the hourly limit when
    // the counts show it is used up.
    const limit = Number(rule?.action_config?.rate_limit_per_hour);
    const sent = added + failed;
    const atLimit = limit > 0 && (sent === 0 || sent >= limit);
    message.push(
      `${counted(waiting, "item waits", "items wait")} for a later run${
        atLimit
          ? `: the limit of ${counted(limit, "delivery", "deliveries")} an hour is reached`
          : ""
      }.`,
    );
  }
  if (!message.length) return null;
  return {
    short: short.join(", "),
    message: message.join(" "),
    variant: failed > 0 || leftOut > 0 ? "warning" : "info",
  };
}

const problemKey = (ruleId) => ["automation-rule-run-problem", ruleId];

/**
 * Keeps what the last Run now of a rule did not deliver, for its row in the
 * list: the server stores the time of a run, not these counts. Null clears it.
 */
export const rememberRuleRun = (client, ruleId, problem) =>
  client.setQueryData(problemKey(ruleId), problem);

/** The problem of the last Run now from this page, or null. */
export const useRuleRunProblem = (ruleId) =>
  useQuery({
    queryKey: problemKey(ruleId),
    queryFn: () => null,
    enabled: false,
  }).data ?? null;
