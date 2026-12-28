const FIXED_USER_TABS = ["sessions", "traces"];
const USER_DETAIL_DATE_PARAMS = [
  "sessionDateFilter",
  "primaryTraceDateFilter",
  "primarySpanDateFilter",
];

// Keep the date window when moving between the Sessions, Trace and Span
// views of the user detail page. A saved view's window stays with that view.
// Call after `next` has its final userTab/selectedTab.
export function carryUserDetailDateWindow(next, current) {
  if (!FIXED_USER_TABS.includes(current.get("userTab") ?? "sessions")) {
    return next;
  }
  USER_DETAIL_DATE_PARAMS.forEach((param) => {
    const value = current.get(param);
    if (value) next.set(param, value);
  });
  // Landing on Span with no span window of its own: show the Trace window.
  if (
    next.get("selectedTab") === "spans" &&
    !next.has("primarySpanDateFilter") &&
    next.has("primaryTraceDateFilter")
  ) {
    next.set("primarySpanDateFilter", next.get("primaryTraceDateFilter"));
  }
  return next;
}
