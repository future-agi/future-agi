import { endOfToday, isAfter, isValid } from "date-fns";

// Historical-data views can't have rows after today, so the custom range
// picker caps selection at the end of the current day (today stays valid).
export const getMaxSelectableDate = (maxDate) => maxDate ?? endOfToday();

export const isDateSelectable = (date, maxDate) =>
  isValid(date) && !isAfter(date, getMaxSelectableDate(maxDate));
