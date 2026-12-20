import { ACCESS } from "./catalogRows";
import { MANAGED_MODE_LABEL, OWN_KEY_LABEL } from "../utils/providerLabel";

// A model's access as one status pill (tone and label), the same on the
// model page and on the catalog's stacked cards: it carries "· off" when
// Future AGI credits are off and a muted tone when the model can't be called
// or its provider access is not verified.
export function accessChip(row, unverified = false) {
  const managed = row.access === ACCESS.MANAGED || row.access === ACCESS.BOTH;
  if (row.access === ACCESS.NONE) {
    return {
      tone: "neutral",
      label: unverified ? "Provider access not verified" : "Not callable",
    };
  }
  if (row.access === ACCESS.UNKNOWN) {
    return { tone: "neutral", label: row.accessLabel };
  }
  if (
    managed &&
    !row.managedOn &&
    !row.ownRoutes.some((r) => r.pushed !== false)
  ) {
    return { tone: "warning", label: `${MANAGED_MODE_LABEL} · off` };
  }
  if (managed && !row.managedOn) {
    return {
      tone: "healthy",
      label: `${OWN_KEY_LABEL} · ${MANAGED_MODE_LABEL} off`,
    };
  }
  return { tone: "healthy", label: row.accessLabel };
}
