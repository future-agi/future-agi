import { getDefaultObserveListDateRangeForMode } from "../dateRangeDefaults";

/**
 * A user's detail page (the cross-project one, which scopes both of its tabs
 * to the user). That page defaults to Today, so a link from the Users list
 * carries the list's date window to both tabs.
 */
export function userDetailPath(userId, userTab, listSearch) {
  const dateWindow =
    new URLSearchParams(listSearch).get("userDateFilter") ||
    JSON.stringify(getDefaultObserveListDateRangeForMode(false));
  const params = new URLSearchParams({
    userTab,
    sessionDateFilter: dateWindow,
    primaryTraceDateFilter: dateWindow,
  });
  return `/dashboard/users/${encodeURIComponent(userId)}?${params.toString()}`;
}
