import { getDefaultObserveListDateRangeForMode } from "../dateRangeDefaults";

/**
 * Path to the cross-project user detail page. The detail page defaults to
 * Today, so carry the Users list's date window to both of its tabs.
 *
 * @param {string} userId
 * @param {"sessions" | "traces"} userTab
 * @param {URLSearchParams} searchParams the Users list's current URL params
 * @returns {string}
 */
export const userDetailPath = (userId, userTab, searchParams) => {
  const dateWindow =
    searchParams.get("userDateFilter") ||
    JSON.stringify(getDefaultObserveListDateRangeForMode(false));
  const params = new URLSearchParams({
    userTab,
    sessionDateFilter: dateWindow,
    primaryTraceDateFilter: dateWindow,
  });
  return `/dashboard/users/${encodeURIComponent(userId)}?${params.toString()}`;
};
