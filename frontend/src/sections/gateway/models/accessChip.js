import { ACCESS, ACCESS_LABELS } from "./catalogRows";

// A model's access as one status pill (tone and label), the same on the
// model page and on the catalog's stacked cards: neutral when the model
// requires an API key, is retired, is not synced, or its provider access is
// not verified; healthy when callable via credits or own key.
export function accessChip(row, unverified = false) {
  if (row.access === ACCESS.NONE) {
    return {
      tone: "neutral",
      label: unverified
        ? "Provider access not verified"
        : row.accessLabel || ACCESS_LABELS[ACCESS.NONE],
    };
  }
  if (row.access === ACCESS.UNKNOWN) {
    return { tone: "neutral", label: row.accessLabel };
  }
  return { tone: "healthy", label: row.accessLabel };
}
