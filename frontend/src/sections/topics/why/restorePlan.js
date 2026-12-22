import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import {
  changeOf,
  comparisonFor,
  formatValue,
  metricLabel,
  unitOf,
} from "./whyApi";

// What Restore would do, read from the explanation for its drawer: who may
// restore, the row of the number it was asked about and the other topics
// the change reached. Kept apart from the drawer so the drawer's file holds
// only its component.

const isText = (value) => typeof value === "string" && value.trim() !== "";
const isNumber = (value) => typeof value === "number" && Number.isFinite(value);

/**
 * Whether this person's workspace role may change prompts, as Prompts
 * decides it (PROMPTS.UPDATE). A role not known yet holds nothing back:
 * the server has the last word.
 */
export function useCanEditPrompts() {
  const { role } = useSafeAuthContext();
  if (!role) return true;
  return Boolean(RolePermission.PROMPTS[PERMISSIONS.UPDATE][role]);
}

/**
 * The drawer's one "After restoring" row, `{ name, text }`: the number by
 * its topic or its name, now and as the sessions without the change held
 * it, "61% → ~91%". Null with no level without the change.
 */
export function restoreRow(explanation) {
  const result = explanation?.result;
  const without = comparisonFor(result, result?.cause_event_id)?.withoutValue;
  if (!isNumber(without)) return null;
  const unit = unitOf(result);
  const after = changeOf(result)?.after;
  const metric = explanation?.request?.metric ?? {};
  const topic = metric.type === "topic_measure" && isText(metric.name);
  const name = topic ? metric.name : metricLabel(explanation) || "This number";
  const estimate = `~${formatValue(without, unit)}`;
  return {
    name: `${name.charAt(0).toUpperCase()}${name.slice(1)}`,
    text: isNumber(after)
      ? `${formatValue(after, unit)} → ${estimate}`
      : estimate,
  };
}

// A move under this many points reads as no change, as the design rounds it.
const NO_CHANGE_POINTS = 0.5;
const points = (value) => {
  const size = Math.abs(value).toFixed(1).replace(/\.0$/, "");
  return `${value < 0 ? "↓" : "↑"}${size}`;
};

/**
 * The other topics the cause reached, as Restore would move them, from the
 * snapshot's comparison of the cause (`elsewhere`): `{ rows, net }`. Each
 * row is `{ name, chip, worse, tip }`, its chip the move in points ("↑1.3")
 * or null for no change; `net` names where this topic goes back to and the
 * largest move elsewhere ("Refund status back near 92%, Order status ↑1.3").
 * Null with no other topic. `verb` names the action in each tip
 * ("restoring", or "rolling back" for a release).
 */
export function restoreElsewhere(explanation, { verb = "restoring" } = {}) {
  const result = explanation?.result;
  const found = result?.comparisons?.[result?.cause_event_id]?.elsewhere;
  if (!Array.isArray(found) || !found.length) return null;
  const higherIsBetter = explanation?.request?.metric?.higher_is_better;
  const rows = found
    .filter((row) => isText(row?.name) && isNumber(row?.change))
    .map((row) => {
      const moved = Math.abs(row.change) >= NO_CHANGE_POINTS;
      const fell = row.change < 0;
      let worse = null;
      if (moved && typeof higherIsBetter === "boolean") {
        worse = fell === higherIsBetter;
      }
      return {
        name: row.name,
        chip: moved ? points(row.change) : null,
        worse,
        tip: moved
          ? `${row.change > 0 ? "+" : "−"}${Math.abs(row.change).toFixed(1)} points after ${verb}`
          : "No change",
      };
    });
  if (!rows.length) return null;
  const own = restoreRow(explanation);
  const without = comparisonFor(result, result?.cause_event_id)?.withoutValue;
  const top = rows.find((row) => row.chip);
  const back = own
    ? `${own.name} back near ${formatValue(without, unitOf(result))}`
    : "";
  const net = [back, top ? `${top.name} ${top.chip}` : ""]
    .filter(Boolean)
    .join(", ");
  return { rows, net };
}
