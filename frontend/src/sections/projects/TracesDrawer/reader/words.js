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

export function money(value) {
  if (!value) return null;
  if (value < 0.0001) return "under $0.0001";
  if (value >= 0.995) return `$${value.toFixed(2)}`;
  if (value >= 0.0095) return `$${value.toFixed(3).replace(/0$/, "")}`;
  return `$${Number(value.toPrecision(2)).toFixed(
    Math.min(8, 1 - Math.floor(Math.log10(value))),
  )}`;
}

const MINUTE = 60000;
const HOUR = 60 * MINUTE;
export const DAY = 24 * HOUR;

/** How long: "45 s", "19 min", "2 h 5 min"; in days from a day on. */
export function lasted(ms) {
  if (ms < 1.5 * MINUTE) return `${Math.round(ms / 1000)} s`;
  const minutes = Math.round(ms / MINUTE);
  if (minutes < 60) return `${minutes} min`;
  if (ms >= DAY) return count(Math.round(ms / DAY), "day");
  const rest = minutes % 60;
  return `${Math.floor(minutes / 60)} h${rest ? ` ${rest} min` : ""}`;
}

/** The time between two turns: "40 min later", "6 hours later". */
export const later = (ms) =>
  ms > 3 * HOUR && ms < DAY
    ? `${Math.round(ms / HOUR)} hours later`
    : `${lasted(ms)} later`;

export const clock = (date) =>
  date.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
export const dayOf = (date) =>
  date.toLocaleDateString("en-GB", { day: "numeric", month: "short" });
export const sameDay = (a, b) => a.toDateString() === b.toDateString();
export const dayAndClock = (date) => `${dayOf(date)}, ${clock(date)}`;

/** The full moment, to find it again in one's own logs. */
export function moment(date) {
  const day = date.toLocaleDateString("en-GB", {
    day: "numeric",
    month: "short",
    year: "numeric",
  });
  const zone = new Intl.DateTimeFormat("en-GB", { timeZoneName: "short" })
    .formatToParts(date)
    .find((part) => part.type === "timeZoneName")?.value;
  return `${day}, ${date.toLocaleTimeString("en-GB")}, ${zone}`;
}

/** A Date, or null for a time that isn't there or can't be read. */
export function dateOf(value) {
  const at = value ? new Date(value) : null;
  return at && Number.isFinite(at.getTime()) ? at : null;
}
