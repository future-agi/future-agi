export const MIN_LOG_SEARCH_LENGTH = 2;

// The request explorer's agent and billing filters: their camelCase keys in
// the filters object, and the snake_case name each takes in the URL and in
// D1's list, search and export query params. Every one takes a
// comma-separated list and matches any of its values.

export const AGENT_BILLING_FILTER_PARAMS = {
  billingMode: "billing_mode",
  runId: "run_id",
  agentId: "agent_id",
  step: "step",
  policyVariant: "policy_variant",
  errorClass: "error_class",
};

const LIST_KEYS = new Set(["step", "errorClass"]);

// The filter panel's values: a list for multi-select fields, else a string.
export const EMPTY_AGENT_BILLING_FILTERS = Object.freeze({
  billingMode: "",
  runId: "",
  agentId: "",
  step: [],
  policyVariant: "",
  errorClass: [],
});

const splitList = (value) =>
  value
    ? String(value)
        .split(",")
        .map((part) => part.trim())
        .filter(Boolean)
    : [];

/** The panel's values for the filters currently applied. */
export function readAgentBillingFilters(filters) {
  const local = {};
  for (const key of Object.keys(AGENT_BILLING_FILTER_PARAMS)) {
    local[key] = LIST_KEYS.has(key)
      ? splitList(filters[key])
      : filters[key] || "";
  }
  return local;
}

/** The applied filters for the panel's values; empty values are left out. */
export function writeAgentBillingFilters(local) {
  const out = {};
  for (const key of Object.keys(AGENT_BILLING_FILTER_PARAMS)) {
    const value = LIST_KEYS.has(key)
      ? (local[key] || []).join(",")
      : String(local[key] || "").trim();
    if (value) out[key] = value;
  }
  return out;
}

/** The query params these filters add to an API call. */
export function agentBillingParams(filters) {
  const params = {};
  for (const [key, param] of Object.entries(AGENT_BILLING_FILTER_PARAMS)) {
    if (filters[key]) params[param] = filters[key];
  }
  return params;
}

// ---------------------------------------------------------------------------
// Date filters. The panel's <input type="datetime-local"> holds a local wall
// time with no zone ("2026-10-19T10:30"). The applied filter and the API take
// ISO 8601 with an offset (Date.toISOString(): "...Z"); the API reads a value
// with no offset as UTC, so the console never sends one. The conversions are
// logDates.js's, the one place the table, the chips, the volume strip, the
// filter panel and Export read them from:
// - localInputToIso: a datetime-local value as ISO 8601 UTC; "" if unreadable;
// - isoToLocalInput: an applied value as the input shows it, in local time (a
//   zone-less value from an older link is the local time it was typed in);
// - dateFilterParam: a date filter as the API gets it, with an offset (a
//   zone-less value, a bare date included, is read as local time).
// ---------------------------------------------------------------------------

export {
  localInputToIso,
  toLocalInput as isoToLocalInput,
  toApiInstant as dateFilterParam,
} from "./logDates";

export const REQUEST_TIME_WINDOWS = [
  { label: "Last 15 minutes", minutes: 15 },
  { label: "Last hour", minutes: 60 },
  { label: "Last 24 hours", minutes: 24 * 60 },
  { label: "Last 7 days", minutes: 7 * 24 * 60 },
  { label: "Last 30 days", minutes: 30 * 24 * 60 },
];

// Resolve once at the click, not separately in list, volume and export. The
// URL is an absolute snapshot that another viewer can reopen in any zone.
export function withTimeWindow(filters, minutes, now = new Date()) {
  return {
    ...filters,
    page: undefined,
    startedAfter: new Date(now.getTime() - minutes * 60000).toISOString(),
    startedBefore: now.toISOString(),
  };
}

// These filters can name a large part of an organization's requests, so the
// API takes them only with a start time or a run (agentcc/views/request_log.py
// _apply_fact_filters). Refused tool calls alone (category denied) are few.
const FILTERS_WITH_A_START = ["agentId", "step", "policyVariant", "errorClass"];
const needsStart = (filters) =>
  FILTERS_WITH_A_START.some((key) => filters[key]) ||
  splitList(filters.errorCategory).some((category) => category !== "denied");
const REQUIRED_START_DAYS = 30;
const HOUR_MS = 3600000;

/**
 * The filters, with a start 30 days back when one of them needs a start and
 * none is applied. It reads as an applied From filter, which can be changed.
 */
export function withRequiredStart(filters, now = Date.now()) {
  if (filters.startedAfter || filters.runId || !needsStart(filters)) {
    return filters;
  }
  const end = Date.parse(filters.startedBefore);
  // On the hour, so opening a request later does not ask for a new list.
  const hour =
    Math.floor((Number.isFinite(end) ? end : now) / HOUR_MS) * HOUR_MS;
  return {
    ...filters,
    startedAfter: new Date(
      hour - REQUIRED_START_DAYS * 24 * HOUR_MS,
    ).toISOString(),
  };
}

/** The minutes of the time-range chip whose window is applied, else null. */
export function activeTimeWindow(filters) {
  const span =
    Date.parse(filters.startedBefore) - Date.parse(filters.startedAfter);
  const match = REQUEST_TIME_WINDOWS.find(
    ({ minutes }) => span === minutes * 60000,
  );
  return match ? match.minutes : null;
}

const pad = (n) => String(n).padStart(2, "0");

/** A UTC offset in minutes as "+05:30" or "-07:00". */
function offsetText(minutes) {
  const abs = Math.abs(minutes);
  const hhmm = `${pad(Math.floor(abs / 60))}:${pad(abs % 60)}`;
  return minutes < 0 ? `-${hhmm}` : `+${hhmm}`;
}

/** This browser's time zone and its UTC offset at `at`, e.g. "Asia/Kolkata (UTC+05:30)". */
export function timeZoneLabel(at = new Date()) {
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone || "local time";
  return `${zone} (UTC${offsetText(-at.getTimezoneOffset())})`;
}
