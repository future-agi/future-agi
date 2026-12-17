// Notification filters (TH-15429): which gateway requests a webhook, an email
// alert or an alert rule hears about. The server keeps the same shape
// (futureagi/agentcc/services/notification_filters.py and the gateway's
// AlertRuleFilter): api_keys, metadata and status_classes, each optional.
// An empty part matches every request; a request must match every part that
// is set, and any one value within a part. Matching is exact and
// case-sensitive.
//
// api_keys holds gateway key ids (gatewayKeyId): the id the gateway has when
// it evaluates an alert rule and the one request logs carry, so it means the
// same key everywhere. The picker stores ids and shows names. A name saved
// before still matches, but names are not unique and break on a rename.

export const STATUS_CLASSES = [
  {
    value: "4xx",
    label: "4xx",
    description: "The gateway refused the request (bad input, key or limit).",
  },
  {
    value: "5xx",
    label: "5xx",
    description: "The gateway failed while serving the request.",
  },
  {
    value: "provider",
    label: "Provider",
    description:
      "The provider returned an error, or answered badly or not at all.",
  },
];

// The metadata keys the request logs already filter by (TH-8004).
export const NAMED_METADATA_KEYS = ["application", "service"];

function cleanList(values) {
  if (!Array.isArray(values)) return [];
  const out = [];
  values.forEach((value) => {
    const text = typeof value === "string" ? value.trim() : "";
    if (text && !out.includes(text)) out.push(text);
  });
  return out;
}

// The filter as it is sent: values trimmed and de-duplicated, empty parts
// dropped. {} matches every request.
export function cleanFilters(filters) {
  const out = {};
  if (!filters || typeof filters !== "object") return out;
  const apiKeys = cleanList(filters.api_keys);
  if (apiKeys.length) out.api_keys = apiKeys;
  const metadata = {};
  Object.entries(filters.metadata || {}).forEach(([key, values]) => {
    const name = String(key || "").trim();
    const list = cleanList(values);
    if (name && list.length) metadata[name] = list;
  });
  if (Object.keys(metadata).length) out.metadata = metadata;
  const classes = cleanList(filters.status_classes).filter((value) =>
    STATUS_CLASSES.some((c) => c.value === value),
  );
  if (classes.length) out.status_classes = classes;
  return out;
}

export function hasFilters(filters) {
  return Object.keys(cleanFilters(filters)).length > 0;
}

// The keys the picker offers, as { id, name }: the gateway key id it stores
// and the name it shows. Keys with no gateway key id cannot be matched.
export function keyChoices(keys) {
  const seen = new Set();
  const out = [];
  (Array.isArray(keys) ? keys : []).forEach((key) => {
    const id = key?.gatewayKeyId ?? key?.gateway_key_id;
    if (typeof id !== "string" || !id || seen.has(id)) return;
    seen.add(id);
    out.push({ id, name: key?.name || id });
  });
  return out.sort(
    (a, b) => a.name.localeCompare(b.name) || a.id.localeCompare(b.id),
  );
}

// How a stored api_keys value reads: the key's name for a known gateway key
// id; a name saved before ids, or an unknown id, as it is.
export function keyLabeler(choices) {
  const names = new Map((choices || []).map((c) => [c.id, c.name]));
  return (value) => names.get(value) ?? value;
}

// The value to store for text typed into the key field: a known gateway key
// id as it is; the name of exactly one key as that key's id; anything else as
// typed (an id this console does not list).
export function keyValueFor(choices, typed) {
  const text = typeof typed === "string" ? typed.trim() : "";
  if (!text) return "";
  if ((choices || []).some((c) => c.id === text)) return text;
  const named = (choices || []).filter((c) => c.name === text);
  return named.length === 1 ? named[0].id : text;
}

// One line naming what a filter routes, for a list row: "Keys checkout-prod ·
// application checkout · Status 5xx". "" for no filter. keyLabel turns a
// stored key id into the name to show.
export function describeFilters(filters, keyLabel = (value) => value) {
  const f = cleanFilters(filters);
  const parts = [];
  if (f.api_keys) parts.push(`Keys ${f.api_keys.map(keyLabel).join(", ")}`);
  Object.entries(f.metadata || {}).forEach(([key, values]) => {
    parts.push(`${key} ${values.join(", ")}`);
  });
  if (f.status_classes) {
    const labels = f.status_classes.map(
      (value) => STATUS_CLASSES.find((c) => c.value === value)?.label ?? value,
    );
    parts.push(`Status ${labels.join(", ")}`);
  }
  return parts.join(" · ");
}

// The free-form metadata rows of the editor: every metadata key the filter
// names other than application and service.
export function otherMetadataRows(filters) {
  return Object.entries(filters?.metadata || {})
    .filter(([key]) => !NAMED_METADATA_KEYS.includes(key))
    .map(([key, values]) => ({ key, values: values || [] }));
}
