// Gateway times, per the 1122 ruling (Dates): an event reads as an absolute
// time, in the viewer's zone: "06:41 AM" for today, "Nov 20, 10:00 AM" for
// another day, and the year only when it is not this year. Relative time is
// for freshness only ("Updated 12 s ago"). The full timestamp goes in the
// title of a <time> element (components/EventTime.jsx).
//
// FA's shared formatters (src/utils/format-time.js) read "22 Nov 2026,
// 3:00 PM", which is not the ruled shape, so the gateway keeps its own.

import { EMPTY } from "./formatters";
import { localZoneName } from "./timeZone";

const MONTHS = [
  "Jan",
  "Feb",
  "Mar",
  "Apr",
  "May",
  "Jun",
  "Jul",
  "Aug",
  "Sep",
  "Oct",
  "Nov",
  "Dec",
];

const pad = (n) => String(n).padStart(2, "0");

function toDate(value) {
  if (value === null || value === undefined || value === "") return null;
  const date = value instanceof Date ? value : new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
}

function clock(date, { seconds = false } = {}) {
  const hours = date.getHours();
  const h12 = hours % 12 === 0 ? 12 : hours % 12;
  return (
    `${pad(h12)}:${pad(date.getMinutes())}` +
    `${seconds ? `:${pad(date.getSeconds())}` : ""} ${hours < 12 ? "AM" : "PM"}`
  );
}

/** "06:41 AM" today (unless showDate); "Nov 20, 10:00 AM" otherwise; year if different. */
export function formatEventTime(
  value,
  { now = Date.now(), showDate = false } = {},
) {
  const date = toDate(value);
  if (!date) return EMPTY;
  const current = new Date(now);
  const sameYear = date.getFullYear() === current.getFullYear();
  const sameDay =
    sameYear &&
    date.getMonth() === current.getMonth() &&
    date.getDate() === current.getDate();
  if (sameDay && !showDate) return clock(date);
  const day = `${MONTHS[date.getMonth()]} ${date.getDate()}`;
  return sameYear
    ? `${day}, ${clock(date)}`
    : `${day}, ${date.getFullYear()}, ${clock(date)}`;
}

/**
 * A window as readable text: "Nov 23, 09:07 AM to Nov 24, 09:07 AM". Both ends
 * name their day (a bare "09:07 AM" would read as the same day); the year
 * only when it is not this year. "" when either end is unreadable.
 */
export function formatEventRange(start, end, { now = Date.now() } = {}) {
  const from = toDate(start);
  const to = toDate(end);
  if (!from || !to) return "";
  const year = new Date(now).getFullYear();
  const part = (date) =>
    `${MONTHS[date.getMonth()]} ${date.getDate()}, ` +
    `${date.getFullYear() === year ? "" : `${date.getFullYear()}, `}${clock(date)}`;
  return `${part(from)} to ${part(to)}`;
}

/** "Nov 20, 2026, 10:00:12 AM America/Los_Angeles": the hover title; "" when unreadable. */
export function eventTimeTitle(value) {
  const date = toDate(value);
  if (!date) return "";
  return (
    `${MONTHS[date.getMonth()]} ${date.getDate()}, ${date.getFullYear()}, ` +
    `${clock(date, { seconds: true })} ${localZoneName()}`
  );
}

/** "Updated 12 s ago": how fresh a read is. Not for events. */
export function formatFreshness(value, { now = Date.now() } = {}) {
  const date = toDate(value);
  if (!date) return "";
  const seconds = Math.max(0, Math.floor((now - date.getTime()) / 1000));
  if (seconds < 60) return `Updated ${seconds} s ago`;
  if (seconds < 3600) return `Updated ${Math.floor(seconds / 60)} min ago`;
  if (seconds < 86400) return `Updated ${Math.floor(seconds / 3600)} h ago`;
  return `Updated ${Math.floor(seconds / 86400)} d ago`;
}

/** The ISO instant for a <time dateTime>; "" when unreadable. */
export function eventTimeIso(value) {
  const date = toDate(value);
  return date ? date.toISOString() : "";
}

// A grid column that shows an event time. The ruled text is up to "Dec 31,
// 2025, 11:59 PM" (about 134 px in the grid's cell font), and a page's grid
// has no room to give every date that much at 1440. So the cell may break
// the text over two lines, balanced ("Dec 31, 2025," over "11:59 PM"), and
// the column keeps room for the longer half plus the cell's padding; nothing
// is cut with an ellipsis. The <time> title keeps the full timestamp.
export const EVENT_TIME_COLUMN_MIN_WIDTH = 118;
export const EVENT_TIME_CELL_STYLE = {
  display: "flex",
  alignItems: "center",
  whiteSpace: "normal",
  lineHeight: 1.3,
  textWrap: "balance",
};
