// The bars of the usage chart. The server sends only the days (or, over a
// range, the months) that had usage; the others are drawn as 0, not skipped.

import { formatUtcDate, formatUtcShortMonth } from "../BillingV2/contractDates";

const ISO_DAY = /^\d{4}-\d{2}-\d{2}$/;
const ISO_MONTH = /^\d{4}-(0[1-9]|1[0-2])$/;
const DAY_MS = 24 * 60 * 60 * 1000;

const isoDay = (time) => new Date(time).toISOString().slice(0, 10);

const monthOf = (day) => day.slice(0, 7);

function daysBetween(first, last) {
  const days = [];
  const end = Date.parse(last);
  for (let time = Date.parse(first); time <= end; time += DAY_MS) {
    days.push(isoDay(time));
  }
  return days;
}

function monthsBetween(first, last) {
  const months = [];
  let [year, month] = first.split("-").map(Number);
  const [endYear, endMonth] = last.split("-").map(Number);
  while (year < endYear || (year === endYear && month <= endMonth)) {
    months.push(`${year}-${String(month).padStart(2, "0")}`);
    month += 1;
    if (month > 12) {
      month = 1;
      year += 1;
    }
  }
  return months;
}

/**
 * [{ label: "Dec 29", usage: 3 }], in order and in UTC, as the server counts.
 * A month that is still running ends today, or at the last day with usage.
 */
export function usageBars(
  series,
  { period, periodEnd, now = Date.now() } = {},
) {
  const usage = new Map();
  for (const one of Array.isArray(series) ? series : []) {
    const day = String(one?.date ?? "").slice(0, 10);
    const value = Number(one?.usage);
    if (Number.isFinite(value) && ISO_DAY.test(day) && formatUtcDate(day)) {
      usage.set(day, (usage.get(day) ?? 0) + value);
    }
  }
  if (usage.size === 0) return [];
  const known = [...usage.keys()].sort();
  const month = ISO_MONTH.test(period) ? period : monthOf(known[0]);

  if (ISO_MONTH.test(periodEnd) && periodEnd !== month) {
    const byMonth = new Map();
    for (const day of known) {
      const total = byMonth.get(monthOf(day)) ?? 0;
      byMonth.set(monthOf(day), total + usage.get(day));
    }
    return monthsBetween(month, periodEnd).map((one) => ({
      label: formatUtcShortMonth(one),
      usage: byMonth.get(one) ?? 0,
    }));
  }

  const [year, monthNumber] = month.split("-").map(Number);
  const monthEnd = isoDay(Date.UTC(year, monthNumber, 0));
  const lastKnown = known[known.length - 1];
  const today = isoDay(now);
  const soFar = today > lastKnown ? today : lastKnown;
  return daysBetween(`${month}-01`, soFar < monthEnd ? soFar : monthEnd).map(
    (day) => ({
      label: formatUtcDate(day, { includeYear: false }),
      usage: usage.get(day) ?? 0,
    }),
  );
}
