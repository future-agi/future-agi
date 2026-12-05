/* eslint-disable no-restricted-syntax -- ds: data colours (user-pickable tag colours) */
/**
 * Shared tag color utilities.
 * Tags can be plain strings (legacy) or objects { name, color }.
 */

export const TAG_COLORS = [
  "#7857FC", // purple
  "#3B82F6", // blue
  "#06B6D4", // cyan
  "#22C55E", // green
  "#F59E0B", // amber
  "#EF4444", // red
  "#EC4899", // pink
  "#94A3B8", // slate
];

/** Deterministic color from tag name via hash. */
export function hashColor(name) {
  let hash = 0;
  for (let i = 0; i < name.length; i++) {
    hash = name.charCodeAt(i) + ((hash << 5) - hash);
  }
  return TAG_COLORS[Math.abs(hash) % TAG_COLORS.length];
}

/** Background for a given hex color with mode-aware opacity. */
export function tagBg(hex, isDark = false) {
  if (!hex || hex.length < 7)
    return isDark ? "rgba(255,255,255,0.06)" : "rgba(0,0,0,0.05)";
  const r = parseInt(hex.slice(1, 3), 16);
  const g = parseInt(hex.slice(3, 5), 16);
  const b = parseInt(hex.slice(5, 7), 16);
  return `rgba(${r},${g},${b},${isDark ? 0.16 : 0.08})`;
}

/**
 * Normalize a tag to { name, color } format.
 * Handles both legacy strings and rich objects.
 */
export function normalizeTag(tag) {
  if (typeof tag === "string") {
    return { name: tag, color: hashColor(tag) };
  }
  // A blank name stays blank (not "[object Object]"), so trace payloads can
  // drop it rather than persist the object's string form.
  if (tag && typeof tag === "object" && tag.name != null) {
    const name = String(tag.name);
    return { name, color: tag.color || hashColor(name) };
  }
  return { name: String(tag ?? ""), color: TAG_COLORS[0] };
}

/** Normalize an array of tags. */
export function normalizeTags(tags) {
  if (!Array.isArray(tags)) return [];
  return tags.map(normalizeTag);
}

/**
 * Read a stored tag list. Trace-list rows can carry it as the raw JSON string
 * stored in ClickHouse ('["prod"]'); other payloads carry an array. A null or
 * empty value is a known empty list. Returns null when the field is absent
 * (undefined: e.g. span-list rows are built without their tags) or present
 * but not a list, so callers that write tags back (the PATCH replaces the
 * whole list) can refuse instead of dropping what is stored.
 */
export function parseTagList(value) {
  if (Array.isArray(value)) return value;
  if (value === undefined) return null;
  if (value === null || value === "") return [];
  if (typeof value !== "string") return null;
  try {
    const parsed = JSON.parse(value);
    return Array.isArray(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

/**
 * The tag list of a trace-detail result (`{ trace: { tags }, ... }`), or null
 * when the response does not carry a readable list (no `trace`, no `tags`,
 * or a value that is not a list). Callers that write tags back must refuse
 * on null rather than merge into [].
 */
export function readTraceDetailTags(result) {
  const trace = result?.trace;
  if (!trace || typeof trace !== "object" || Array.isArray(trace)) return null;
  const { tags } = trace;
  if (!Array.isArray(tags) && typeof tags !== "string") return null;
  return parseTagList(tags);
}

/** Get the display name of a tag (handles both formats). */
export function tagName(tag) {
  return typeof tag === "string" ? tag : tag?.name || "";
}
