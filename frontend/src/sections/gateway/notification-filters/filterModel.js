// Notification filters (TH-15429): which gateway requests a webhook, an email
// alert or an alert rule hears about. The server keeps the same shape
// (futureagi/agentcc/services/notification_filters.py and the gateway's
// AlertRuleFilter): api_keys, metadata and status_classes, each optional.
// An empty part matches every request; a request must match every part that
// is set, and any one value within a part.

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

// One line naming what a filter routes, for a list row: "Keys checkout-prod ·
// application checkout · Status 5xx". "" for no filter.
export function describeFilters(filters) {
  const f = cleanFilters(filters);
  const parts = [];
  if (f.api_keys) parts.push(`Keys ${f.api_keys.join(", ")}`);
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
