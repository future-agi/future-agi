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
