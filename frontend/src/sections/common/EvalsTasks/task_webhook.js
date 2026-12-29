const conditionPayload = (condition = {}) => {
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
    try {
      value = JSON.parse(value);
    } catch {
      /* Keep literal text. */
    }
  }
  return {
    eval_config_id: condition.eval_config_id,
    operator: condition.operator,
    value,
  };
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
  }
  setValue("webhook_url", null, options);
  setValue("webhook_replace", false, options);
  setValue("webhook_clear", false, options);
};

export const webhookErrors = (data) => {
  const typed = Boolean(data.webhook_url?.trim());
  // A saved webhook keeps its rule, so the rule is checked without a URL.
  if (!typed && !keepsSavedWebhook(data)) return {};
  const errors = {};
  if (typed) {
    try {
      const url = new URL(data.webhook_url);
      if (
        !["http:", "https:"].includes(url.protocol) ||
        url.username ||
        url.password ||
        url.hash
      )
        throw new Error();
    } catch {
      errors.webhook_url = "Enter a public HTTP(S) webhook URL.";
    }
  }
  const condition = data.webhook_condition;
  if (
    !condition?.eval_config_id ||
    !data.evalsDetails
      ?.map((item) => item?.id ?? item)
      .includes(condition.eval_config_id)
  ) {
    errors["webhook_condition.eval_config_id"] =
      "Choose an evaluation on this task.";
  }
  if (!["gt", "lt", "eq", "fail"].includes(condition?.operator)) {
    errors["webhook_condition.operator"] = "Choose a condition operator.";
  }
  const value = conditionPayload(condition || {}).value;
  if (
    ["gt", "lt"].includes(condition?.operator) &&
    (typeof value !== "number" || !Number.isFinite(value))
  ) {
    errors["webhook_condition.value"] = "Enter a finite numeric threshold.";
  }
  if (
    condition?.operator === "eq" &&
    (!["string", "boolean", "number"].includes(typeof value) ||
      (typeof value === "number" && !Number.isFinite(value)))
  ) {
    errors["webhook_condition.value"] =
      "Enter text, a boolean or a finite number.";
  }
  return errors;
};
