import { conditionErrors, conditionPayload } from "./task_webhook";

export const hasText = (v) =>
  v !== undefined && v !== null && String(v).trim() !== "";

export const hasRuleValue = (rule) =>
  Boolean(
    rule && typeof rule === "object" && Object.values(rule).some(hasText),
  );

// A field the task never had (null, or an untouched empty condition) is
// omitted, so existing create/duplicate/update payloads keep their shape. A
// field the user cleared ("" or a condition without a task ID) sends null.
export const executionPayload = (data) => {
  const rule = data.run_condition;
  const limit = data.weekly_spend_limit_usd;
  // Every field of a saved condition emptied by hand clears it too.
  const ruleTouched = hasRuleValue(rule) || Boolean(data.run_condition_saved);
  return {
    // The server takes no condition on a session task; a rule left from
    // another row type is not sent with it.
    ...(ruleTouched && data.rowType !== "sessions"
      ? {
          run_condition: rule?.task_id?.trim()
            ? { ...conditionPayload(rule), task_id: rule.task_id.trim() }
            : null,
        }
      : {}),
    ...(limit === undefined || limit === null
      ? {}
      : {
          // The API's contract writes a decimal as text.
          weekly_spend_limit_usd: hasText(limit) ? String(Number(limit)) : null,
        }),
  };
};

// A refusal of one setting starts with its request field ("run_condition: ...").
// The sentence names what is wrong by itself, so the field name is left out.
export const withoutFieldName = (message) =>
  String(message ?? "").replace(
    /^(run_condition|webhook_url|webhook_condition|weekly_spend_limit_usd|pinned_version): /,
    "",
  );

// What is missing or wrong, by field path. The same rules the server applies,
// so a save is refused here with the field named.
export const executionErrors = (data) => {
  const errors = {};
  const limit = data.weekly_spend_limit_usd;
  if (hasText(limit) && !(Number.isFinite(Number(limit)) && Number(limit) >= 0))
    errors.weekly_spend_limit_usd = "Enter an amount in dollars, 0 or more.";
  const rule = data.run_condition;
  if (data.rowType === "sessions" || !rule?.task_id?.trim?.()) return errors;
  return {
    ...errors,
    ...conditionErrors(rule, "run_condition", {
      evaluationListed: Boolean(rule.eval_config_id),
      evaluationMessage: "Choose an evaluation of that task.",
    }),
  };
};
