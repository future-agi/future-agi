const ISO_DATE =
  /^(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)(Z|[+-]\d{2}:?\d{2})?)?$/i;
const NAMED_MONTH =
  /^(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]* (\d{4})$/i;
const MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split(" ");

// "2026-12-01" for "2026-12" and for "December 2026"; other text as it is.
function firstDay(value) {
  if (/^\d{4}-\d{2}$/.test(value)) return `${value}-01`;
  const named = NAMED_MONTH.exec(value);
  if (!named) return value;
  const month = MONTHS.indexOf(named[1].toLowerCase()) + 1;
  return `${named[2]}-${String(month).padStart(2, "0")}-01`;
}

/**
 * A date the server sent. One without a time zone is in UTC, where `new Date`
 * would take the viewer's. Null for other text, and for a day such as Feb 30,
 * which `new Date` moves into March.
 */
const asDate = (value) => {
  if (!value || typeof value !== "string") return null;
  const [, day, time = "00:00:00", zone = "Z"] =
    ISO_DATE.exec(firstDay(value.trim())) ?? [];
  const midnight = new Date(`${day}T00:00:00Z`);
  if (
    Number.isNaN(midnight.getTime()) ||
    midnight.toISOString().slice(0, 10) !== day
  ) {
    return null;
  }
  const date = new Date(`${day}T${time}${zone}`);
  return Number.isNaN(date.getTime()) ? null : date;
};

export function formatUtcDate(value, { includeYear = true } = {}) {
  return (
    asDate(value)?.toLocaleDateString("en-US", {
      month: "short",
      day: "numeric",
      ...(includeYear ? { year: "numeric" } : {}),
      timeZone: "UTC",
    }) ?? null
  );
}

/** "December" for "2026-12", for "December 2026" or for a day in it. */
export function formatUtcMonth(value) {
  return (
    asDate(value)?.toLocaleDateString("en-US", {
      month: "long",
      timeZone: "UTC",
    }) ?? null
  );
}

/** "Dec 2026" for "2026-12", for "December 2026" or for a day in it. */
export function formatUtcShortMonth(value) {
  return (
    asDate(value)?.toLocaleDateString("en-US", {
      month: "short",
      year: "numeric",
      timeZone: "UTC",
    }) ?? null
  );
}

/**
 * "Dec 1 – 31, 2026", "Oct 1 – Dec 31, 2026" or "Dec 29, 2026 – Jan 1, 2027".
 * One day alone where the other is not known, and null without either.
 */
export function formatUtcRange(startValue, endValue) {
  const start = formatUtcDate(startValue);
  const end = formatUtcDate(endValue);
  if (!start || !end || start === end) return start || end;
  const [startDay, startYear] = start.split(", ");
  const [endDay, endYear] = end.split(", ");
  if (startYear !== endYear) return `${start} – ${end}`;
  const [startMonth] = startDay.split(" ");
  const [endMonth, endNumber] = endDay.split(" ");
  return `${startDay} – ${startMonth === endMonth ? endNumber : endDay}, ${endYear}`;
}
