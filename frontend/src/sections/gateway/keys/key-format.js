// How an API key reads in the list and the drawer.

import { localZoneName } from "../utils/timeZone";
import { EVENT_TIME_CELL_STYLE } from "../utils/eventTime";

// The date columns keep each time on one line ("Nov 20, 10:00 AM"); the
// shared style lets it wrap, which doubled the row at 1440.
export const KEY_TIME_COLUMN_MIN_WIDTH = 158;
export const KEY_TIME_CELL_STYLE = {
  ...EVENT_TIME_CELL_STYLE,
  whiteSpace: "nowrap",
  textWrap: "nowrap",
};

// A status this console has no name for, read as words ("on_hold" -> "On hold").
export function sentenceCase(value) {
  const text = String(value ?? "")
    .replace(/[_-]+/g, " ")
    .trim()
    .toLowerCase();
  return text ? text[0].toUpperCase() + text.slice(1) : "";
}

// Status chips on the Observe status chip (GatewayStatusChip tones).
export const KEY_STATUS = {
  active: { tone: "healthy", label: "Active" },
  pending: { tone: "pending", label: "Pending" },
  failed: { tone: "error", label: "Failed" },
  revoked: { tone: "error", label: "Revoked" },
  expired: { tone: "warning", label: "Expired" },
};

export const KEY_STATUS_FILTERS = [
  { value: "", label: "All" },
  { value: "active", label: "Active" },
  { value: "pending", label: "Pending" },
  { value: "failed", label: "Failed" },
  { value: "revoked", label: "Revoked" },
  { value: "expired", label: "Expired" },
];

/**
 * The stored prefix, never the secret: the first and last four characters of
 * the key's random part ("sk-agentcc-4f2a…9c1d"), or, for a key made before
 * the backend stored both ends, how the gateway cut it ("sk-agentcc-4...").
 */
export function keyPrefixLabel(prefix) {
  if (!prefix) return "—";
  return prefix.includes("…") || prefix.endsWith("...")
    ? prefix
    : `${prefix}...`;
}

// A key the gateway synced without a name still needs a label people can
// read and click: "Unnamed key" wherever its name would be.
export const UNNAMED_KEY_LABEL = "Unnamed key";

export function keyDisplayName(key) {
  const name = String(key?.name ?? "").trim();
  return name || UNNAMED_KEY_LABEL;
}

/**
 * The name a control or a confirm uses for the key: its name, or, for an
 * unnamed key, "Unnamed key" and its prefix, so two unnamed keys read apart.
 */
export function keyReferenceName(key) {
  const name = String(key?.name ?? "").trim();
  if (name) return name;
  return key?.keyPrefix
    ? `${UNNAMED_KEY_LABEL} ${keyPrefixLabel(key.keyPrefix)}`
    : UNNAMED_KEY_LABEL;
}

/**
 * Whose key this is, to read: its Owner label, else the person it belongs to
 * (`user_name`). Edit and Rotate send the label only, never this name.
 */
export function keyOwnerName(key) {
  return String(key?.owner ?? "").trim() || String(key?.user_name ?? "").trim();
}

export function accessLabel(list, everything) {
  return list?.length ? list.join(", ") : everything;
}

// A grid cell's short form of the same list: "All" with no limit, else a
// count ("1 provider", "3 models"), so the column stays narrow and whole.
export function accessCount(list, noun) {
  const count = list?.length ?? 0;
  if (!count) return "All";
  return `${count} ${noun}${count === 1 ? "" : "s"}`;
}

// A key past its expires_at is expired even before the API marks it so.
export function effectiveKeyStatus(key) {
  if (!key) return "unknown";
  if (key.status === "revoked" || key.status === "expired") return key.status;
  const expiresAt = key.expiresAt ?? key.expires_at;
  if (expiresAt) {
    const ts = Date.parse(expiresAt);
    if (!Number.isNaN(ts) && ts <= Date.now()) return "expired";
  }
  return key.status || "unknown";
}

// Keys that can still call the gateway come first (active, pending or failed),
// then expired keys, then revoked ones. Each group keeps the order the API
// sent, nothing is left out, and a column sort still reorders the list.
const STATUS_RANK = {
  active: 0,
  pending: 0,
  failed: 0,
  expired: 1,
  revoked: 2,
};

export function liveKeysFirst(keys) {
  const rank = (key) => STATUS_RANK[effectiveKeyStatus(key)] ?? 1;
  return [...keys].sort((a, b) => rank(a) - rank(b));
}

// The order statuses are counted in: the live ones first, as the list sorts.
const STATUS_ORDER = ["active", "pending", "failed", "expired", "revoked"];

// The line above the list: how many keys there are, how many in each status
// the keys have (any other status the API sends is counted too, after these,
// so the parts add up to the total) and the zone the times are in; "1 of 13
// keys" while a filter or search narrows the list.
export function keyCountSummary(keys, shown) {
  const total = keys.length;
  const noun = total === 1 ? "key" : "keys";
  const zone = `times in ${localZoneName()}`;
  if (shown !== total) return `${shown} of ${total} ${noun} · ${zone}`;
  const counts = new Map(STATUS_ORDER.map((status) => [status, 0]));
  keys.forEach((key) => {
    const status = effectiveKeyStatus(key);
    counts.set(status, (counts.get(status) || 0) + 1);
  });
  const byStatus = [...counts]
    .filter(([, count]) => count > 0)
    .map(([status, count]) => `${count} ${status}`);
  return [`${total} ${noun}`, ...byStatus, zone].join(" · ");
}

export function matchesKeySearch(key, query) {
  const q = query.trim().toLowerCase();
  if (!q) return true;
  return [keyDisplayName(key), keyOwnerName(key), key.keyPrefix]
    .filter(Boolean)
    .some((text) => String(text).toLowerCase().includes(q));
}
