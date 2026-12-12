// The Agents area's list pages (Agents, Connected agents, Scenarios) share
// these offsets, in theme spacing steps, so the page header and the empty
// state start at the same place on each.
export const LIST_PAGE_PX = 3; // the side gutter
export const LIST_PAGE_PT = 2; // above the page header
export const LIST_EMPTY_PT = 6; // above the empty state's icon
// Scenarios has no tab row, so its empty state sits one tab row (about 32 px)
// lower than the Agents and Connected agents ones to put the icon at the same
// y. This stands in for that tab row.
export const LIST_EMPTY_PT_NO_TABS = LIST_EMPTY_PT + 4;
