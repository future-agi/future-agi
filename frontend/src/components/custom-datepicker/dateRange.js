import { format, isSameDay, isValid, startOfDay, subDays } from "date-fns";

/**
 * Display-only end date. The caller's API contract, not the timestamp's string
 * format, determines whether the end is inclusive. Exact timestamp ranges keep
 * their displayed date; only whole local calendar-day ranges exclude a day.
 * @param {[string | Date | number, string | Date | number]} value
 * @param {"half-open" | "inclusive-local"} rangeConvention
 * @returns {Date}
 */
export function getDateRangeDisplayEnd(value, rangeConvention = "half-open") {
  const start = new Date(value[0]);
  const end = new Date(value[1]);
  if (
    rangeConvention === "half-open" &&
    isValid(start) &&
    isValid(end) &&
    end > start &&
    +start === +startOfDay(start) &&
    +end === +startOfDay(end)
  ) {
    return subDays(end, 1);
  }
  return end;
}

/**
 * A range of one's own in words: "27 Nov to 27 Dec" for whole days, with the
 * hours where it begins or ends inside a day: "19 Dec, 17:28 to 17:45". The
 * year stands where it is not this one.
 * @param {[string | Date | number, string | Date | number]} value
 * @param {Date} [now]
 * @returns {string | null} null for what is not a range
 */
export function dateRangeText(value, now = new Date()) {
  const start = new Date(value?.[0]);
  const end = new Date(value?.[1]);
  if (!isValid(start) || !isValid(end)) return null;
  const last = getDateRangeDisplayEnd(value);
  const isOneDay = isSameDay(start, last);
  const year = [start, last].every(
    (date) => date.getFullYear() === now.getFullYear(),
  )
    ? ""
    : " yyyy";
  const from = format(start, `d MMM${year}`);
  const to = format(last, `d MMM${year}`);
  // Up to the last minute of a day is the whole day, too.
  if (
    +start === +startOfDay(start) &&
    (last < end || format(end, "HH:mm") === "23:59")
  )
    return isOneDay ? from : `${from} to ${to}`;
  const ends = format(end, "HH:mm");
  return `${from}, ${format(start, "HH:mm")} to ${isOneDay ? ends : `${to}, ${ends}`}`;
}
