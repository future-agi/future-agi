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
// System fields the topics' server keeps per unit and can split by: its own
// keys and the names the catalog gives some of them. Any other System
// field (Trace Name, Tag, Service Name, Input) has no value on a topic's
// units, so a split by it would always come back empty.
const SERVER_SPLITS = new Set([
  ...Object.keys(SERVER_DIMS),
  "tool.name",
  "gen_ai.tool.name",
  "llm.prompt_template.version",
]);
const PER_USER = new Set(["user", "user_id", "user.id"]);
const NOT_KEPT = "Not kept with topics: can’t be split";
const PER_USER_REASON = "Per-user ID: can’t be split";
const lowerCategory = (property) =>
  String(property?.category ?? "").toLowerCase();

function topicsReason(property) {
  if (lowerCategory(property) !== "system") return null;
  const key = String(property.id ?? property.key ?? "").toLowerCase();
  if (PER_USER.has(key)) return PER_USER_REASON;
  return SERVER_SPLITS.has(key) ? null : NOT_KEPT;
}

// The most attribute keys the server lists from the topics' own units
// (split.py ATTRIBUTE_KEYS_MAX). A list this long may leave keys out, so a
// key missing from it says nothing.
export const RECORDED_KEYS_MAX = 100;
export const NO_VALUES_REASON = "No values recorded: can’t be split";

/**
 * The attribute keys the scope's topics hold values for (E15's
 * `attributes`), or null when that list is unread, failed or may be cut
 * short: then no attribute is ruled out for having no values. The server
 * reads the keys from the scope's newest units, a split from many more, so
 * only a list it marks whole (`attributes_whole`: read from every unit, not
 * cut at its cap) can say a key holds no value.
 */
export function recordedAttributeKeys(suggestions) {
  if (!suggestions || suggestions.isError) return null;
  if (suggestions.data?.attributes_whole !== true) return null;
  const attributes = suggestions.data?.attributes;
  // None listed reads the same as a list not kept (a cached answer, a
  // filter that matches nothing): it rules nothing out.
  if (
    !Array.isArray(attributes) ||
    attributes.length === 0 ||
    attributes.length >= RECORDED_KEYS_MAX
  )
    return null;
  return new Set(
    attributes.filter((item) => item?.key).map((item) => String(item.key)),
  );
}

// Keys the server never lists among the topics' attributes though they may
// hold values (split.py attribute_keys): its own System split keys, the
// ones it never groups by, and annotations.
const NEVER_LISTED = new Set([
  "model",
  "provider",
  "prompt_version",
  "service_version",
  "environment",
  "user_id",
  "tool_name",
  "status",
  "error_rate",
]);

// An attribute the topics' units never hold: a split by it would always
// answer "No values recorded", so it is listed as one that can't split.
function emptyReason(property, recorded) {
  if (!recorded || lowerCategory(property) !== "attribute") return null;
  const key = String(property.id ?? property.key ?? "");
  if (!key || NEVER_LISTED.has(key) || key.startsWith("annotation."))
    return null;
  return recorded.has(key) ? null : NO_VALUES_REASON;
}

// A property's name as the picker compares names: "User Id Type" and
// "user_id_type" are one.
const nameKey = (property) =>
  String(property.name ?? property.id ?? "")
    .toLowerCase()
    .replace(/[\s_.-]+/g, " ")
    .trim();

// One row per name in each category: the catalog lists some System fields
// twice (from traces and from spans), and "User ID Type" as "User Id Type".
function distinctByName(properties) {
  const seen = new Set();
  return properties.filter((property) => {
    const key = `${lowerCategory(property)}:${nameKey(property)}`;
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

/**
 * `{usable, unavailable, eligible, toSplit}` for a catalog: the properties
 * a split can use, with the server's System keys the catalog lacks placed
 * after its own System fields; the ones it can't, as `{property, reason}`;
 * the rule; and a picked property as the split it starts (null when it
 * can't split). `recorded` (`recordedAttributeKeys`) moves the attributes
 * the topics hold no values for among the ones that can't split.
 */
export function splitPickerProperties(catalog, recorded = null) {
  const eligible = (property) =>
    splitEligibility(property).eligible &&
    !topicsReason(property) &&
    !emptyReason(property, recorded);
  const found = distinctByName([...(catalog ?? [])]);
  const ids = new Set(found.map((property) => property.id));
  const wanted = (key) => SERVER_DIMS[key] && !ids.has(key);
  // A server key the catalog lists under another key with the same name
  // ("Environment" as environment_name) is listed once: the catalog's when
  // a split can use it, else the server's, which always can.
  const systemByName = new Map();
  found.forEach((property) => {
    if (lowerCategory(property) === "system")
      systemByName.set(nameKey(property), property);
  });
  const servers = SYSTEM_DIMS.filter(wanted).map((key) => ({
    id: key,
    name: SERVER_DIMS[key],
    category: "system",
    type: "string",
  }));
  const extra = servers.filter((property) => {
    const same = systemByName.get(nameKey(property));
    return !same || !eligible(same);
  });
  const replaced = new Set(
    extra.map((property) => systemByName.get(nameKey(property))),
  );
  const listed = found.filter((property) => !replaced.has(property));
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
        reason:
          splitEligibility(property).reason ||
          topicsReason(property) ||
          emptyReason(property, recorded) ||
          FALLBACK_REASON,
      })),
    eligible,
    toSplit: (property) =>
      eligible(property) ? toSplitProperty(property) : null,
  };
}

const PICKER_TYPES = { number: "number", bool: "boolean" };

/**
 * The attributes the topics' own units hold (E15's `attributes`) as picker
 * properties, for the keys the catalog doesn't list: the picker's
 * Attributes lists them even where the property catalog holds none, and a
 * search finds them as it finds the catalog's.
 */
export function topicAttributeProperties(result, catalog = []) {
  const listed = new Set(
    (catalog ?? []).map((property) => String(property.id ?? property.key)),
  );
  return (result?.attributes ?? [])
    .filter((item) => item?.key && !listed.has(String(item.key)))
    .map((item) => ({
      id: String(item.key),
      registryId: `custom_attribute:${item.key}`,
      name: String(item.key),
      category: "attribute",
      rawCategory: "custom_attribute",
      type: PICKER_TYPES[item.value_type] ?? "string",
      apiColType: "SPAN_ATTRIBUTE",
      // Kept beside a category's catalog page, as the picker's own
      // fields are.
      catalogSearchFallback: true,
    }));
}

/**
 * A suggestion (E15) as the split it starts. Attribute keys read raw on the
 * trigger and the view's title, as the picker lists them; System fields by
 * their name.
 */
export function suggestionProperty(item, catalog = []) {
  const type = item?.type === "system" ? "system" : "attribute";
  const raw = String(item?.value_type ?? "string").toLowerCase();
  let valueType = "string";
  if (raw === "number") valueType = "number";
  else if (raw === "bool" || raw === "boolean") valueType = "bool";
  const key = String(item.key);
  // Named as the list names the same property ("Prompt Version"), so one
  // key never reads two ways on the trigger.
  const listed = (catalog ?? []).find(
    (property) => String(property.id ?? property.key) === key,
  );
  const named = listed ? toSplitProperty(listed)?.label : null;
  return {
    key,
    type,
    value_type: valueType,
    label: named || (type === "attribute" ? key : String(item.label || key)),
  };
}

/**
 * A suggestion as a picker row: its name, its biggest gap as a chip (the
 * first one tinted, it explains most) and the sentence behind it. Named as
 * the list below names the same property (`catalog`): the catalog's name,
 * else the raw attribute key, never a title-cased key ("Ide").
 */
export function splitSuggestionOption(item, index, onSelect, catalog = []) {
  const top = item.top ?? index === 0;
  return {
    id: String(item.key),
    label: suggestionProperty(item, catalog).label,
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
