const isPlainValue = (value) =>
  ["string", "boolean", "number"].includes(typeof value);

const parsedOrNull = (text) => {
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
};

export const conditionPayload = (condition = {}) => {
  let value = condition.value;
  if (condition.operator === "fail") value = null;
  else if (["gt", "lt"].includes(condition.operator)) {
    value =
      typeof value === "number"
        ? value
        : typeof value === "string" && value.trim() !== ""
          ? Number(value)
          : null;
  } else if (typeof value === "string") {
    // Equality accepts JSON numbers/booleans or literal text. Quoted JSON
    // strings let callers distinguish the string "0" from numeric zero.
    const parsed = parsedOrNull(value);
    if (isPlainValue(parsed)) value = parsed;
  }
  return {
    eval_config_id: condition.eval_config_id,
    operator: condition.operator,
    value,
  };
};

// A saved condition as the form's text fields hold it; saving it unchanged
// sends the same value back. Text that reads as a number or a boolean is
// quoted, so it stays text.
export const conditionToForm = (condition) => {
  if (!condition || typeof condition !== "object") return null;
  const { value } = condition;
  // A fail condition has no visible value field and its wire representation is
  // explicitly null. Preserve that value while hydrating the form so a read
  // remains an exact round trip.
  if (condition.operator === "fail" && (value === null || value === undefined))
    return { ...condition, value: null };
  // A text field shows a number as it is, and a save sends it as it is.
  if (typeof value === "number") return { ...condition };
  let text = "";
  if (typeof value === "string")
    text = isPlainValue(parsedOrNull(value)) ? JSON.stringify(value) : value;
  else if (value !== null && value !== undefined) text = String(value);
  return { ...condition, value: text };
};

// What is missing or wrong in a condition, by field path under `path`.
export const conditionErrors = (
  condition,
  path,
  { evaluationListed, evaluationMessage },
) => {
  const errors = {};
  if (!evaluationListed) errors[`${path}.eval_config_id`] = evaluationMessage;
  const operator = condition?.operator;
  if (!["gt", "lt", "eq", "fail"].includes(operator)) {
    errors[`${path}.operator`] = "Choose a condition operator.";
  }
  const { value } = conditionPayload(condition || {});
  if (["gt", "lt"].includes(operator) && !Number.isFinite(value)) {
    errors[`${path}.value`] = "Enter a finite numeric threshold.";
  }
  if (
    operator === "eq" &&
    (!isPlainValue(value) ||
      value === "" ||
      (typeof value === "number" && !Number.isFinite(value)))
  ) {
    errors[`${path}.value`] = "Enter text, a boolean or a finite number.";
  }
  return errors;
};

// The server keeps a saved webhook URL write-only: reads say only whether one
// is set (webhook_saved here), so the form holds a URL only when the user
// typed a new one.
export const keepsSavedWebhook = (data) =>
  Boolean(data.webhook_saved && !data.webhook_clear);

// Both transformed create submissions and raw edit form state use this wire
// shape. `copy` marks a create from an existing task (Duplicate): the saved
// URL is not readable, so a copy carries a webhook only when one is typed.
export const webhookPayload = (data, { copy = false } = {}) => {
  // Results of session tasks are not sent, and the server takes no webhook on
  // one; what was typed for another row type is not sent with it.
  if (data.rowType === "sessions") return {};
  // A webhook the task never had is omitted so create/duplicate/update
  // payloads keep their shape; clearing a saved webhook sends the clear below.
  const conditionTouched = Object.values(data.webhook_condition || {}).some(
    (v) => v !== undefined && v !== null && String(v).trim() !== "",
  );
  const url = (data.webhook_url || "").trim();
  if (url) {
    return {
      webhook_url: url,
      webhook_condition: conditionPayload(data.webhook_condition || {}),
    };
  }
  if (keepsSavedWebhook(data)) {
    // Omitting webhook_url keeps the saved URL; the rule is still editable.
    if (copy || !conditionTouched) return {};
    return { webhook_condition: conditionPayload(data.webhook_condition) };
  }
  if (copy) return {};
  // Clear only a webhook the task had (or a rule the user is editing);
  // otherwise the empty input is the untouched default.
  if (!conditionTouched && !data.webhook_saved) return {};
  return { webhook_url: "", webhook_condition: null };
};

// After a successful save the saved URL is write-only again: drop the typed
// URL and the Replace/Clear choice so the form shows the saved state. A save
// that sent webhook_url also sets whether one is saved; otherwise it is kept.
export const settleWebhookAfterSave = (setValue, payload = {}) => {
  const options = { shouldDirty: true };
  if (Object.prototype.hasOwnProperty.call(payload, "webhook_url")) {
    setValue("webhook_saved", Boolean(payload.webhook_url), options);
    if (!payload.webhook_url) setValue("webhook_condition", null, options);
  }
  setValue("webhook_url", null, options);
  setValue("webhook_replace", false, options);
  setValue("webhook_clear", false, options);
};

export const webhookErrors = (data) => {
  if (data.rowType === "sessions") return {};
  const typed = Boolean(data.webhook_url?.trim());
  // A saved webhook keeps its rule, so the rule is checked without a URL.
  if (!typed && !keepsSavedWebhook(data)) return {};
  const errors = {};
  if (typed) {
    try {
      const url = new URL(data.webhook_url.trim());
      if (
        // The server delivers over HTTPS only.
        url.protocol !== "https:" ||
        url.username ||
        url.password ||
        url.hash
      )
        throw new Error();
    } catch {
      errors.webhook_url =
        "Enter a public address that starts with https://, without a user name.";
    }
  }
  const condition = data.webhook_condition;
  return {
    ...errors,
    ...conditionErrors(condition, "webhook_condition", {
      evaluationListed: Boolean(
        condition?.eval_config_id &&
          (data.evalsDetails || []).some(
            (item) => (item?.id ?? item) === condition.eval_config_id,
          ),
      ),
      evaluationMessage: "Choose an evaluation on this task.",
    }),
  };
};
