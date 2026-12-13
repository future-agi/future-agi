import { budgetsEnabled, isDialogEntry, ORG_DIALOG_KEYS } from "./budgetLevels";

export const ALERT_PERCENT_ERROR = "Enter a percentage above 0 and up to 100";

export function isAlertPercent(value) {
  const percent = Number(value);
  return percent > 0 && percent <= 100;
}

export function percentFromFraction(fraction) {
  return fraction ? String(Number((fraction * 100).toPrecision(12))) : "";
}

// Only the legacy org editor accepts a blank threshold (use the 80% default).
export function isOrgAlertEntryValid({ value, badInput }) {
  return !badInput && (value === "" || isAlertPercent(value));
}

export function orgBudgetAlert(budgets, entry) {
  const enabled = budgetsEnabled(budgets);
  const dialogOrgBudget = ORG_DIALOG_KEYS.some((key) =>
    isDialogEntry(budgets[key]),
  );
  const fraction = Number(budgets.warn_threshold ?? budgets.warnThreshold) || 0;
  // Invalid text stays separate from the draft. Keep valid text as typed only
  // while it still matches the draft (e.g. across tabs, but not after a rebase).
  const invalidEntry = entry != null && !isOrgAlertEntryValid(entry);
  const shown =
    entry && (invalidEntry || Number(entry.value) / 100 === fraction)
      ? entry
      : { value: percentFromFraction(fraction) };
  const valid = isOrgAlertEntryValid(shown);
  const showLegacyAlert = enabled && !dialogOrgBudget;
  return {
    enabled,
    dialogOrgBudget,
    showLegacyAlert,
    percent: shown.value,
    valid,
    invalidEntry,
    blocksSave: invalidEntry || (showLegacyAlert && !valid),
  };
}
