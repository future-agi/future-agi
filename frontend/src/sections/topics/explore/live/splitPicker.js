import {
  SYSTEM_DIMS,
  splitBadge,
  splitEligibility,
  toSplitProperty,
} from "../api/splitApi";

// What Split by's picker lists: the filter's property catalog, split into
// the properties a split can use and the ones it can't (with the reason),
// plus the System keys the server splits by that a catalog may not list.

// The server's own split keys, named as Split by shows them. User is left
// out: the catalog lists it, and a per-user split is rarely readable.
const SERVER_DIMS = {
  model: "Model",
  provider: "Provider",
  prompt_version: "Prompt Version",
  service_version: "Service version",
  environment: "Environment",
  tool_name: "Tool",
};
const FALLBACK_REASON = "Can’t be split";

const eligible = (property) => splitEligibility(property).eligible;

/**
 * `{usable, unavailable, eligible, toSplit}` for a catalog: the properties
 * a split can use, with the server's System keys the catalog lacks placed
 * after its own System fields; the ones it can't, as `{property, reason}`;
 * the rule; and a picked property as the split it starts (null when it
 * can't split).
 */
export function splitPickerProperties(catalog) {
  const listed = [...(catalog ?? [])];
  const ids = new Set(listed.map((property) => property.id));
  const wanted = (key) => SERVER_DIMS[key] && !ids.has(key);
  const extra = SYSTEM_DIMS.filter(wanted).map((key) => ({
    id: key,
    name: SERVER_DIMS[key],
    category: "system",
    type: "string",
  }));
  const lastSystem = listed.reduce(
    (last, property, index) => (property.category === "system" ? index : last),
    -1,
  );
  listed.splice(lastSystem + 1, 0, ...extra);
  return {
    usable: listed.filter(eligible),
    unavailable: listed
      .filter((property) => !eligible(property))
      .map((property) => ({
        property,
        reason: splitEligibility(property).reason || FALLBACK_REASON,
      })),
    eligible,
    toSplit: (property) =>
      eligible(property) ? toSplitProperty(property) : null,
  };
}

/**
 * A suggestion (E15) as the split it starts. Attribute keys read raw on the
 * trigger and the view's title, as the picker lists them; System fields by
 * their name.
 */
export function suggestionProperty(item) {
  const type = item?.type === "system" ? "system" : "attribute";
  const raw = String(item?.value_type ?? "string").toLowerCase();
  let valueType = "string";
  if (raw === "number") valueType = "number";
  else if (raw === "bool" || raw === "boolean") valueType = "bool";
  const key = String(item.key);
  return {
    key,
    type,
    value_type: valueType,
    label: type === "attribute" ? key : String(item.label || key),
  };
}

/**
 * A suggestion as a picker row: its name, its biggest gap as a chip (the
 * first one tinted, it explains most) and the sentence behind it.
 */
export function splitSuggestionOption(item, index, onSelect) {
  const top = item.top ?? index === 0;
  return {
    id: String(item.key),
    label: String(item.label || item.key),
    chip: item.gap_label || null,
    chipLabel: item.gap_label ? `Biggest gap ${item.gap_label}` : undefined,
    top,
    tip: [top && "Explains most", item.why].filter(Boolean).join(" · "),
    onSelect,
  };
}

/** The trigger's tooltip: the full key, its name when it differs, and kind. */
export function splitTriggerTip(value) {
  const named =
    value.label && value.label !== value.key ? ` (${value.label})` : "";
  return `${value.key}${named} · ${splitBadge(value)}`;
}
