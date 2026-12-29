// Date-range helpers for the dashboard date filter and the widget editor.
// `reference` is injectable so the logic is deterministic under test.
import { DashboardTimeRangeApiPreset } from "src/generated/api-contracts/api.schemas";

export const DEFAULT_DATE_PRESET = "30D";

// Unknown presets fall back to the default so an off-enum value can't reach the API.
const VALID_PRESETS = new Set(Object.values(DashboardTimeRangeApiPreset));
const normalizePreset = (preset) =>
  VALID_PRESETS.has(preset) ? preset : DEFAULT_DATE_PRESET;

// A custom range is held as its exact wire bounds, which may carry the
// server's microseconds. Both ends are parsed together.
const parseCustomBounds = (range) => [
  parseDashboardInstant(range?.[0]),
  parseDashboardInstant(range?.[1]),
];

/**
 * Millisecond Dates for the calendar and the chip label, or null when either
 * bound is missing or malformed. The calendar steps an exclusive end back by
 * one millisecond, so an end with a sub-millisecond part is rounded up and a
 * nonempty range still shows as nonempty.
 */
export function dashboardDisplayDates(range) {
  const [start, end] = parseCustomBounds(range);
  if (!(start && end)) return null;
  const endMs = end.date.getTime();
  const subMillisecondEnd = end.micros !== BigInt(endMs) * 1000n;
  return [start.date, subMillisecondEnd ? new Date(endMs + 1) : end.date];
}

export function getDateRange(preset, reference = new Date()) {
  const now = new Date(reference);
  const start = new Date(reference);
  // Rolling presets measure elapsed time across DST. Calendar presets use local dates.
  // TODO: today/yesterday copy the backend's resolve_calendar_preset for the
  // date bar and the skill lookup window. Move both onto {preset, timezone,
  // reference} so the backend owns the local day, then drop these branches.
  switch (preset) {
    case "30m":
      start.setUTCMinutes(start.getUTCMinutes() - 30);
      break;
    case "6h":
      start.setUTCHours(start.getUTCHours() - 6);
      break;
    case "today":
      start.setHours(0, 0, 0, 0);
      break;
    case "yesterday": {
      // Ends 1 µs before today's local midnight, the backend's
      // resolve_calendar_preset bound. A Date holds only milliseconds.
      start.setHours(0, 0, 0, 0);
      const lastMs = new Date(start.getTime() - 1).toISOString();
      const end = `${lastMs.slice(0, -1)}999Z`;
      start.setDate(start.getDate() - 1);
      start.setHours(0, 0, 0, 0);
      return { start: start.toISOString(), end };
    }
    case "7D":
      start.setUTCDate(start.getUTCDate() - 7);
      break;
    case "30D":
      start.setUTCDate(start.getUTCDate() - 30);
      break;
    case "3M":
      start.setUTCDate(start.getUTCDate() - 90);
      break;
    case "6M":
      start.setUTCDate(start.getUTCDate() - 180);
      break;
    case "12M":
      start.setUTCDate(start.getUTCDate() - 365);
      break;
    default:
      return null;
  }
  return { start: start.toISOString(), end: now.toISOString() };
}

// Resolve the global date override applied to every widget query:
// a custom [start, end] pair when the user picked one, otherwise the preset
// range, or null ("Default" — each widget keeps its own stored time range).
export function resolveGlobalDateRange(
  datePreset,
  customDateRange,
  reference = new Date(),
) {
  if (datePreset === "custom") {
    // Only a nonempty half-open range counts. Anything else is null and is
    // never replaced by a default window.
    const [start, end] = parseCustomBounds(customDateRange);
    if (!start || !end || start.micros >= end.micros) return null;
    return { start: start.wire, end: end.wire };
  }
  return datePreset ? getDateRange(datePreset, reference) : null;
}

/**
 * The `time_range` a widget query sends and saves. A custom selection without
 * a valid nonempty range gives null, so the caller blocks the request rather
 * than silently widening it to a preset.
 */
export function buildTimeRangePayload(preset, customDateRange) {
  if (preset !== "custom") return { preset: normalizePreset(preset) };
  return toTimeRangePayload(resolveGlobalDateRange(preset, customDateRange));
}

/**
 * The search string that carries the dashboard's time selection to the
 * widget editor and back: `?timePreset=…`, plus the exact custom bounds when
 * the custom range is valid. Empty for Default (no preset).
 */
export function dashboardTimeSearch(preset, customDateRange) {
  const params = new URLSearchParams();
  if (preset) params.set("timePreset", preset);
  const exact =
    preset === "custom" && resolveGlobalDateRange(preset, customDateRange);
  if (exact) {
    params.set("custom_start", exact.start);
    params.set("custom_end", exact.end);
  }
  const search = params.toString();
  return search ? `?${search}` : "";
}

// [start, end] wire bounds of a nonempty custom range, or null.
function exactCustomBounds(start, end) {
  const bounds = resolveGlobalDateRange("custom", [start, end]);
  return bounds && [bounds.start, bounds.end];
}

/** The exact custom bounds a dashboardTimeSearch link carries, or null. */
export function dashboardCustomDates(params) {
  if (params.get("timePreset") !== "custom") return null;
  return exactCustomBounds(
    params.get("custom_start"),
    params.get("custom_end"),
  );
}

export function resolveInitialTimeRange(
  savedTimeRange,
  urlPreset,
  urlDates = null,
) {
  const tr = savedTimeRange || {};
  // A custom range linked from the dashboard is used as it came.
  if (urlPreset === "custom") {
    return { timePreset: "custom", customDateRange: urlDates };
  }
  const hasSavedBound = tr.custom_start != null || tr.custom_end != null;
  if (!urlPreset && hasSavedBound) {
    // Saved bounds are kept verbatim until the user picks new dates. A
    // malformed saved range stays custom, with no range, rather than quietly
    // changing the widget's scope to a preset.
    return {
      timePreset: "custom",
      customDateRange: exactCustomBounds(tr.custom_start, tr.custom_end),
    };
  }
  return {
    timePreset: urlPreset || tr.preset || DEFAULT_DATE_PRESET,
    customDateRange: null,
  };
}

// Dashboard Date/epoch-millisecond inputs retain their existing precision. Wire
// timestamps, unlike Date, carry Python/DRF's microseconds (extra digits truncate,
// never round). Do not use the span-reference parser: it accepts only zoned
// six-digit strings, whereas dashboard inputs also include Dates and date-only
// values. BigInt avoids losing precision for dates outside Number's safe us range.
// The result is null for anything that is not an instant, otherwise
// `{ date, micros, wire }`: a millisecond Date, the epoch in microseconds, and
// the value to send back (a string exactly as given; a Date or number as ISO).
export function parseDashboardInstant(value) {
  let normalized = value;
  let subMillisecond = 0n;
  if (typeof value === "string") {
    const match = value.match(
      /^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:[.,](\d+))?)?(Z|[+-]\d{2}(?::?\d{2})?)?)?$/,
    );
    if (!match) return null;
    const [, year, month, day, hour, minute, second, fraction = "", zone = ""] =
      match;
    const leap = +year % 4 === 0 && (+year % 100 !== 0 || +year % 400 === 0);
    const days = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
    if (
      +year < 1 ||
      +month < 1 ||
      +month > 12 ||
      +day < 1 ||
      +day > days[+month - 1] ||
      +hour > 23 ||
      +minute > 59 ||
      +second > 59
    )
      return null;
    if (hour != null) {
      let offset = zone;
      if (/^[+-]\d{2}$/.test(offset)) offset += ":00";
      if (/^[+-]\d{4}$/.test(offset))
        offset = `${offset.slice(0, 3)}:${offset.slice(3)}`;
      if (
        offset &&
        offset !== "Z" &&
        (+offset.slice(1, 3) > 23 || +offset.slice(4) > 59)
      )
        return null;
      const micros = fraction.padEnd(6, "0").slice(0, 6);
      normalized = `${year}-${month}-${day}T${hour}:${minute}:${second || "00"}.${micros.slice(0, 3)}${offset}`;
      subMillisecond = BigInt(micros.slice(3));
    }
  } else if (!(value instanceof Date) && typeof value !== "number") {
    return null;
  }
  const milliseconds = new Date(normalized).getTime();
  if (!Number.isFinite(milliseconds)) return null;
  const instant = new Date(milliseconds);
  const epochMicros = BigInt(milliseconds) * 1000n + subMillisecond;
  const wire = typeof value === "string" ? value : instant.toISOString();
  return { date: instant, micros: epochMicros, wire };
}

const epochMicroseconds = (value) => parseDashboardInstant(value)?.micros;

/** A saved run contributes one observation at window_end, included at BOTH boundaries.
 * Missing dates, mixed metrics and unavailable reads are not evidence of exclusion.
 */
export function isPinnedWindowExcluded(config, range, savedRun) {
  if (!range || config?.metrics?.length !== 1) return false;
  const metric = config.metrics[0];
  if (metric.type !== "derived_metric" || !metric.derived_run_id) return false;
  if (savedRun && savedRun.id !== metric.derived_run_id) return false;
  const dates = [
    savedRun ? savedRun.window_start : config.time_range?.custom_start,
    savedRun ? savedRun.window_end : config.time_range?.custom_end,
    range.start,
    range.end,
  ];
  if (dates.some((value) => value == null || value === "")) return false;
  const [savedStart, savedEnd, start, end] = dates.map(epochMicroseconds);
  if (
    [savedStart, savedEnd, start, end].some((value) => value == null) ||
    savedStart >= savedEnd ||
    start > end
  )
    return false;
  return savedEnd < start || savedEnd > end;
}

export function toTimeRangePayload(range) {
  if (!range?.start || !range?.end) return null;
  return { custom_start: range.start, custom_end: range.end };
}
