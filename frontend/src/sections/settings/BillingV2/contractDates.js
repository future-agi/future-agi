const asDate = (value) => {
  if (!value || typeof value !== "string") return null;
  const date = new Date(
    /^\d{4}-\d{2}-\d{2}$/.test(value) ? `${value}T00:00:00Z` : value,
  );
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

/** "December" for "2026-12" or for a day in it. */
export function formatUtcMonth(value) {
  const day = /^\d{4}-\d{2}$/.test(value || "") ? `${value}-01` : value;
  return (
    asDate(day)?.toLocaleDateString("en-US", {
      month: "long",
      timeZone: "UTC",
    }) ?? null
  );
}

/** "Dec 2026" for "2026-12" or for a day in it. */
export function formatUtcShortMonth(value) {
  const day = /^\d{4}-\d{2}$/.test(value || "") ? `${value}-01` : value;
  return (
    asDate(day)?.toLocaleDateString("en-US", {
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
