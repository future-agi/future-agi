import { count } from "./readerText";

// Who speaks, numbers, lengths and times, as every turn of a conversation
// says them. What a reading says stands in reading/readingWords.

/** Whose a message is, by its role; "other" is a third person on a recorded
 * call. */
export const WHO = {
  user: "User",
  agent: "Agent",
  tool: "Tool",
  other: "Someone else",
};

export const cap = (text) => text.charAt(0).toUpperCase() + text.slice(1);

/** A sentence with its full stop. */
export function dot(text) {
  const value = String(text || "").trim();
  return value && !/[.!?…。؟！？]$/.test(value) ? `${value}.` : value;
}

/** "a", "a and b", "a, b and c". */
export const inWords = (list) =>
  list.length < 2
    ? list.join("")
    : `${list.slice(0, -1).join(", ")} and ${list.at(-1)}`;

// ---- Numbers and times ----

/** What something cost, to two digits that count: "$0.0097", "$1.20". */
export function money(value) {
  if (!value) return null;
  if (value < 0.0001) return "under $0.0001";
  if (value >= 0.995) return `$${value.toFixed(2)}`;
  return `$${Number(value.toPrecision(2)).toFixed(
    Math.min(8, 1 - Math.floor(Math.log10(value))),
  )}`;
}

/** The same to the last digit that was recorded. */
export const exactMoney = (value) =>
  value ? `$${Number(value.toFixed(8))}` : null;

const MINUTE = 60000;
const HOUR = 60 * MINUTE;
export const DAY = 24 * HOUR;
const inTwo = (many, rest, a, b) =>
  `${many} ${a}${rest ? ` ${rest} ${b}` : ""}`;

/** How long, in two parts: "2.4 s", "45 s", "5 min 21 s", "2 h 5 min"; in
 * days from a day on. */
export function lasted(ms) {
  if (ms < 1000) return `${Math.max(1, Math.round(ms))} ms`;
  if (ms < 9950) return `${Number((ms / 1000).toFixed(1))} s`;
  const seconds = Math.round(ms / 1000);
  if (seconds < 60) return `${seconds} s`;
  if (seconds < 3600) {
    return inTwo(Math.floor(seconds / 60), seconds % 60, "min", "s");
  }
  if (ms >= DAY) return count(Math.round(ms / DAY), "day");
  const minutes = Math.round(ms / MINUTE);
  return inTwo(Math.floor(minutes / 60), minutes % 60, "h", "min");
}

/** The time between two turns: "40 min later", "6 hours later". */
export function later(ms) {
  if (ms < HOUR) return `${Math.round(ms / MINUTE)} min later`;
  if (ms > 3 * HOUR && ms < DAY) return `${Math.round(ms / HOUR)} hours later`;
  return `${lasted(ms)} later`;
}

// In the browser's own language, as the lists a session is opened from write
// their times: "5:01 PM" there is not "17:01" here.
export const clock = (date) =>
  date.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
/** With its seconds, as every turn says when it began. */
export const time = (date) => date.toLocaleTimeString();
export const dayOf = (date) =>
  date.toLocaleDateString(undefined, { day: "numeric", month: "short" });
export const sameDay = (a, b) => a.toDateString() === b.toDateString();

/** The full moment, to find it again in one's own logs. */
export function moment(date) {
  const day = date.toLocaleDateString(undefined, {
    day: "numeric",
    month: "short",
    year: "numeric",
  });
  const zone = new Intl.DateTimeFormat(undefined, { timeZoneName: "short" })
    .formatToParts(date)
    .find((part) => part.type === "timeZoneName")?.value;
  return `${day}, ${time(date)}, ${zone}`;
}

/** A Date, or null for a time that isn't there or can't be read. */
export function dateOf(value) {
  const at = value ? new Date(value) : null;
  return at && Number.isFinite(at.getTime()) ? at : null;
}
