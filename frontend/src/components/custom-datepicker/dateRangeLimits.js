import { endOfToday, isAfter, isValid } from "date-fns";

// Historical filters have no rows after today, so the custom range picker caps
// selection at the end of the current local day; today stays selectable. A
// picker that allows future dates has no cap (null).
export const getMaxSelectableDate = (allowFutureDates = false) =>
  allowFutureDates ? null : endOfToday();

export const isDateSelectable = (date, maxDate) =>
  isValid(date) && (!maxDate || !isAfter(date, maxDate));
