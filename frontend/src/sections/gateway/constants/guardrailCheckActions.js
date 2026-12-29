// The actions the gateway takes for an organization's guardrail check: every
// check blocks, warns or logs. On dev's gateway, `mask` is mapped to log-only
// and forwards the original text without redacting, so Mask is NOT offered as
// a selectable action until the gateway implements active masking.
const CHECK_ACTIONS = ["block", "warn", "log"];
const MASKING_CHECK_ACTIONS = ["block", "warn", "mask", "log"];

// No check on dev currently performs active masking via `action: "mask"`.
const MASKING_CHECKS = new Set();

// A section stored as rules names some checks by their rule names.
const RULE_NAME_TO_CHECK = {
  "pii-detector": "pii-detection",
  "secrets-detector": "secret-detection",
  "injection-detector": "prompt-injection",
};

export const checkTypeOf = (name) => RULE_NAME_TO_CHECK[name] || name;

export const canMask = (name) => MASKING_CHECKS.has(checkTypeOf(name));

// The actions a dialog offers for the check named name.
export const actionsForCheck = (name) =>
  canMask(name) ? MASKING_CHECK_ACTIONS : CHECK_ACTIONS;

export const MASK_ACTION_HELP =
  "On this gateway, Mask only logs matches and does not redact content.";

// The options a dialog lists for a check whose stored action is current: the
// actions the check takes, and the stored action too when it is not one of
// them (mask on a check that cannot rewrite, which an older console offered
// for every check), so the dialog shows it and an unchanged save keeps it.
// Such an action is listed disabled: the gateway runs it as log.
export const actionOptionsFor = (name, current) => {
  const offered = actionsForCheck(name);
  const options = offered.map((value) => ({ value, disabled: false }));
  if (current && !offered.includes(current)) {
    options.push({ value: current, disabled: true });
  }
  return options;
};

export const actionLabel = (value) =>
  value ? value.charAt(0).toUpperCase() + value.slice(1) : value;
