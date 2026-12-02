// Helpers shared by the Budgets dialog and the Budget Config tab for the
// org-wide warning thresholds and the gateway's hard limit.

// The gateway uses at most this many warning thresholds per organization.
export const MAX_ALERT_THRESHOLDS = 5;

const isObject = (value) =>
  value !== null && typeof value === "object" && !Array.isArray(value);

const hasKey = (obj, key) => Object.prototype.hasOwnProperty.call(obj, key);

// A warning threshold (fraction of the limit) as a percentage, or null when
// it is not strictly between 0 and 100. Four decimal places are kept, so a
// threshold such as 99.5% set through the API survives a dialog save.
export function percentFromFraction(fraction) {
  if (fraction === null || fraction === undefined || fraction === "") {
    return null;
  }
  const n = Number(fraction);
  if (!Number.isFinite(n)) return null;
  const percent = Math.round(n * 1e6) / 1e4;
  return percent > 0 && percent < 100 ? percent : null;
}

// The org-wide warning thresholds (warn_threshold and warn_thresholds) as
// ascending percentages without repeats; empty when none is set.
export function orgAlertPercents(warnThreshold, warnThresholds) {
  const fractions = [
    warnThreshold,
    ...(Array.isArray(warnThresholds) ? warnThresholds : []),
  ];
  const unique = new Set(
    fractions.map(percentFromFraction).filter((p) => p !== null),
  );
  return Array.from(unique).sort((a, b) => a - b);
}

function budgetAction(entry) {
  if (!isObject(entry)) return null;
  const action =
    entry.action ||
    entry.action_mode ||
    entry.actionMode ||
    entry.on_exceed ||
    entry.onExceed;
  return typeof action === "string" && action ? action.toLowerCase() : null;
}

function applyAction(result, entry) {
  const action = budgetAction(entry);
  if (!action) return false;
  result.action = action;
  result.hard_limit = action === "block";
  return true;
}

// Whether the gateway would get hard_limit true, so block requests, for these
// stored budgets. Mirrors the server's conversion of stored budgets into the
// gateway config (config_push._transform_budgets), including which entry's
// action wins.
export function gatewayHardLimit(budgets) {
  if (!isObject(budgets)) return false;
  const result = { ...budgets };

  const flatOrg = result.org_limit;
  if (isObject(flatOrg)) {
    if (
      !applyAction(result, flatOrg) &&
      hasKey(flatOrg, "hard") &&
      !hasKey(result, "hard_limit")
    ) {
      result.hard_limit = Boolean(flatOrg.hard);
    }
  }

  const flatHard = result.hard_limit;
  if (isObject(flatHard)) {
    if (!applyAction(result, flatHard) && hasKey(flatHard, "hard")) {
      result.hard_limit = Boolean(flatHard.hard);
    }
  }

  const orgKey = ["organization", "org"].find((key) => isObject(result[key]));
  if (orgKey) {
    const entry = result[orgKey];
    if (
      !applyAction(result, entry) &&
      hasKey(entry, "hard") &&
      !hasKey(result, "hard_limit")
    ) {
      result.hard_limit = Boolean(entry.hard);
    }
  }

  const topAction = budgetAction(result);
  if (topAction) result.hard_limit = topAction === "block";
  return result.hard_limit === true;
}
