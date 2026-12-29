import { parse } from "date-fns";

// Wall times for GatewayDateTimeField: "2026-11-24T15:50" in the viewer's
// local time (the shape the old datetime-local inputs held), so callers keep
// their URL and API conversions.

export const DATE_TIME_FORMAT = "MMM d, yyyy hh:mm a";

const pad = (n) => String(n).padStart(2, "0");

export const validDate = (date) =>
  date instanceof Date && !Number.isNaN(date.getTime());

/** "2026-11-24T15:50" as a Date in local time; null when empty or unreadable. */
export function wallTimeToDate(value) {
  if (!value) return null;
  const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(String(value));
  if (!match) return null;
  const [, y, mo, d, h, mi] = match.map(Number);
  const date = new Date(y, mo - 1, d, h, mi);
  return validDate(date) ? date : null;
}

/** A Date as "2026-11-24T15:50" in local time; "" when empty or invalid. */
export function dateToWallTime(date) {
  if (!validDate(date)) return "";
  return (
    `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}` +
    `T${pad(date.getHours())}:${pad(date.getMinutes())}`
  );
}

// The shapes a date and time is commonly pasted or typed in as one string.
const TYPED_FORMATS = [
  DATE_TIME_FORMAT,
  "MMM d, yyyy h:mm a",
  "MM/dd/yyyy hh:mm a",
  "M/d/yyyy h:mm a",
  "MM/dd/yyyy HH:mm",
  "M/d/yyyy H:mm",
  "yyyy-MM-dd HH:mm",
  "yyyy-MM-dd'T'HH:mm",
  "yyyy-MM-dd'T'HH:mm:ss",
  "yyyy-MM-dd",
  "MM/dd/yyyy",
];

/**
 * Text pasted or typed as one string ("11/20/2026 10:00 AM") as a Date;
 * null when it is not a date and time this field can read.
 */
export function parseTypedDateTime(text) {
  const trimmed = String(text ?? "")
    .trim()
    .replace(/\s+/g, " ");
  if (!trimmed) return null;
  for (const format of TYPED_FORMATS) {
    const date = parse(trimmed, format, new Date());
    if (validDate(date) && date.getFullYear() > 999) return date;
  }
  return null;
}
